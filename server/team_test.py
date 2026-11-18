"""
Checks team changes in battle snapshots.

Offline (always): every recorded Simulation Gold 1 team is rebuilt from each other recorded team
(members taken from other recorded battles) and compared with the real battle: every id reference
resolves, and cards, card effects, status effects, triggers, conditions, stats, supporters,
equipment, team totals and deck lists match.
With --port (a running server; writes server/state/account.json): a team saved with
team_savedata_update is the team in the next Simulation battle and in the login's savedata_teams.

Usage: python -I server/team_test.py [--port 13702]
"""

import argparse
import asyncio
import collections
import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from team import TeamSwap, members  # noqa: E402


def integrity(reply):
    """Every id reference resolves."""
    c = reply["snapshot"]["cache"]
    st, wt = c["battle_stage_wt"], c["battle_wt"]
    errs = []
    cards, skills, stacks, conds, cs = (set(map(int, wt.get(t, {}))) for t in ("cardMap", "skillMap", "stackMap", "condMap", "csMap"))
    relics = set(map(int, wt.get("relicMap", {})))
    units = {c["id"] for c in wt["chars"]} | {wt["char"]["id"]} | {m["id"] for m in wt["monsters"]} | \
        {s["id"] for s in st.get("supporters") or [] if s}
    ents = cards | relics | units
    for k in ("all", "deck", "hand"):
        for x in wt["deck_info"].get(k, []):
            if x not in cards:
                errs.append(f"deck_info.{k} {x}")
    for x in wt.get("turn_draw_cards", []) + wt.get("lead_cards", []):
        if x not in cards:
            errs.append(f"draw/lead {x}")
    for k, card in wt["cardMap"].items():
        for s in card.get("skill_eff_ids", []):
            if s not in skills:
                errs.append(f"card {k} skill {s}")
        if card.get("char_id") not in ents:
            errs.append(f"card {k} char {card.get('char_id')}")
    for k, s in wt["skillMap"].items():
        p = s["parent"]
        ok = {"CARD": ents, "CS": cs, "SKILL": skills}.get(p["type"], set())
        if p["id"] not in ok:
            errs.append(f"skill {k} parent {p}")
        if s.get("stack_trigger") is not None and s["stack_trigger"] not in stacks:
            errs.append(f"skill {k} stack {s['stack_trigger']}")
        for f in ("caster_id", "action_char_id", "stat_source"):
            if s.get(f) not in ents:
                errs.append(f"skill {k} {f} {s.get(f)}")
    for k, v in wt["condMap"].items():
        if v["stack_id"] not in stacks:
            errs.append(f"cond {k} stack {v['stack_id']}")
    for k, v in wt.get("csMap", {}).items():
        for s in v.get("skillEffs", []):
            if s not in skills:
                errs.append(f"cs {k} skill {s}")
        for f in ("owner_id", "caster_id", "char_id", "action_target_id"):
            if v.get(f) not in ents:
                errs.append(f"cs {k} {f} {v.get(f)}")
    for t, ids in wt.get("timingMap", {}).items():
        for x in ids:
            if x not in stacks:
                errs.append(f"timing {t} {x}")
    for g, evs in wt.get("eventMaps", {}).items():
        for ev, val in evs.items():
            for x in (val if isinstance(val, list) else [y for l in val.values() for y in l]):
                if x not in conds:
                    errs.append(f"event {ev} {x}")
    for r, s in wt.get("userStackMap", {}).items():
        if s not in stacks:
            errs.append(f"userStack {r} {s}")
    for k, v in wt.get("stackParentMap", {}).items():
        if int(k) not in stacks:
            errs.append(f"stackParent {k}")
    for e in wt.get("ep_skill_deck", []):
        if e["card_id"] not in cards or e["char_id"] not in ents:
            errs.append(f"ep {e}")
    for k, r in wt.get("relicActionMap", {}).items():
        if int(k) not in skills or r not in relics:
            errs.append(f"relicAction {k}")
    for k, r in wt.get("relicStackMap", {}).items():
        if int(k) not in stacks or r not in relics:
            errs.append(f"relicStack {k}")
    ids = [int(k) for k in wt["cardMap"]] + list(relics) + list(units)
    dup = [x for x, n in collections.Counter(ids).items() if n > 1]
    if dup:
        errs.append(f"duplicate entity ids {dup}")
    for name, tbl in (("skill_id", skills), ("stack_id", stacks), ("cond_id", conds), ("cs_id", cs)):
        if tbl and wt.get(name, 0) <= max(tbl):
            errs.append(f"counter {name} {wt.get(name)} <= {max(tbl)}")
    if set(wt["deck_info"]["hand"]) != set(wt.get("turn_draw_cards", [])):
        errs.append("hand != turn draw")
    for c in wt["deck_info"]["hand"]:
        if wt["cardMap"][str(c)].get("card_place") != 2:
            errs.append(f"hand card {c} place {wt['cardMap'][str(c)].get('card_place')}")
    return errs


def summary(reply):
    c = reply["snapshot"]["cache"]
    st, wt, init = c["battle_stage_wt"], c["battle_wt"], c["battle_init_wt"]
    out = {}
    for i, ch in enumerate(st["chars"], 1):
        cards = sorted(v["res_id"] for v in wt["cardMap"].values() if v.get("char_id") == i)
        sk = sorted(s["res_id"] for s in wt["skillMap"].values() if s.get("caster_id") == i or s.get("action_char_id") == i)
        out[f"slot{i} {ch['res_id']} cards"] = cards
        out[f"slot{i} skills"] = sk
        out[f"slot{i} stats"] = {k: v for k, v in ch["status"]["info"].items()}
        out[f"slot{i} wt stats"] = wt["chars"][i - 1]["status"]["info"]
        sup = (st.get("supporters") or [None] * 3)[i - 1]
        out[f"slot{i} sup"] = sup and sup["res_id"]
    out["cs"] = sorted(v["res_id"] for v in wt.get("csMap", {}).values())
    out["stacks"] = sorted(v["res_id"] for v in wt["stackMap"].values())
    out["conds"] = sorted(v["res_id"] for v in wt["condMap"].values())
    out["named"] = sorted(wt.get("userStackMap", {}))
    out["player"] = st["player"]["status"]["info"]
    out["wt char"] = wt["char"]["status"]["info"]
    out["init hp"] = (init.get("max_hp_init"), init.get("init_curhp"))
    out["equip"] = sorted((e["res_id"], e["char_id"]) for e in st.get("equipments") or [])
    out["relic infos"] = sorted(json.dumps(e["changed_player_info_without_nonbattle"]["status"]["info"], sort_keys=True)
                                for e in st.get("equipments") or [])
    out["ep deck"] = sorted((e["char_res_id"], e["card_res_id"], e["cost"]) for e in wt["ep_skill_deck"])
    out["all"] = sorted((e["res_id"], e["char_id"]) for e in st["all"])
    out["spark"] = st["spark"]["spark_cards"]
    out["passives"] = {k: sorted(p["res_id"] for p in v) for k, v in (st.get("passives") or {}).items()}
    out["timing"] = sorted((t, len(v)) for t, v in wt.get("timingMap", {}).items())
    out["deck counts"] = {k: len(v) for k, v in wt["deck_info"].items() if isinstance(v, list)}
    IDS = {"id", "skill_id", "stack_id", "cs_id", "skill_eff_ids", "skillEffs", "parent", "caster_id", "owner_id",
           "action_char_id", "stat_source", "action_target_id", "card_id", "char_id", "skill_added", "stack_trigger",
           "stack_value0", "passive", "continueSkill", "card_place", "known", "dim", "available", "by_turn_draw", "outline",
           "final_count_value", "last_count_value"}   # the last two: monster pattern rolls of that recording

    def canon(o):
        if isinstance(o, dict):
            return {k: canon(v) for k, v in o.items() if k not in IDS}
        if isinstance(o, list):
            return [canon(x) for x in o]
        return o
    import re as _re

    def resolve(v):
        v = copy.deepcopy(v)
        for k in list(v):
            if _re.fullmatch(r"stack_(value|count)\d+", k):
                v[k] = wt["stackMap"].get(str(v[k]), {}).get("res_id", f"MISSING {v[k]}")
        return v
    for t in ("cardMap", "skillMap", "csMap", "stackMap", "condMap"):
        out["content " + t] = sorted(json.dumps(canon(resolve(v)), sort_keys=True) for v in wt.get(t, {}).values())
    out["setting"] = None
    for blk in wt["action_blocks"]:
        for a in blk["actions"]:
            if a["type"] == "action_deck_setting":
                out["setting"] = (a["max_hp"], a["hp"], sorted(v["res_id"] for v in a["card_map"].values()),
                                  sorted(a.get("relic_map", {}).keys().__len__() for _ in [0]))
            if a["type"] == "action_tactic_gauge":
                out["gauge"] = a["value"]
    return out





# Recorded Simulation Gold 1 battles: [team] -> the other recorded teams it can be rebuilt into.
# Known differences, not counted: which card is the lead card (picked at random) and the turn-0
# state of shared triggers that react to another member's equipment (cd_amt_ge01_ucard_1010).
TOLERATED = {"content cardMap", "content stackMap"}


def offline() -> dict:
    from snapshots import SnapshotBuilder, SupporterSwap
    checks = {}
    sb = SnapshotBuilder()
    snaps = sb.captured
    wave1 = sb.describe("sim", "growth_gold_1")["waves"][0]
    gold = [c for c in snaps if c["mode"] == "sim" and c["wave1"] == wave1]
    teams = {}
    for c in gold:
        teams[tuple(members(c["reply"]))] = c["reply"]   # newest per team
    for src_team, src in teams.items():
        for dst_team, real in teams.items():
            if src_team == dst_team:
                continue
            donors = [c["reply"] for c in snaps if c["reply"] is not real]
            rep = copy.deepcopy(src)
            notes = TeamSwap(donors).apply(rep, list(dst_team))
            # then the supporters, as the server does (from the account; here from the real battle)
            rst = real["snapshot"]["cache"]["battle_stage_wt"]
            notes += SupporterSwap(donors).apply(rep, {c["res_id"]: (sp["res_id"], sp["level"], sp.get("limit_break", 0) + 1)
                                                       if sp else None for c, sp in zip(rst["chars"], rst["supporters"]) if c})
            label = f"{list(src_team)} -> {list(dst_team)}"
            if any("no recorded battle" in n for n in notes):
                continue
            checks[f"{label}: ids resolve"] = not integrity(rep)
            a, b = summary(rep), summary(real)
            skip = set(TOLERATED)
            if any("never recorded" in n for n in notes):   # that supporter's status effects only exist in `real`
                skip |= {k for k in b if k.endswith(" skills") or k in ("cs", "stacks", "timing", "content csMap",
                                                                         "content skillMap", "conds", "content condMap")}
            diff = [k for k in b if a.get(k) != b[k] and k not in skip]
            checks[f"{label}: matches the recorded battle ({len(b) - len(diff)}/{len(b)} parts)"] = not diff
    return checks


async def online(port: int) -> dict:
    from progress_test import call, session
    checks = {}
    team = [1010, 1056, 1049]
    async with session(port) as ws:
        await ws.recv()
        await call(ws, 1, "load", cmd="user", world_id="world_live_asia")
        r = await call(ws, 2, "lobby", cmd="team_savedata_update", team_idx=1, character_id_list=team)
        checks["team update: reply lists the team"] = [r["team"][f"slot{i}"] for i in (1, 2, 3)] == team
        e = await call(ws, 3, "simulation", cmd="enter_savedata_stage", res_id="growth_gold_1", drop_count=1,
                       savedata_team_idx=1, is_boss_mode=False)
        b = await call(ws, 4, "battle", cmd="battle_start")
        checks["battle_start: team from the account"] = members(b) == team
        checks["battle_start: ids resolve"] = not integrity(b)
        st = b["snapshot"]["cache"]["battle_stage_wt"]
        si = e["stage_info"]
        checks["enter: stage_info shows the same team as the battle"] = \
            [c["res_id"] for c in si["chars"]] == team and si["chars"] == st["chars"] \
            and si["enter_chars"] == st["chars"] and si["deck"] == st["all"] and si["player"] == st["player"] \
            and si["supporters"] == st["supporters"] and si["equipments"] == st["equipments"]
        await call(ws, 5, "stage", cmd="clear_stage", is_emergency_exit=True, is_accel_skip=False)
        back = [1050, 1039, 1009]
        await call(ws, 6, "lobby", cmd="team_savedata_update", team_idx=1, character_id_list=back)
        await call(ws, 7, "simulation", cmd="enter_savedata_stage", res_id="growth_gold_1", drop_count=1,
                   savedata_team_idx=1, is_boss_mode=False)
        b = await call(ws, 8, "battle", cmd="battle_start")
        checks["battle_start: changed back"] = members(b) == back and not integrity(b)
        await call(ws, 9, "stage", cmd="clear_stage", is_emergency_exit=True, is_accel_skip=False)
    async with session(port) as ws:
        await ws.recv()
        u = await call(ws, 1, "load", cmd="user", world_id="world_live_asia")
        t = u["savedata_teams"]["1"]
        checks["login: saved team listed"] = [t[f"slot{i}"] for i in (1, 2, 3)] == back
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
