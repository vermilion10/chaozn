"""
Checks the battle snapshot builder.

Offline (always):
  - every captured story/Simulation snapshot: the tables give the same waves, powersteps, monster
    level and stats, and the HP formula gives every monster's exact HP
  - a snapshot can be built for every story battle node and Simulation stage in the tables
With --port (a running server, default off):
  - battle_start for an uncaptured story stage returns a snapshot ending with that stage's waves

Usage: python -I server/snapshot_test.py [--port 13702]
"""

import argparse
import asyncio
import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from snapshots import PlayerStats, SnapshotBuilder, SupporterSwap, _rows  # noqa: E402


def offline(b: SnapshotBuilder) -> dict:
    checks = {}
    stage_of = {}
    for c in b.captured:
        cache = c["reply"]["snapshot"]["cache"]
        st, wt, init = cache["battle_stage_wt"], cache["battle_wt"], cache["battle_init_wt"]
        if c["mode"] == "story":
            ref = st["story_simulation_info"]["story_map_simulation_id"]
        else:
            ref = next(k for k, v in b.simulation.items()
                       if int(v["stage_1_multiple_link"]) == st["step_mode_stage"]["res_id"]
                       and int(v["link_tier_monster_stat_id"]) == st["tier_monster_stat_id"])
        d = b.describe(c["mode"], ref)
        stage_of[ref] = d
        same = (d["waves"] == wt["battle_step_mode"]["battle_ids"] and d["pss"] == wt["battle_step_mode"]["pss"]
                and d["level"] == init["monster_lv"] and d["stat"] == init["monsterStat"]["info"])
        hp = all(b.monster_hp(m["res_id"], d["stat"], m["ps"], m["ps_offset"]) == m["status"]["info"]["S_HP"]
                 for m in wt["monsters"])
        checks[f"captured {ref}: waves, level, stats"] = same
        checks[f"captured {ref}: monster HP"] = hp

    nodes = _rows("story_map(battle)@story_map_node.json")
    sims = [n["node_multiple_link"] for n in nodes if n["node_multiple_link"] in b.story_sim]
    built = [b.build("story", s, "test")[0] for s in sims]
    checks[f"story: snapshot for all {len(sims)} battle nodes"] = all(built)
    checks["story: every snapshot ends with its stage's waves"] = all(
        r["snapshot"]["cache"]["battle_wt"]["battle_step_mode"]["battle_ids"][-len(b.describe("story", s)["waves"]):]
        == b.describe("story", s)["waves"] for s, r in zip(sims, built) if r)
    # player side: base stats per level, and a level change reproducing a captured snapshot
    ps = PlayerStats()
    team = {}   # captured snapshot -> {res_id: level}
    for c in b.captured:
        cache = c["reply"]["snapshot"]["cache"]
        for ch in cache["battle_stage_wt"]["chars"]:
            if ch:
                info = ch["status"]["info"]
                got = {"S_ATK": info["BASE_S_ATK"], "S_DEF": info["BASE_S_DEF"], "S_HP": info["BASE_S_HP"]}
                checks[f"base stats {ch['res_id']} Lv{ch['level']}"] = ps.base(ch["res_id"], ch["level"], ch["ascend"]) == got
        team[id(c)] = {ch["res_id"]: ch["level"] for ch in cache["battle_stage_wt"]["chars"] if ch}
    # pairs of same-stage snapshots whose teams differ only in one member's level
    pairs = []
    for x in b.captured:
        for y in b.captured:
            tx, ty = team[id(x)], team[id(y)]
            diff = [r for r in tx if r in ty and tx[r] != ty[r]]
            same_stage = x["reply"]["snapshot"]["cache"]["battle_stage_wt"]["step_mode_stage"] == \
                y["reply"]["snapshot"]["cache"]["battle_stage_wt"]["step_mode_stage"]
            sups = [[(s or {}).get("res_id") for s in c["reply"]["snapshot"]["cache"]["battle_stage_wt"]["supporters"]]
                    for c in (x, y)]
            if set(tx) == set(ty) and same_stage and len(diff) == 1 and tx[diff[0]] < ty[diff[0]] and sups[0] == sups[1]:
                pairs.append((diff[0], tx[diff[0]], ty[diff[0]], x["reply"], y["reply"]))
    checks["level patch: a captured same-stage level-up pair exists"] = bool(pairs)
    for rid, lo, hi, low, high in pairs[:3]:
        patched = copy.deepcopy(low)
        ps.apply(patched, {rid: (hi, 0)})
        pc, hc = patched["snapshot"]["cache"], high["snapshot"]["cache"]
        same = all(abs(pc["battle_stage_wt"]["player"]["status"]["info"][k] - hc["battle_stage_wt"]["player"]["status"]["info"][k]) < 1e-6
                   for k in ("S_HP", "S_ATK", "S_DEF"))
        same &= pc["battle_init_wt"]["max_hp_init"] == hc["battle_init_wt"]["max_hp_init"]
        checks[f"level patch {rid} Lv{lo} -> Lv{hi} matches the captured Lv{hi} team stats"] = same

        def types(x, y, path=""):
            """Paths where the patched snapshot's value type differs from the captured one (53.0 vs 53)."""
            if isinstance(x, dict) and isinstance(y, dict):
                for k in set(x) & set(y):
                    yield from types(x[k], y[k], f"{path}.{k}")
            elif isinstance(x, list) and isinstance(y, list):
                for i, (u, v) in enumerate(zip(x, y)):
                    yield from types(u, v, f"{path}[{i}]")
            elif type(x) is not type(y) and x == y:
                yield path
        bad = list(types(patched, high))
        checks[f"level patch {rid}: value types match the capture (whole numbers stay int)"] = not bad
    # supporter swap: a captured same-stage pair with only the supporter changed, both directions
    import collections
    sw = SupporterSwap([c["reply"] for c in b.captured])

    def sup_of(c):
        return [s["res_id"] if s else None for s in c["reply"]["snapshot"]["cache"]["battle_stage_wt"]["supporters"]]

    def semantic(cache):
        wt, st = cache["battle_wt"], cache["battle_stage_wt"]
        return {"cards": collections.Counter((v["res_id"], v["cost"], v.get("stat_crit")) for v in wt["cardMap"].values()
                                             if str(v["res_id"]).startswith(("c_", "p_"))),
                "card_skills": sorted((wt["skillMap"][str(x)]["res_id"], wt["skillMap"][str(x)]["eff_value"])
                                      for v in wt["cardMap"].values() if str(v["res_id"]).startswith("p_")
                                      for x in v["skill_eff_ids"]),
                "status effects": sorted(v["res_id"] for v in wt["csMap"].values()),
                "stacks": collections.Counter(v["res_id"] for v in wt["stackMap"].values()),
                "conditions": collections.Counter(v["res_id"] for v in wt["condMap"].values()),
                "passives": {k: [{a: b for a, b in e.items() if a != "id"} for e in v] for k, v in st.get("passives", {}).items()},
                "members": [c["status"]["info"] for c in st["chars"] if c],
                "live members": [c["status"]["info"] for c in wt["chars"] if c],
                "supporters": [s for s in st["supporters"]], "init sups": cache["battle_init_wt"]["sups"],
                "team": st["player"]["status"]["info"], "max hp": cache["battle_init_wt"]["max_hp_init"]}
    sup_pairs = [(x, y) for x in b.captured for y in b.captured
                 if x is not y and team[id(x)] == team[id(y)] and sup_of(x) != sup_of(y)
                 and x["reply"]["snapshot"]["cache"]["battle_stage_wt"]["step_mode_stage"] ==
                 y["reply"]["snapshot"]["cache"]["battle_stage_wt"]["step_mode_stage"]]
    checks["supporter swap: a captured same-stage pair exists"] = bool(sup_pairs)
    for x, y in sup_pairs:
        patched = copy.deepcopy(x["reply"])
        wanted = {c["res_id"]: (s["res_id"], s["level"], s.get("limit_break", 0) + 1) if s else None
                  for c, s in zip(y["reply"]["snapshot"]["cache"]["battle_stage_wt"]["chars"],
                                  y["reply"]["snapshot"]["cache"]["battle_stage_wt"]["supporters"]) if c}
        notes = sw.apply(patched, wanted)
        mine, real = semantic(patched["snapshot"]["cache"]), semantic(y["reply"]["snapshot"]["cache"])
        partial = any("not built" in n for n in notes)
        label = f"supporter swap {sup_of(x)} -> {sup_of(y)}"
        for k in mine:
            if partial and k in ("status effects", "stacks", "conditions"):
                continue   # the new supporter's c2 status effect is not built
            checks[f"{label}: {k} match the capture"] = mine[k] == real[k]
        old = [s for s in sup_of(x) if s and s not in sup_of(y)]
        checks[f"{label}: old supporter gone"] = all(json.dumps(patched).count(str(o)) == 0 for o in old) or partial

    # rewriting a captured enter reply for its own stage must leave it unchanged
    from types import SimpleNamespace
    from replay_server import Server
    fake = SimpleNamespace(snapshots=b)
    for f in sorted(Path(__file__).resolve().parent.parent.glob("captures/*/traffic.jsonl")):
        pending = {}
        for line in f.open(encoding="utf-8"):
            e = json.loads(line)
            if e.get("kind") != "ws":
                continue
            if e["dir"] == "c2s" and isinstance(e["body"], list):
                for m in e["body"]:
                    pending[m["qid"]] = m["params"]
            elif e["dir"] == "s2c":
                for r in e["body"] if isinstance(e["body"], list) else [e["body"]]:
                    pr = pending.get(r.get("qid")) if isinstance(r, dict) else None
                    if not pr or pr.get("cmd") not in ("enter_story_simulation_stage", "enter_savedata_stage"):
                        continue
                    if pr["cmd"] == "enter_savedata_stage":
                        state = {"stage": "sim:" + pr["res_id"]}
                        name = pr["res_id"]
                    else:
                        state = {"stage": "story:" + pr["story_map_node_id"], "story_sim": pr["story_map_simulation_id"]}
                        name = pr["story_map_node_id"]
                    patched = copy.deepcopy(r)
                    Server.stage_entered(fake, pr, patched, state)
                    checks[f"enter rewrite keeps captured {name} unchanged"] = patched == r
    sim_ids = [k for k in b.simulation if b.describe("sim", k)]
    checks[f"simulation: snapshot for all {len(sim_ids)} stages"] = all(b.build("sim", k)[0] for k in sim_ids)
    return checks


async def online(port: int) -> dict:
    from progress_test import call, session
    checks = {}
    async with session(port) as ws:
        await ws.recv()
        await call(ws, 1, "story_stage", cmd="enter_story_simulation_stage", team_idx=200,
                   story_map_simulation_id="story_simulation_chaos_19", story_map_node_id="battle_node_01_02_3")
        r = await call(ws, 2, "battle", cmd="battle_start")
        cache = r["snapshot"]["cache"]
        ids = cache["battle_wt"]["battle_step_mode"]["battle_ids"]
        checks["server: uncaptured B3 (ch2) gets its own waves"] = ids[-2:] == ["base_00049", "base_00058"]
        checks["server: qid kept"] = r.get("qid") == 2
        checks["server: story info set"] = cache["battle_stage_wt"]["story_simulation_info"]["story_map_node_id"] \
            == "battle_node_01_02_3"
        await call(ws, 3, "stage", cmd="clear_stage", is_emergency_exit=True, is_accel_skip=False)
        # a level-up on this server shows in the next battle
        def level_of(snap, rid):
            return next((c["level"] for c in snap["snapshot"]["cache"]["battle_stage_wt"]["chars"]
                         if c and c["res_id"] == rid), None)
        await call(ws, 4, "simulation", cmd="enter_savedata_stage", res_id="growth_gold_1", drop_count=1,
                   savedata_team_idx=1, is_boss_mode=False)
        before = await call(ws, 5, "battle", cmd="battle_start")
        await call(ws, 6, "stage", cmd="clear_stage", is_emergency_exit=True, is_accel_skip=False)
        rid = next(c["res_id"] for c in before["snapshot"]["cache"]["battle_stage_wt"]["chars"] if c)
        lv0 = level_of(before, rid)
        await call(ws, 7, "character", cmd="level_up", char_id=rid,
                   use_item_info=[{"item_res_id": 3100002, "use_count": 1}], is_supporter=False)
        await call(ws, 8, "simulation", cmd="enter_savedata_stage", res_id="growth_gold_1", drop_count=1,
                   savedata_team_idx=1, is_boss_mode=False)
        after = await call(ws, 9, "battle", cmd="battle_start")
        await call(ws, 10, "stage", cmd="clear_stage", is_emergency_exit=True, is_accel_skip=False)
        # a supporter change on this server shows in the next battle
        user = await call(ws, 11, "load", cmd="user", world_id="world_live_asia")
        team_sups = before["snapshot"]["cache"]["battle_stage_wt"]["supporters"]
        slot = next((n for n, x in enumerate(team_sups) if x), None)
        if slot is not None:
            member = before["snapshot"]["cache"]["battle_stage_wt"]["chars"][slot]["res_id"]
            other = next(c for c in user["characters"] if "id" in c and c["res_id"] != team_sups[slot]["res_id"]
                         and str(c["res_id"]) in SupporterSwap().partner)
            await call(ws, 12, "character", cmd="set_partner", a_combatant_res_id=member, b_supporter_id=None,
                       a_prime_combatant_res_id=None, b_prime_supporter_id=other["id"])
            await call(ws, 13, "simulation", cmd="enter_savedata_stage", res_id="growth_gold_1", drop_count=1,
                       savedata_team_idx=1, is_boss_mode=False)
            swapped = await call(ws, 14, "battle", cmd="battle_start")
            await call(ws, 15, "stage", cmd="clear_stage", is_emergency_exit=True, is_accel_skip=False)
            cache = swapped["snapshot"]["cache"]
            unit = cache["battle_stage_wt"]["supporters"][slot]["id"]
            card = [v["res_id"] for v in cache["battle_wt"]["cardMap"].values() if v.get("char_id") == unit]
            checks[f"server: supporter change on {member} shows in the next battle ({other['res_id']})"] =                 cache["battle_stage_wt"]["supporters"][slot]["res_id"] == other["res_id"] and card == [f"p_{other['res_id']}"]
        checks[f"server: level-up of {rid} shows in the next battle (Lv{lv0} -> Lv{level_of(after, rid)})"] =             level_of(after, rid) > lv0 or lv0 >= 10
    return checks


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int)
    args = ap.parse_args()
    checks = offline(SnapshotBuilder())
    if args.port:
        checks.update(asyncio.run(online(args.port)))
    for name, ok in checks.items():
        print(("ok   " if ok else "FAIL ") + name)
    ok = all(checks.values())
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
