"""
Checks progress tracking against a running server (default port 13702):
  - complete_episode / set_outgame_tutorial_complete / show_unlock_popup replies echo the
    requested ids, even when the server has no recording for them
  - the ids show up in the login lists after a reconnect

Note: this writes test ids into server/state/progress.json; back it up first if it matters.
"""

import argparse
import asyncio
import json
import ssl
import sys
from pathlib import Path

from websockets.asyncio.client import connect

sys.path.insert(0, str(Path(__file__).parent))
import selftest as t  # noqa: E402

EPISODE, TUTORIAL, UNLOCK = "test_episode_x", "out_tuto_test_x", "unlock_test_x"


async def call(ws, qid, family, **params):
    await ws.send(json.dumps([{"cmd": family, "qid": qid, "params": params}]))
    return json.loads(await ws.recv())


def session(port):
    ctx = ssl.create_default_context(cafile=str(t.CA_PEM))
    return connect(f"wss://{t.HOST}:{port}/api/", ssl=ctx, host="127.0.0.1", port=port,
                   server_hostname=t.HOST, subprotocols=["game-v1"], max_size=None)


async def run(port):
    checks = {}
    async with session(port) as ws:
        await ws.recv()
        r = await call(ws, 1, "story_system", cmd="start_episode", res_id=EPISODE)
        checks["start_episode echoes id"] = r.get("res_id") == EPISODE
        r = await call(ws, 2, "story_system", cmd="complete_episode", res_id=EPISODE, replay=False)
        checks["complete_episode echoes id"] = r["result"].get("res_id") == EPISODE
        r = await call(ws, 3, "outgame_tutorial", cmd="set_outgame_tutorial_complete", res_id=TUTORIAL)
        checks["tutorial complete echoes id"] = r.get("complete_tutorial_ids") == [TUTORIAL]
        r = await call(ws, 4, "unlock", cmd="show_unlock_popup", show_unlock_id_list=[UNLOCK])
        checks["unlock popup echoes id"] = r.get("unlock_list") == [UNLOCK]
    async with session(port) as ws:
        await ws.recv()
        r = await call(ws, 1, "story_system", cmd="get_completed_episode_ids")
        checks["episode in login list"] = EPISODE in r["ids"]
        r = await call(ws, 2, "outgame_tutorial", cmd="get_outgame_tutorial_ids")
        checks["tutorial in login list"] = TUTORIAL in r["outgame_tutorial_ids"]
        r = await call(ws, 3, "unlock", cmd="get_unlock_list")
        checks["unlock in login list"] = r["unlocks"].get(UNLOCK, {}).get("show_unlock_ui") is True
    for name, ok in checks.items():
        print(("ok   " if ok else "FAIL ") + name)
    return all(checks.values())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=13702)
    a = ap.parse_args()
    ok = asyncio.run(run(a.port))
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
