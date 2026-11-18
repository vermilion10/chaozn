"""
Checks story rewards and account level against a running server (default port 13702):
  - complete_episode pays the node's story_map_reward once, with account EXP in exp_result
  - a story battle clear pays its reward plus the missions met (clear / within 15 / within 12 turns)
  - a retreat pays nothing; Simulation clears give account EXP
  - account level and EXP survive a reconnect, and earned missions show in mission/get_list

Note: writes server/state/progress.json and account.json; back them up first if they matter.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from progress_test import call, session  # noqa: E402

DB = Path(__file__).resolve().parent.parent / "data" / "db"
GOLD, CRYSTAL = "2000001", "2000004"


def table(name):
    return json.loads((DB / name).read_text(encoding="utf-8"))


def level_start(levels, lv):
    return sum(levels[n] for n in range(1, lv))


async def user(ws, qid):
    u = (await call(ws, qid, "load", cmd="user", world_id="world_live_asia"))["user"]
    return u["lv"], u["exp"]


async def run(port):
    levels = {int(r["id"]): int(r["require_exp"]) for r in table("account_level@account_level.json")}
    rewards = {r["id"]: r for n in ("story_map_reward@story_map_reward.json",
                                    "story_map_reward(chn)@story_map_reward.json") for r in table(n)}
    nodes = {r["id"]: r for n in ("story_map(story)@story_map_node.json",
                                  "story_map(battle)@story_map_node.json") for r in table(n)}
    async with session(port) as ws:
        await ws.recv()
        done = set((await call(ws, 1, "story_system", cmd="get_completed_episode_ids"))["ids"])
    story = next(n for n in sorted(nodes) if n.startswith("nw_story_node_01_01_") and n not in done
                 and nodes[n]["node_type"] == "STORY_NODE_TYPE_STORY")
    battle = next(f"battle_node_01_0{c}_{i}" for c in (1, 2, 3) for i in range(1, 16)
                  if f"battle_node_01_0{c}_{i}" not in done
                  and nodes.get(f"battle_node_01_0{c}_{i}", {}).get("mission_1_link_story_map_condition_id", "none") != "none")
    mission = {k: nodes[battle][f"mission_{i}_link_story_map_condition_id"] for i, k in ((1, "a"), (2, "b"), (3, "c"))}

    def reward_of(node, item):
        row = rewards[nodes[node]["link_story_map_reward_id"]]
        return sum(int(row[f"reward_{i}_count"]) for i in range(8) if row[f"reward_{i}_link_item_id"] == item)

    checks = {}
    async with session(port) as ws:
        await ws.recv()
        lv0, exp0 = await user(ws, 1)
        print(f"start: lv {lv0}, exp {exp0}; story node {story}, battle node {battle}")

        # story episode, first time and replayed
        r = (await call(ws, 2, "story_system", cmd="complete_episode", res_id=story, replay=False))["result"]
        srr = r["story_reward_result"]
        gain = reward_of(story, "3900013")
        checks["episode: gold from table"] = srr["reward"]["currency"][GOLD]["diff"] == reward_of(story, GOLD)
        checks["episode: crystals from table"] = srr["reward"]["currency"][CRYSTAL]["diff"] == reward_of(story, CRYSTAL)
        checks["episode: account EXP gained"] = srr["exp_result"]["gain_exp"] == gain > 0
        exp1 = exp0 + gain
        lv1 = srr["exp_result"]["user_lv"]
        checks["episode: level and EXP-in-level match table"] = (
            level_start(levels, lv1) <= exp1 < level_start(levels, lv1 + 1)
            and srr["exp_result"]["user_exp"] == exp1 - level_start(levels, lv1))
        r = (await call(ws, 3, "story_system", cmd="complete_episode", res_id=story, replay=False))["result"]
        checks["episode again: no reward"] = r["story_reward_result"]["reward"] == {} \
            and r["story_reward_result"]["exp_result"]["gain_exp"] == 0

        # story battle: retreat, then a clear in 14 turns (meets the 15-turn mission, not the 12-turn one)
        enter = dict(cmd="enter_story_simulation_stage", team_idx=200,
                     story_map_simulation_id=nodes[battle]["node_multiple_link"], story_map_node_id=battle)
        e = await call(ws, 4, "story_stage", **enter)
        checks["enter: reply names this node (next-stage target)"] =             e["playing_stage_info"]["story_simulation_info"]["story_map_node_id"] == battle and             e["playing_stage_info"]["stage_id"] == e["stage_info"]["res_id"]
        c = (await call(ws, 5, "stage", cmd="clear_stage", is_emergency_exit=True, is_accel_skip=False))["return_info"]
        checks["retreat: no reward, no missions"] = c["episode_stage_result"] == {"res_id": battle, "is_clear": False} \
            and c["reward_story_mission"] == {} and c["gain_user_exp"] == 0 and c["result"] == "FAIL"
        await call(ws, 6, "story_stage", **enter)
        await call(ws, 7, "battle", cmd="end_of_turn", turn=13, auto=True, battle_hash=[0, 0, 0])
        full = await call(ws, 8, "stage", cmd="clear_stage", is_emergency_exit=False, is_accel_skip=False)
        c = full["return_info"]
        esr = c["episode_stage_result"]
        bgain = reward_of(battle, "3900013")
        checks["battle: reward from table"] = esr["res_id"] == battle and esr["is_clear"] is True and \
            esr["story_reward_result"]["reward"]["currency"][GOLD]["diff"] == reward_of(battle, GOLD)
        checks["battle: gain_user_exp"] = c["gain_user_exp"] == bgain
        checks["battle: result CLEAR (never a borrowed retreat)"] = c["result"] == "CLEAR" and c["curr_floor"] > 0
        exp2 = exp1 + bgain
        checks["battle: result_user_lv/exp"] = c["result_user_exp"] == exp2 - level_start(levels, c["result_user_lv"])
        met = {m["res_id"] for m in full["mission_condition"]["condition"].get("story_map_condition", [])}
        checks["battle: clear + 15-turn missions met, 12-turn not"] = met == {mission["a"], mission["b"]}
        checks["battle: mission reward 2 x 5 crystals"] = c["reward_story_mission"]["currency"][CRYSTAL]["diff"] == 10

        # Simulation gives account EXP: stage exp (400) x runs
        await call(ws, 9, "simulation", cmd="enter_savedata_stage", res_id="growth_gold_1",
                   drop_count=2, savedata_team_idx=1, is_boss_mode=False)
        c = (await call(ws, 10, "stage", cmd="clear_stage", is_emergency_exit=False, is_accel_skip=False))["return_info"]
        checks["simulation x2: +800 account EXP"] = c["gain_user_exp"] == 800
        exp3 = exp2 + 800

    async with session(port) as ws:
        await ws.recv()
        lv, exp = await user(ws, 1)
        print(f"after reconnect: lv {lv}, exp {exp}")
        checks["persist: account EXP"] = exp == exp3
        checks["persist: account level"] = level_start(levels, lv) <= exp < level_start(levels, lv + 1)
        missions = {m["res_id"] for m in (await call(ws, 2, "mission", cmd="get_list"))["story_node_missions"]}
        checks["mission list: earned missions listed"] = {mission["a"], mission["b"]} <= missions
        checks["mission list: unmet mission absent"] = mission["c"] not in missions

    for name, ok in checks.items():
        print(("ok   " if ok else "FAIL ") + name)
    return all(checks.values())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=13702)
    ok = asyncio.run(run(ap.parse_args().port))
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
