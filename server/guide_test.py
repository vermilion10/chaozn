"""
Checks guide rewards against a running server (default port 13702):
  - guide_system/chapter_achievement_reward pays the chapter_achievement row once; a second claim is refused
  - claimed achievements show their complete_time in mission/get_list after a reconnect
  - guide_system/point_reward cashes in the finished daily tasks; a second claim is refused

Note: writes server/state/account.json; back it up first if it matters.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from progress_test import call, session  # noqa: E402

DB = Path(__file__).resolve().parent.parent / "data" / "db"


async def run(port):
    rows = {r["id"]: r for r in json.loads((DB / "chapter_achievement@chapter_achievement.json").read_text(encoding="utf-8"))}
    checks = {}
    async with session(port) as ws:
        await ws.recv()
        ml = await call(ws, 1, "mission", cmd="get_list")
        claimed = {e["res_id"] for e in ml["chapter_achieve"] if e.get("complete_time")}
        aid = next(i for i in sorted(rows) if i.startswith("chapter_0") and i not in claimed)
        row = rows[aid]
        r = await call(ws, 2, "guide_system", cmd="chapter_achievement_reward", achievement_ids=[aid])
        checks[f"claim {aid}: ok, entity for it"] = r.get("res") == "ok" and \
            [e["res_id"] for e in r["chapter_achievement_entities"]] == [aid]
        got = {**{k: v["diff"] for k, v in r["item_result"].get("fake_items", {}).items()},
               **{k: v["diff"] for cat in ("currency", "items") for k, v in r["item_result"].get(cat, {}).items()}}
        want = {row[f"reward_{n}_link_item_id"]: int(row[f"item_{n}_count"]) for n in (1, 2)}
        checks[f"claim {aid}: reward from table {want}"] = got == want
        r = await call(ws, 3, "guide_system", cmd="chapter_achievement_reward", achievement_ids=[aid])
        checks[f"claim {aid} again: refused"] = r.get("res") == "error"
        first = await call(ws, 4, "guide_system", cmd="point_reward")
        again = await call(ws, 5, "guide_system", cmd="point_reward")
        checks["daily point reward: at most one claim per day"] = again.get("res") == "error"
        checks["qids kept"] = first.get("qid") == 4 and again.get("qid") == 5
    async with session(port) as ws:
        await ws.recv()
        ml = await call(ws, 1, "mission", cmd="get_list")
        sys.path.insert(0, str(Path(__file__).parent))
        from account import Account
        pe = ml.get("point_entity") or {}
        if first.get("res") == "ok":
            checks["get_list: point_entity shows today's claimed points"] = \
                pe.get("day_id") == Account.day_id() and pe.get("day_point") == first["point_entity"]["day_point"] > 0
        checks[f"get_list: {aid} shows as claimed"] = any(e["res_id"] == aid and e.get("complete_time")
                                                          for e in ml["chapter_achieve"])
    for name, ok in checks.items():
        print(("ok   " if ok else "FAIL ") + name)
    return all(checks.values())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=13702)
    ok = asyncio.run(run(ap.parse_args().port))
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
