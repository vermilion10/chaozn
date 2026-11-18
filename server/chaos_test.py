"""
Checks Chaos runs.

Offline (always):
  - replaying the recorded run through the run's HP tracker gives the recorded HP at every step
    (battle losses, rests 306 -> 333 and 61 -> 127)
  - a rest the recording didn't have heals 20% of max HP, and the next battle starts from it
With --port (a running server; writes server/state):
  - a Chaos battle after a Simulation battle is the Chaos battle (its own team), not the
    battle prepared for the Simulation stage

Usage: python -I server/chaos_test.py [--port 13702]
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

CHAOS_ENTER = {"stage_component_res_id": 110000003, "is_psychosis_mode": False,
               "chaos_info": {"embody_info": {"embody_chaos_define_id": "embody_chaos_01",
                                              "embody_chaos_list_id": "embody_chaos_01_01"},
                              "chaos_id": "chaos_01", "is_psychosis_mode": False}}


def recorded_run():
    """(key, params, reply) of the newest recorded Chaos run, in order (first enter to clear_stage)."""
    import json
    from replay_server import CAPTURES, command_key
    path = sorted(p for p in CAPTURES.glob("*/traffic.jsonl") if '"enter_embody_chaos_stage"' in p.read_text(encoding="utf-8"))[-1]
    pend, out = {}, []
    for line in open(path, encoding="utf-8"):
        ev = json.loads(line)
        if ev.get("kind") != "ws" or ev.get("body") is None:
            continue
        for m in ev["body"] if isinstance(ev["body"], list) else [ev["body"]]:
            if not isinstance(m, dict):
                continue
            if ev["dir"] == "c2s" and "qid" in m:
                pend[(ev["flow"], m["qid"])] = (command_key(m), m.get("params") or {})
            elif ev["dir"] != "c2s" and (ev["flow"], m.get("qid")) in pend:
                k, pa = pend.pop((ev["flow"], m.get("qid")))
                out.append((k, pa, m))
    start = next(i for i, x in enumerate(out) if x[0] == "chaos/enter_embody_chaos_stage")
    end = next(i for i, x in enumerate(out) if i > start and x[0] == "stage/clear_stage")
    return out[start:end + 1]


def hp_of(key, reply):
    if key == "battle/battle_start":
        return reply["snapshot"]["cache"]["battle_init_wt"].get("init_curhp")
    if key == "battle/battle_end":
        return reply["battle_info"]["char"]["status"]["info"]["S_CURRENT_HP"]
    if key == "safety_spot/select":
        return next((a["hp"] for a in reply.get("actions") or [] if "hp" in a), None)
    return ((reply.get("player") or {}).get("status") or {}).get("info", {}).get("S_CURRENT_HP")


def offline() -> dict:
    import copy
    from chaos import ChaosRun
    checks, run, state = {}, ChaosRun(), {}
    steps = recorded_run()
    wrong = []
    for key, params, reply in steps:
        want = hp_of(key, reply)
        mine = copy.deepcopy(reply)
        run.apply(key, params, mine, state)
        if want is not None and hp_of(key, mine) != want:
            wrong.append((key, hp_of(key, mine), want))
    checks[f"recorded run: HP matches at every step ({len(steps)} replies)"] = not wrong
    rests = [(hp_of(k, r)) for k, p, r in steps if k == "safety_spot/select" and p.get("ability_id") == "safety_ability_rest"]
    checks[f"recorded run: rests heal as recorded {rests}"] = not wrong and rests == [333, 127]
    # a rest the recording didn't have: from 61 of 333, +66, and the next battle starts there
    state = {"chaos_hp": 61, "chaos_max": 333}
    rest = next(copy.deepcopy(r) for k, p, r in steps if k == "safety_spot/select")
    run.apply("safety_spot/select", {"ability_id": "safety_ability_rest"}, rest, state)
    battle = copy.deepcopy(next(r for k, p, r in steps if k == "battle/battle_start"))
    run.apply("battle/battle_start", {}, battle, state)
    checks["extra rest: 61 -> 127, next battle starts at 127"] = state["chaos_hp"] == 127 and         hp_of("battle/battle_start", battle) == 127 and         battle["snapshot"]["cache"]["battle_stage_wt"]["player"]["status"]["info"]["S_CURRENT_HP"] == 127
    if wrong:
        print("  first differences:", wrong[:5])
    return checks


def team(reply):
    return [c["res_id"] for c in reply["snapshot"]["cache"]["battle_stage_wt"]["chars"] if c]


async def online(port: int) -> dict:
    from progress_test import call, session
    checks = {}
    async with session(port) as ws:
        await ws.recv()
        await call(ws, 1, "load", cmd="user", world_id="world_live_asia")
        await call(ws, 2, "simulation", cmd="enter_savedata_stage", res_id="growth_gold_1", drop_count=1,
                   savedata_team_idx=1, is_boss_mode=False)
        sim = await call(ws, 3, "battle", cmd="battle_start")
        await call(ws, 4, "stage", cmd="clear_stage", is_emergency_exit=True, is_accel_skip=False)
        enter = await call(ws, 5, "chaos", cmd="enter_embody_chaos_stage", **CHAOS_ENTER)
        await call(ws, 6, "stage", cmd="enter_spot", info={"spot_id": 1})
        battle = await call(ws, 7, "battle", cmd="battle_start")
        run_team = [c["res_id"] for c in enter["stage_info"]["chars"] if c]
        checks[f"chaos battle has the run's team {run_team} (Simulation had {team(sim)})"] = team(battle) == run_team
        checks["chaos battle is a Chaos stage"] = str(battle["snapshot"]["cache"]["battle_stage_wt"].get(
            "ingame_content_config_id", "")).startswith("content_chaos")
    # the client reconnects by itself mid-battle; the battle must still end as this Chaos battle
    async with session(port) as ws:
        await ws.recv()
        end = await call(ws, 8, "battle", cmd="battle_end", game_result="BATTLE_RESULT_TYPE_REWARD",
                         finished_condition="default2")
        checks["after a reconnect, battle_end is the Chaos spot's (spot_state, floor)"] = \
            "spot_state" in end and "floor" in end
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
