"""
Checks Chaos runs against a running server (writes server/state).

  - a Chaos battle after a Simulation battle is the Chaos battle (its own team), not the
    battle prepared for the Simulation stage

Usage: python -I server/chaos_test.py --port 13702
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
    ap.add_argument("--port", type=int, default=13702)
    checks = asyncio.run(online(ap.parse_args().port))
    for name, ok in checks.items():
        print(("ok   " if ok else "FAIL ") + name)
    ok = all(checks.values())
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
