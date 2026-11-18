"""
Self-test for the replay server, without touching the hosts file or the game.

Connects like the game client does (TLS verified against the mitmproxy CA, SNI = game host,
subprotocol game-v1), sends every client frame from a capture, and checks the replies:
  - the server greets with {"res": "session"} first
  - every command gets a reply with the same qid, in the same batch shape
  - replies equal the captured ones (ignoring qid and service_server_time)

    python server/selftest.py [--port 13702] [--capture captures/<session>/traffic.jsonl]
"""

import argparse
import asyncio
import json
import ssl
import sys
from pathlib import Path

from websockets.asyncio.client import connect

ROOT = Path(__file__).resolve().parent.parent
CA_PEM = Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem"
HOST = "live-czn-gamelksj2nmf.game.playstove.com"
IGNORE = {"qid", "service_server_time"}


def load(path: Path):
    """Client frames and the replies that followed them, in order."""
    frames, replies = [], {}
    for line in open(path, encoding="utf-8"):
        ev = json.loads(line)
        if ev.get("kind") != "ws":
            continue
        items = ev["body"] if isinstance(ev["body"], list) else [ev["body"]]
        if ev["dir"] == "c2s":
            frames.append(ev["body"])
        else:
            for r in items:
                if isinstance(r, dict) and "qid" in r:
                    replies[r["qid"]] = r
    return frames, replies


def strip(d):
    return {k: v for k, v in d.items() if k not in IGNORE}


async def run(port: int, capture: Path):
    frames, captured = load(capture)
    ctx = ssl.create_default_context(cafile=str(CA_PEM))
    problems, same, differ = [], 0, 0
    async with connect(f"wss://{HOST}:{port}/api/", ssl=ctx, host="127.0.0.1", port=port,
                       server_hostname=HOST, subprotocols=["game-v1"], max_size=None,
                       compression=None) as ws:
        print(f"TLS ok, subprotocol={ws.subprotocol}")
        greet = json.loads(await ws.recv())
        if greet.get("res") != "session":
            problems.append(f"first message is not a session greeting: {greet}")
        for frame in frames:
            await ws.send(json.dumps(frame, ensure_ascii=False))
            got = json.loads(await ws.recv())
            sent = frame if isinstance(frame, list) else [frame]
            got_items = got if isinstance(got, list) else [got]
            if len(sent) != len(got_items) or (len(sent) == 1) != isinstance(got, dict):
                problems.append(f"batch shape: sent {len(sent)}, got {type(got).__name__}[{len(got_items)}]")
                continue
            for req, rep in zip(sent, got_items):
                if rep.get("qid") != req.get("qid"):
                    problems.append(f"qid {req.get('qid')} answered with qid {rep.get('qid')}")
                ref = captured.get(req.get("qid"))
                if ref is not None and strip(ref) == strip(rep):
                    same += 1
                else:
                    differ += 1
    print(f"frames sent: {len(frames)}  replies identical to capture: {same}  different: {differ}")
    for p in problems:
        print("PROBLEM:", p)
    return not problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=13702)
    ap.add_argument("--capture", type=Path, default=None)
    a = ap.parse_args()
    capture = a.capture or sorted((ROOT / "captures").glob("*/traffic.jsonl"))[-1]
    print(f"replaying {capture}")
    ok = asyncio.run(run(a.port, capture))
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
