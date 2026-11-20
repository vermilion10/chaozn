"""
Checks Chaos runs.

Offline (always):
  - replaying the recorded run through the run's HP tracker gives the recorded HP at every battle,
    rest (306 -> 333, 61 -> 127) and spot-tied reply
  - a rest shows old_hp + value = hp; a reply recorded in another run doesn't change HP or max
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


OLD_RUN = "20261118-132558-asia"   # a run with a healing rest and a mental break
NEW_RUN = "20261119-200826-asia"   # a run with equipment picks, training and equipment turned into credits


def recorded_run(capture=OLD_RUN):
    """(key, params, reply) of a capture's first recorded Chaos run, in order (first enter to clear_stage)."""
    import json
    from replay_server import CAPTURES, command_key
    path = CAPTURES / capture / "traffic.jsonl"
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
    from replay_server import STAGE_CONTEXT
    checks, run, state = {}, ChaosRun(), {}
    steps = recorded_run()
    wrong, wrong_crd = [], []
    for key, params, reply in steps:
        want = hp_of(key, reply)
        mine = copy.deepcopy(reply)
        run.apply(key, params, mine, state, same_run=key in STAGE_CONTEXT)
        # replies not tied to a map spot may come from another recorded run: they show the run's HP
        # but don't move it (a recorded change there, e.g. 30 -> 52 after the boss, lands at the next
        # spot-tied reply instead)
        rc = ChaosRun._credit_slots(reply)
        if rc and key in STAGE_CONTEXT:   # other replies show the run credits but may be borrowed
            if ChaosRun._credit_slots(mine)[0]["ingame_currency"] != rc[0]["ingame_currency"]:
                wrong_crd.append((key, ChaosRun._credit_slots(mine)[0]["ingame_currency"], rc[0]["ingame_currency"]))
        if want is not None and (key in STAGE_CONTEXT or key == "safety_spot/select") and hp_of(key, mine) != want:
            wrong.append((key, hp_of(key, mine), want))
    checks[f"recorded run: HP matches at every step ({len(steps)} replies)"] = not wrong
    checks["recorded run: credits match at every spot-tied step"] = not wrong_crd
    if wrong_crd:
        print("  credit differences:", wrong_crd[:5])
    rests = [(hp_of(k, r)) for k, p, r in steps if k == "safety_spot/select" and p.get("ability_id") == "safety_ability_rest"]
    checks[f"recorded run: rests heal as recorded {rests}"] = not wrong and rests == [333, 127]
    # a rest the recording didn't have: from 61 of 333, +66, and the next battle starts there
    state = {"chaos_hp": 61, "chaos_max": 333}
    rest = next(copy.deepcopy(r) for k, p, r in steps if k == "safety_spot/select")
    run.apply("safety_spot/select", {"ability_id": "safety_ability_rest"}, rest, state)
    battle = copy.deepcopy(next(r for k, p, r in steps if k == "battle/battle_start"))
    run.apply("battle/battle_start", {}, battle, state)
    checks["extra rest: 61 -> 127, next battle starts at 127"] = state["chaos_hp"] == 127 and         hp_of("battle/battle_start", battle) == 127 and         battle["snapshot"]["cache"]["battle_stage_wt"]["player"]["status"]["info"]["S_CURRENT_HP"] == 127
    act = next(x for x in rest["actions"] if "hp" in x)
    checks["extra rest: the rest action shows 61 + 66 = 127 of 333"] = \
        (act["old_hp"], act["value"], act["hp"], act["max_hp"]) == (61, 66, 127, 333)
    # a reward reply recorded in another run (another team, max 222) must not change this run's HP or max
    other = {"player": {"status": {"info": {"S_CURRENT_HP": 169, "S_HP": 222}}}}
    state = {"chaos_hp": 306, "chaos_max": 333, "chaos_rec": 306}
    run.apply("spot_reward/select", {}, other, state, same_run=False)
    checks["a reply from another run keeps HP 306 of 333"] = (state["chaos_hp"], state["chaos_max"]) == (306, 333) \
        and other["player"]["status"]["info"] == {"S_CURRENT_HP": 306, "S_HP": 333}
    # battle 7 was recorded during a mental break (max 222): a run at 235 enters at 222 of 222
    b7 = next(copy.deepcopy(r) for k, p, r in steps if k == "battle/battle_start"
              and r["snapshot"]["cache"]["battle_stage_wt"]["player"]["status"]["info"]["S_HP"] == 222)
    before = next(copy.deepcopy(r) for k, p, r in steps if k == "battle/reward_complete"
                  and ChaosRun._player_info(r).get("S_HP") == 222)
    state = {"chaos_hp": 235, "chaos_max": 333, "chaos_base": 333}
    run.apply("battle/reward_complete", {}, before, state)   # the map already shows the break
    run.apply("battle/battle_start", {}, b7, state)
    i = b7["snapshot"]["cache"]["battle_stage_wt"]["player"]["status"]["info"]
    checks["mental break: 235 enters a 222-max battle at 222 of 222"] = \
        (state["chaos_hp"], i["S_CURRENT_HP"], i["S_HP"]) == (222, 222, 222)
    # equipment turned into credits (not recorded): credits + the reward's discard_currency
    state = {"chaos_hp": 96, "chaos_max": 333}
    got = next(copy.deepcopy(r) for k, p, r in steps if k == "spot_reward/get"
               and any("discard_currency" in x for x in r["reward_info"]["info"]))
    gain = next(x["discard_currency"] for x in got["reward_info"]["info"] if "discard_currency" in x)
    idx = next(x["index"] for x in got["reward_info"]["info"] if "discard_currency" in x)
    run.apply("spot_reward/get", {}, got, state)
    run.apply("nonbattle/skip", {}, {"res": "ok", "ingame_currency": 209}, state)
    disc = {"res": "ok"}
    run.apply("spot_reward/discard", {"index": idx}, disc, state, same_run=False)
    checks[f"discard: equipment becomes {gain} credits (209 -> {209 + gain})"] = \
        disc.get("ingame_currency") == 209 + gain and state["chaos_credits"] == 209 + gain
    # an encounter option whose reply is borrowed: its credits and HP come from get_options
    opts = {"result": {"options": [
        {"id": "x_s3", "succ_rewards": [[{"res_id": "get_crd_100", "type": "CREDIT_VALUE", "value": 100}]]},
        {"id": "x_s1", "succ_rewards": [[{"res_id": "dw_hp_10", "type": "HP_PCT", "value": -10}]]}], "ingame_currency": 84}}
    state = {"chaos_hp": 290, "chaos_max": 333, "chaos_credits": 84}
    run.apply("encounter/get_options", {}, opts, state)
    sel = {"res": "ok", "result": {"ingame_currency": 401}}
    run.apply("encounter/select_option", {"info": {"select_id": "x_s3"}}, sel, state, exact=False, same_run=False)
    pay = {"res": "ok", "result": {"ingame_currency": 401}}
    run.apply("encounter/play_reward", {}, pay, state, exact=False, same_run=False)
    checks["borrowed credit option: 84 + 100 = 184, paid after play_reward"] =         sel["result"]["ingame_currency"] == 84 == pay["result"]["ingame_currency"] and state["chaos_credits"] == 184
    run.apply("encounter/select_option", {"info": {"select_id": "x_s1"}}, {"res": "ok"}, state, exact=False, same_run=False)
    checks["borrowed HP option: 290 - 10% of max 333 = 257"] = state["chaos_hp"] == 257
    if wrong:
        print("  first differences:", wrong[:5])
    checks.update(equipment_run())
    return checks


def equipment_run() -> dict:
    """The run with equipment: replayed as recorded, then with picks answered by other picks' replies."""
    import copy
    from chaos import ChaosRun
    from replay_server import STAGE_CONTEXT
    checks, run, state = {}, ChaosRun(), {}
    steps = recorded_run(NEW_RUN)
    wrong = []
    for n, (key, params, reply) in enumerate(steps):
        mine = copy.deepcopy(reply)
        run.apply(key, params, mine, state, same_run=key in STAGE_CONTEXT)
        rc, mc = ChaosRun._credit_slots(reply), ChaosRun._credit_slots(mine)
        if rc and rc[0]["ingame_currency"] != mc[0]["ingame_currency"]:
            wrong.append((n, key, mc[0]["ingame_currency"], rc[0]["ingame_currency"]))
        if isinstance(reply.get("equipments"), list) and mine["equipments"] != reply["equipments"]:
            wrong.append((n, key, "equipments"))
        if isinstance(reply.get("cards"), list) and mine["cards"] != reply["cards"]:
            wrong.append((n, key, "cards"))
        info = ChaosRun._player_info(reply)
        if key == "battle/battle_start":
            info = reply["snapshot"]["cache"]["battle_stage_wt"]["player"]["status"]["info"]
        if info.get("S_HP") and (info["S_HP"], info.get("S_CURRENT_HP")) != (state.get("chaos_max"), state.get("chaos_hp")):
            wrong.append((n, key, "hp", (state.get("chaos_hp"), state.get("chaos_max")), (info.get("S_CURRENT_HP"), info["S_HP"])))
    checks[f"equipment run: credits, equipment, deck, HP and max HP match at every step ({len(steps)} replies)"] = not wrong
    if wrong:
        print("  equipment run differences:", wrong[:5])
    idx = lambda k, f=lambda p: True: next(i for i, (kk, p, r) in enumerate(steps) if kk == k and f(p))
    # the final reward's equipment turned into 60 credits, answered with a reply recorded for another reward
    d = idx("spot_reward/discard")
    state = {}
    for key, params, reply in steps[:d]:
        run.apply(key, params, copy.deepcopy(reply), state, same_run=key in STAGE_CONTEXT)
    before = state["chaos_credits"]
    other = copy.deepcopy(steps[d][2])
    other.update(index=0, reward={"index": 0, "completed": "discard", "reward": []}, ingame_currency=1)
    run.apply("spot_reward/discard", steps[d][1], other, state, exact=False, same_run=False)
    want = copy.deepcopy(steps[d][2]["reward"])
    checks[f"discard: reply marks reward {steps[d][1]['index']} done, {before} + 60 = {before + 60}"] =         other["index"] == steps[d][1]["index"] and other["reward"] == want and other["ingame_currency"] == before + 60
    # an encounter equipment pick answered with a card pick's reply: the armor goes to Tressa (3)
    e = idx("nonbattle/select", lambda p: p.get("slot_id") == 3 and p["select_resids"] == ["eq_pub_015"])
    state = {}
    for key, params, reply in steps[:e]:
        run.apply(key, params, copy.deepcopy(reply), state, same_run=key in STAGE_CONTEXT)
    card = copy.deepcopy(next(r for k, p, r in steps if k == "nonbattle/select" and p.get("select_ids") and "slot_id" not in p))
    run.apply("nonbattle/select", steps[e][1], card, state, exact=False, same_run=False)
    got = [(x["char_id"], x["res_id"], x["slot_type"]) for a in card["actions"] if a.get("type") == "EQUIPMENT_GET"
           for x in a["result_equipments"]]
    checks["encounter pick from a card reply: armor eq_pub_015 goes to combatant 3, slot 2"] =         got == [(3, "eq_pub_015", 2)] and (3, "eq_pub_015", 2) in [(x["char_id"], x["res_id"], x["slot_type"]) for x in card["equipments"]]
    # the same pick answered with another equipment pick (a sword for combatant 1)
    sword = copy.deepcopy(next(r for k, p, r in steps if k == "nonbattle/select" and p.get("select_resids") == ["eq_pub_001"]))
    state2 = copy.deepcopy(state)
    run.apply("nonbattle/select", steps[e][1], sword, state2, exact=False, same_run=False)
    got = [(x["char_id"], x["res_id"], x["slot_type"]) for a in sword["actions"] if a.get("type") == "EQUIPMENT_GET"
           for x in a["result_equipments"]]
    want = sorted((x["char_id"], x["res_id"], x["slot_type"]) for x in steps[e][2]["equipments"])
    checks["encounter pick from another pick's reply: armor to combatant 3, run equipment as recorded"] =         set(got) == {(3, "eq_pub_015", 2)} and sorted((x["char_id"], x["res_id"], x["slot_type"]) for x in sword["equipments"]) == want
    # a battle reward's equipment for Tressa (3), answered with the pick recorded for Magna (2)
    g = idx("spot_reward/select")
    state = {}
    for key, params, reply in steps[:g]:
        run.apply(key, params, copy.deepcopy(reply), state, same_run=key in STAGE_CONTEXT)
    rep = copy.deepcopy(steps[g][2])
    run.apply("spot_reward/select", dict(steps[g][1], char_index=3), rep, state, exact=False, same_run=False)
    eq = rep["reward"]["equipment"]
    checks[f"reward pick for combatant 3 from combatant 2's reply: {eq['res_id']} on 3"] =         eq["char_id"] == 3 and any(x["char_id"] == 3 and x["res_id"] == eq["res_id"] for x in rep["equipments"])
    # the entrance ring given to Magna (2), answered with the reply recorded for Owen (1); later map
    # replies borrowed from that run must not offer it again or take it off Magna
    f = idx("stage/get_nonebattle_effects")
    pick = idx("nonbattle/select", lambda p: p.get("slot_id") is not None)
    state = {}
    for n, (key, params, reply) in enumerate(steps[:pick + 1]):
        p2 = dict(params, slot_id=2) if n == pick else params
        run.apply(key, p2, copy.deepcopy(reply), state, exact=n != pick, same_run=key in STAGE_CONTEXT)
    again = copy.deepcopy(steps[f][2])
    run.apply("stage/get_nonebattle_effects", {}, again, state, exact=False, same_run=False)
    owen = copy.deepcopy(steps[pick][2])
    run.apply("nonbattle/select", steps[pick][1], owen, state)   # recorded exactly, in another run
    who = sorted((x["char_id"], x["res_id"]) for x in owen["equipments"])
    checks[f"made choices aren't offered again; an exact reply keeps the run's equipment {who}"] =         steps[f][2]["actions"] and again["actions"] == [] and (2, "eq_pub_026") in who and (1, "eq_pub_026") in who
    # a card copy of Owen's card (id 101, c_1050_uni1) answered with the copy recorded for Tressa's card
    c = idx("nonbattle/select", lambda p: p.get("select_ids") == [77])
    state = {}
    for key, params, reply in steps[:c]:
        run.apply(key, params, copy.deepcopy(reply), state, same_run=key in STAGE_CONTEXT)
    rep = copy.deepcopy(steps[c][2])
    run.apply("nonbattle/select", {"select_ids": [101]}, rep, state, exact=False, same_run=False)
    got = {(x["res_id"], x["char_id"]) for a in rep["actions"] if a.get("type") == "CARD_COPY" for x in a["result_cards"]}
    checks["card copy from another copy's reply copies the picked card (c_1050_uni1 of combatant 1)"] =         got == {("c_1050_uni1", 1)}
    # quick battles: the boss starts at 1 HP, later enemies at 1% stats, the team's HP is kept
    boss = copy.deepcopy([r for k, p, r in steps if k == "battle/battle_start"][-1])
    cache = boss["snapshot"]["cache"]
    hp, was = cache["battle_init_wt"]["init_curhp"], [m["status"]["info"]["S_CURRENT_HP"] for m in cache["battle_wt"]["monsters"]]
    ChaosRun.quick_battle(boss)
    checks[f"quick battle: enemies {was} -> 1 HP, later enemies 1% stats, team HP {hp} kept"] =         all(m["status"]["info"]["S_CURRENT_HP"] == m["status"]["info"]["S_HP"] == 1 for m in cache["battle_wt"]["monsters"])         and cache["battle_init_wt"]["monster_stat_pct"] == 1 and cache["battle_init_wt"]["init_curhp"] == hp         and all(v == [1, 1] for b in cache["battle_wt"]["action_blocks"] for x in b.get("actions") or []
                for v in (x.get("monsters_hp") or {}).values())
    # an option raised the run's max HP to 483; a later battle recorded at 420 (no change there) keeps it
    end = copy.deepcopy(next(r for k, p, r in steps if k == "battle/battle_end"))
    rec = end["battle_info"]["char"]["status"]["info"]["S_HP"]
    state = {"chaos_hp": 400, "chaos_max": 483, "chaos_rec_max": rec, "chaos_base": 400}
    run.apply("battle/battle_end", {}, end, state)
    checks[f"max HP 483 from an option stays after a battle recorded at {rec}"] = state["chaos_max"] == 483
    checks.update(encounter_engine(steps))
    return checks


def encounter_engine(steps) -> dict:
    """An option the recording didn't choose, answered with the replies of the one it did."""
    import copy
    from chaos import ChaosRun
    from replay_server import STAGE_CONTEXT
    checks, run = {}, ChaosRun()
    if not run.enc.scripts:
        return {"encounter scripts extracted to data/enact": False}
    g = next(i for i, (k, p, r) in enumerate(steps) if k == "encounter/get_options"
             and any(o["id"] == "uk_300_s02_07_s1" for o in r["result"].get("options") or []))
    state = {}
    for key, params, reply in steps[:g + 1]:
        run.apply(key, params, copy.deepcopy(reply), state, same_run=key in STAGE_CONTEXT)
    before = state["chaos_credits"]
    rec = {k: copy.deepcopy(r) for k, p, r in steps[g + 1:g + 12] if k.startswith("encounter/")}
    sel = copy.deepcopy(rec["encounter/select_option"])
    run.apply("encounter/select_option", {"info": {"select_id": "uk_300_s02_07_s1"}}, sel, state, exact=False, same_run=False)
    info = sel["result"]["info"]
    first = [a["type"] for a in info["actions"]]
    flow = []
    for key in ("encounter/play_reward", "encounter/continue", "encounter/play_reward", "encounter/continue",
                "encounter/continue", "encounter/select_end"):
        r = copy.deepcopy(rec.get(key) or {"res": "ok", "result": {}})
        run.apply(key, {}, r, state, exact=False, same_run=True)
        flow.append((key.split("/")[1], r["result"].get("step"), [a["type"] for a in r["result"].get("actions") or []],
                     [a["type"] for a in r["result"].get("info", {}).get("actions") or []][-1:]))
    checks[f"other option: script of s1 ({len(first)} steps, ends at reward), credits {before} - 40"] =         info["option_eff_id"] == "uk_300_s02_07_s1_o" and first[-1] == "reward" and state["chaos_credits"] == before - 40
    checks["other option: -40 credits, then an Epiphany pick, then the encounter ends"] =         flow[0][2] == ["INGAME_CURRENCY"] and flow[1][1] == 2 and flow[1][3] == ["reward"]         and flow[2][2] == ["COMBATANT_SPARK_SELECT"] and flow[-2][1] == 3 and flow[-1][1] == 5
    if not all(checks.values()):
        print("  flow:", flow)
    pick = {"res": "ok", "actions": [{"id": 1, "type": "EQUIPMENT_GET", "done": True}]}   # another pick's reply
    run.apply("nonbattle/select", {"slot_id": 3}, pick, state, exact=False, same_run=False)
    got = [(c["char_id"], c["res_id"][:7]) for a in pick["actions"] for c in a.get("result_cards") or []]
    checks[f"Epiphany: the combatants are offered ({len(state.get('chaos_chars') or [])}), Tressa (3) gets a card {got}"] =         len(state.get("chaos_chars") or []) == 3 and got == [(3, "c_1009_")]         and pick["actions"][0]["type"] == "COMBATANT_SPARK"
    # the same choice recorded in another run (its reply names this option) but not in the followed run
    state = {}
    for key, params, reply in steps[:g + 1]:
        run.apply(key, params, copy.deepcopy(reply), state, same_run=key in STAGE_CONTEXT)
    before = state["chaos_credits"]
    other = copy.deepcopy(rec["encounter/select_option"])
    other["result"]["info"]["option_eff_id"] = "uk_300_s02_07_s1_o"
    state["from_run"] = False
    run.apply("encounter/select_option", {"info": {"select_id": "uk_300_s02_07_s1"}}, other, state, same_run=False)
    pay = copy.deepcopy(rec["encounter/play_reward"])
    run.apply("encounter/play_reward", {}, pay, state, same_run=True)
    checks[f"choice recorded only in another run: still -40 ({before} -> {state['chaos_credits']})"] =         state["chaos_credits"] == before - 40 and [a["type"] for a in pay["result"]["actions"]] == ["INGAME_CURRENCY"]
    # Latent Epiphany: Magna's card offered, candidate 2 picked; the reply recorded for Tressa's card
    r = next(i for i, (k, p, x) in enumerate(steps) if k == "spot_reward/resolve_sparks"
             and any(a.get("card_id") == 100 for a in x.get("actions") or []))
    state = {}
    for key, params, reply in steps[:r + 1]:
        run.apply(key, params, copy.deepcopy(reply), state, same_run=key in STAGE_CONTEXT)
    tressa = copy.deepcopy(next(x for k, p, x in steps if k == "nonbattle/select" and p.get("select_ids") == [2]))
    run.apply("nonbattle/select", {"select_ids": [2]}, tressa, state, exact=False, same_run=False)
    got = {(c["id"], c["res_id"], c["r_spark"]["res_id"]) for a in tressa["actions"] for c in a["result_cards"]}
    checks[f"Latent Epiphany: candidate 2 upgrades the offered card {got}"] = got == {(100, "c_1010_uni2", "rsp2_c_1010_uni2")}
    later = copy.deepcopy(next(x for k, p, x in steps[r + 2:] if k == "spot_reward/get"))
    run.apply("spot_reward/get", {}, later, state, same_run=True)
    kept = next((c.get("r_spark", {}).get("res_id") for c in later["cards"] if c["id"] == 100), None)
    checks[f"Latent Epiphany upgrade stays in the deck at the next reward ({kept}), with the run's equipment"] =         kept == "rsp2_c_1010_uni2" and later.get("equipments") == state.get("chaos_equipments")
    # an equipment option offers an item from its pool
    res = run.enc.roll_equipment("dbid_equ_pub_r_l")
    checks[f"equipment pool rolls a Rare/Legendary item ({res})"] =         run.enc.rarity.get(res) in ("RARITY_RARE", "RARITY_LEGEND")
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
        # spot 3 was only recorded in an older run with another team: the battle gets this run's team
        await call(ws, 9, "stage", cmd="enter_spot", info={"spot_id": 3})
        old = await call(ws, 10, "battle", cmd="battle_start")
        checks[f"older run's battle (spot 3) gets the run's team {run_team}"] = team(old) == run_team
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
