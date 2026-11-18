"""
Checks daily and weekly guide tasks.

Offline (always):
  - enemy counts per story stage equal the kill gains recorded in the captures
  - the task seed equals the last captured mission/get_list plus the updates after it
  - recorded day 1416: point_reward pays 1500 account EXP + 60 crystals for 100 points;
    weekly_achievement_reward completes weekly_achieve_001; weekly_point_reward pays weekly_01
  - scores stop once a task is finished; a new day starts daily tasks again
With --port (a running server; writes server/state/account.json):
  - login counts DAILY_LOGIN; a Simulation clear counts its stamina; a won battle counts kills
  - mission/get_list shows the account's scores; point_reward pays once, then is refused

Usage: python -I server/tasks_test.py [--port 13702]
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from tasks import Tasks, day_of, week_of  # noqa: E402

DB = Path(__file__).resolve().parent.parent / "data" / "db"
DAY_1416 = 1794908000   # a moment on server day 1416 (week 203)


class FakeAccount:
    user_id = "1"

    def __init__(self, missions):
        self.data = {"missions": missions}

    def save(self):
        pass


def offline() -> dict:
    checks = {}
    t = Tasks(FakeAccount(Tasks.seed({}))).t
    nodes = {r["id"]: r for r in json.loads((DB / "story_map(battle)@story_map_node.json").read_text(encoding="utf-8"))}
    from snapshots import SnapshotBuilder
    sb = SnapshotBuilder()
    for node, kills in (("battle_node_01_01_1", 3), ("battle_node_01_01_2", 5),
                        ("battle_node_01_01_6", 4), ("battle_node_01_01_16", 7)):
        got = t.enemies(sb.describe("story", nodes[node]["node_multiple_link"])["waves"])
        checks[f"kills {node}: {got} (recorded {kills})"] = got == kills

    from replay_server import CAPTURES, ReplayStore
    store = ReplayStore()
    store.load(CAPTURES)
    seed = Tasks.seed(store.task_seed)
    last = store.by_key["mission/get_list"]
    checks["seed: every task of the last get_list"] = {e["res_id"] for e in last["daily_achieve"]} <= set(seed["daily"]) \
        and {e["res_id"] for e in last["weekly_achieve"]} <= set(seed["weekly"])
    checks["seed: later Simulation clears counted (weekly_achieve_003 > 140)"] = seed["weekly"]["weekly_achieve_003"]["score"] > 140

    # day 1416 as recorded: daily 001 (1/1), 006 (12/10), 007 (3/3) finished; weekly 001 finished
    m = {"daily": {"daily_achieve_001": {"score": 1, "issued_time": DAY_1416, "version": 0},
                   "daily_achieve_006": {"score": 9, "issued_time": DAY_1416, "version": 0},
                   "daily_achieve_007": {"score": 3, "issued_time": DAY_1416, "version": 0}},
         "weekly": {"weekly_achieve_001": {"score": 1, "issued_time": DAY_1416, "complete_time": 0, "version": 0}},
         "points": {"day_id": 0, "day_point": 0, "week_id": 0, "week_point": 0}, "login_day": 1416}
    tk = Tasks(FakeAccount(m))
    c = tk.event("KILL_FACTION__ID_SPOT", add=3, now=DAY_1416)
    checks["kill +3 on 9/10 -> 12"] = c["daily_achievement"][0]["score"] == 12
    checks["finished task stops counting"] = tk.event("KILL_FACTION__ID_SPOT", add=5, now=DAY_1416) == {}
    r = {"qid": 1}
    checks["point_reward: ok"] = tk.claim_daily_points(r, now=DAY_1416) == ""
    checks["point_reward: 1500 account EXP"] = r["item_result"]["fake_items"]["3900013"]["diff"] == 1500
    checks["point_reward: 60 crystals"] = r["item_result"]["currency"]["2000004"]["diff"] == 60
    checks["point_reward: point_entity day 1416, 100 points"] = r["point_entity"]["day_id"] == 1416 \
        and r["point_entity"]["day_point"] == 100 and r["point_entity"]["week_id"] == 203
    checks["point_reward: weekly_achieve_005 +100"] = \
        r["mission_condition"]["condition"]["weekly_achievement"][0]["score"] == 100
    checks["point_reward again: refused"] = tk.claim_daily_points({"qid": 2}, now=DAY_1416) != ""
    r = {"qid": 3}
    checks["weekly_achievement_reward: completes weekly_achieve_001"] = tk.claim_weekly_tasks(r, now=DAY_1416) == "" \
        and next(e for e in r["weekly_achieve"] if e["res_id"] == "weekly_achieve_001")["complete_time"] == DAY_1416
    r = {"qid": 4}
    checks["weekly_point_reward: weekly_01 (15 crystals, 200 x 2000057)"] = \
        tk.claim_weekly_points(r, now=DAY_1416) == "" and r["item_result"]["currency"]["2000004"]["diff"] == 15 \
        and r["item_result"]["currency"]["2000057"]["diff"] == 200 and r["point_entity"]["week_point"] == 100
    next_day = DAY_1416 + 86400
    c = tk.event("KILL_FACTION__ID_SPOT", add=2, now=next_day)
    checks["next day: daily task starts again"] = c["daily_achievement"][0]["score"] == 2 \
        and day_of(c["daily_achievement"][0]["issued_time"]) == 1417
    checks["next day: old daily entries not listed"] = {e["res_id"] for e in tk.entries("daily", next_day)} == \
        {"daily_achieve_006"}
    checks["next day: weekly entries still listed"] = len(tk.entries("weekly", next_day)) == 2
    checks["next day: login counts the day"] = "weekly_achievement" in tk.login(now=next_day) \
        and tk.login(now=next_day) == {}
    checks["week of day 1422 is 204"] = week_of(1422) == 204
    return checks


async def online(port: int) -> dict:
    from progress_test import call, session
    checks = {}
    async with session(port) as ws:
        await ws.recv()
        u = await call(ws, 1, "load", cmd="user", world_id="world_live_asia")
        gl = await call(ws, 2, "mission", cmd="get_list")
        daily = {e["res_id"]: e["score"] for e in gl["daily_achieve"]}
        checks["login: daily login task done"] = daily.get("daily_achieve_001") == 1
        stamina0 = daily.get("daily_achieve_005", 0)
        await call(ws, 3, "simulation", cmd="enter_savedata_stage", res_id="growth_gold_1",
                   drop_count=1, savedata_team_idx=1, is_boss_mode=False)
        await call(ws, 4, "battle", cmd="battle_start")
        be = await call(ws, 5, "battle", cmd="battle_end", game_result="BATTLE_RESULT_TYPE_REWARD",
                        finished_condition="default2")
        c = await call(ws, 6, "stage", cmd="clear_stage", is_emergency_exit=False, is_accel_skip=False)
        got = {e["res_id"]: e["score"] for e in c.get("mission_condition", {}).get("condition", {})
               .get("daily_achievement", [])}
        if stamina0 < 120:
            checks["clear: stamina task +20"] = got.get("daily_achieve_005") == stamina0 + 20
        gl = await call(ws, 7, "mission", cmd="get_list")
        daily = {e["res_id"]: e["score"] for e in gl["daily_achieve"]}
        checks["get_list: scores from the account"] = daily.get("daily_achieve_005", 0) >= min(120, stamina0 + 20)
        kills = {e["res_id"]: e["score"] for e in be.get("mission_condition", {}).get("condition", {})
                 .get("daily_achievement", [])}
        checks["battle_end: kill task reported or already finished"] = "daily_achieve_006" in kills \
            or daily.get("daily_achieve_006", 0) >= 10
        r1 = await call(ws, 8, "guide_system", cmd="point_reward")
        r2 = await call(ws, 9, "guide_system", cmd="point_reward")
        checks["point_reward: pays (or nothing earned), then refused"] = r2.get("res") == "error" and (
            r1.get("res") == "error" or r1["point_entity"]["day_point"] > 0)
    return checks


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int)
    args = ap.parse_args()
    checks = offline()
    if args.port:
        checks.update(asyncio.run(online(args.port)))
    for name, ok in checks.items():
        print(("ok   " if ok else "FAIL ") + name)
    ok = all(checks.values())
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
