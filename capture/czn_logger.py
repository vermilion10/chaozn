"""
mitmproxy addon that records every HTTP exchange and WebSocket frame between the
Chaos Zero Nightmare client and its game server, decoded where possible.

Output: <CZN_OUT>/traffic.jsonl, one JSON object per event, in arrival order.
The goal is a complete record of a session (login -> lobby -> battle -> gacha)
to build a private server from, so nothing is filtered.
"""

import base64
import gzip
import json
import os
import time
import zlib
from pathlib import Path

import zstandard
from mitmproxy import http

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
HERE = Path(__file__).resolve().parent
DICT_PATH = Path(os.environ.get("CZN_ZSTD_DICT", HERE / "zstd_dictionary.bin"))


class Decoder:
    def __init__(self, dict_path: Path):
        self.dctx_dict = None
        if dict_path.is_file():
            zdict = zstandard.ZstdCompressionDict(dict_path.read_bytes())
            self.dctx_dict = zstandard.ZstdDecompressor(dict_data=zdict)
        self.dctx_plain = zstandard.ZstdDecompressor()

    def _zstd(self, raw: bytes):
        for dctx in (self.dctx_dict, self.dctx_plain):
            if dctx is None:
                continue
            try:
                # decompressobj copes with frames that omit the content size.
                return dctx.decompressobj().decompress(raw), "zstd+dict" if dctx is self.dctx_dict else "zstd"
            except zstandard.ZstdError:
                continue
        return None, None

    def decode(self, raw: bytes):
        """Return (encoding, body) where body is parsed JSON, text, or base64 of the raw bytes."""
        if not raw:
            return "empty", None
        plain, enc = None, "plain"
        if raw[:4] == ZSTD_MAGIC:
            plain, enc = self._zstd(raw)
        if plain is None:
            for name, fn in (("gzip", gzip.decompress), ("zlib", zlib.decompress)):
                try:
                    plain, enc = fn(raw), name
                    break
                except Exception:
                    pass
        if plain is None:
            plain, enc = raw, "plain"
        try:
            text = plain.decode("utf-8")
        except UnicodeDecodeError:
            return "binary", base64.b64encode(raw).decode("ascii")
        try:
            return enc + "/json", json.loads(text)
        except ValueError:
            return enc + "/text", text


def _summary(body):
    """Short label for the console: command names and qids of a frame."""
    items = body if isinstance(body, list) else [body] if isinstance(body, dict) else []
    parts = []
    for m in items[:6]:
        if not isinstance(m, dict):
            continue
        cmd = m.get("cmd")
        inner = m.get("params", {}).get("cmd") if isinstance(m.get("params"), dict) else None
        name = f"{cmd}/{inner}" if inner else cmd
        tag = name or ("res=" + str(m["res"]) if "res" in m else ",".join(list(m)[:4]))
        parts.append(f"{tag}#{m['qid']}" if "qid" in m else str(tag))
    if len(items) > 6:
        parts.append(f"+{len(items) - 6} more")
    return " ".join(parts)


class CznLogger:
    def __init__(self):
        out = Path(os.environ.get("CZN_OUT", HERE.parent / "captures" / time.strftime("%Y%m%d-%H%M%S")))
        out.mkdir(parents=True, exist_ok=True)
        self.path = out / "traffic.jsonl"
        self.fh = open(self.path, "a", encoding="utf-8")
        self.decoder = Decoder(DICT_PATH)
        self.seq = 0
        dict_state = "loaded" if self.decoder.dctx_dict else f"MISSING ({DICT_PATH})"
        print(f"[czn] writing {self.path}  zstd dictionary: {dict_state}")

    def _write(self, event: dict):
        self.seq += 1
        event = {"seq": self.seq, "t": round(time.time(), 3), **event}
        self.fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        self.fh.flush()

    @staticmethod
    def _headers(h):
        return [[k, v] for k, v in h.items(multi=True)]

    def response(self, flow: http.HTTPFlow):
        req, res = flow.request, flow.response
        req_enc, req_body = self.decoder.decode(req.raw_content or b"")
        res_enc, res_body = self.decoder.decode(res.raw_content or b"")
        self._write({
            "kind": "http",
            "flow": flow.id,
            "method": req.method,
            "url": req.pretty_url,
            "host": req.pretty_host,
            "req_headers": self._headers(req.headers),
            "req_encoding": req_enc,
            "req_body": req_body,
            "status": res.status_code,
            "res_headers": self._headers(res.headers),
            "res_encoding": res_enc,
            "res_body": res_body,
        })
        print(f"[czn] HTTP {req.method} {req.path} -> {res.status_code}  {_summary(req_body)}")

    def error(self, flow: http.HTTPFlow):
        self._write({"kind": "error", "flow": flow.id, "url": flow.request.pretty_url, "error": str(flow.error)})
        print(f"[czn] ERROR {flow.request.pretty_url}: {flow.error}")

    def websocket_start(self, flow: http.HTTPFlow):
        self._write({"kind": "ws_open", "flow": flow.id, "url": flow.request.pretty_url,
                     "req_headers": self._headers(flow.request.headers)})
        print(f"[czn] WS open {flow.request.pretty_url}")

    def websocket_message(self, flow: http.HTTPFlow):
        msg = flow.websocket.messages[-1]
        enc, body = self.decoder.decode(msg.content)
        direction = "c2s" if msg.from_client else "s2c"
        self._write({"kind": "ws", "flow": flow.id, "dir": direction, "text": msg.is_text,
                     "size": len(msg.content), "encoding": enc, "body": body})
        arrow = "->" if msg.from_client else "<-"
        print(f"[czn] WS {arrow} {len(msg.content):>7}B {enc:<16} {_summary(body)}")

    def websocket_end(self, flow: http.HTTPFlow):
        ws = flow.websocket
        self._write({"kind": "ws_close", "flow": flow.id, "code": ws.close_code, "reason": ws.close_reason})
        print(f"[czn] WS closed code={ws.close_code}")

    def done(self):
        self.fh.close()


addons = [CznLogger()]
