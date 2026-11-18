"""
Print a compact timeline of a capture's traffic.jsonl.

    python tools/czn_view.py captures/<session>/traffic.jsonl [--from SEQ] [--full SEQ] [--width N]

Long strings (tokens, cookies) are truncated, and per-message noise fields
(seqnum, ctk, cts, service_server_time, reset_resp) are hidden in the timeline.
--full SEQ prints one event in full instead.
"""

import argparse
import json
import sys

NOISE_C2S = {"seqnum", "ctk", "cts"}
NOISE_S2C = {"service_server_time", "reset_resp"}


def short(v, keys=10):
    if isinstance(v, dict):
        out = {k: short(x, keys) for k, x in list(v.items())[:keys]}
        if len(v) > keys:
            out["..."] = f"{len(v) - keys} more"
        return out
    if isinstance(v, list):
        return [short(x, keys) for x in v[:1]] + ([f"...+{len(v) - 1}"] if len(v) > 1 else [])
    if isinstance(v, str) and len(v) > 40:
        return f"{v[:10]}...({len(v)})"
    return v


def strip(e):
    b = e.get("body")
    if e.get("dir") == "c2s" and isinstance(b, list):
        return [{k: v for k, v in m.items() if k not in NOISE_C2S} for m in b if isinstance(m, dict)]
    if e.get("dir") == "s2c" and isinstance(b, dict):
        return {k: v for k, v in b.items() if k not in NOISE_S2C}
    return b


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--from", dest="start", type=int, default=0)
    ap.add_argument("--full", type=int)
    ap.add_argument("--width", type=int, default=300)
    a = ap.parse_args()
    for line in open(a.path, encoding="utf-8"):
        e = json.loads(line)
        if a.full is not None:
            if e["seq"] == a.full:
                print(json.dumps(e, ensure_ascii=False, indent=1))
            continue
        if e["seq"] < a.start:
            continue
        if e["kind"] == "ws":
            text = json.dumps(short(strip(e)), ensure_ascii=False)
            print(e["seq"], e["dir"], e["size"], text[: a.width])
        elif e["kind"] == "http":
            print(e["seq"], "HTTP", e["method"], e["url"], e["status"])
        else:
            print(e["seq"], e["kind"].upper(), e.get("url", ""), e.get("code", ""), e.get("error", ""))


if __name__ == "__main__":
    main()
