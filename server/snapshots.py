"""
Battle snapshots (battle/battle_start replies) for story and Simulation stages that were never captured.

A snapshot is the server's battle-engine state at turn 0. Only the first wave's monsters are in it:
the client spawns every later wave itself from battle_wt.battle_step_mode.battle_ids, using the
stage's monster level stats. So a snapshot for any stage can be made from a captured one:

  direct   A captured snapshot of the same mode opens with the target's first wave. It is reused
           with the target's level stats, wave list and stage info, and the monsters' stats
           recomputed for the new level.
  opening  Otherwise the newest captured snapshot of the same mode is used as an opening wave:
           its monsters are left at 1 HP and the target's waves follow it. The client's engine
           spawns the target's real waves once the opening wave is beaten.

Monster stats (matches every captured story and Simulation monster exactly):
  ATK, DEF, damage reduction = mon_stat row of the stage's tier_monster_stat
  HP = round(mon_stat HP x hp_revise(ps) / hp_revise(default_powerstep) x ps_offset
             x (hp_pct_min + hp_pct_max) / 2 / 100)
where ps is the stage's powerstep id for that wave, hp_revise comes from powerstep_define, and
ps_offset is the battle slot's offset. (Chaos rolls hp_pct within min..max instead.)
"""

import copy
import json
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "db"
CAPTURES = ROOT / "captures"

# "weak": the opening wave has 1 HP per monster (default). "dead": it starts already defeated.
OPENING_MODE = os.environ.get("CZN_OPENING", "weak")


def _rows(pattern: str) -> list:
    out = []
    for f in sorted(DB.glob(pattern)):
        data = json.loads(f.read_text(encoding="utf-8"))
        out.extend(data if isinstance(data, list) else data.values())
    return out


def _list(value: str) -> list:
    return [x for x in str(value).strip("[]").split(",") if x and x != "none"]


class SnapshotBuilder:
    def __init__(self):
        self.story_sim = {r["id"]: r for r in _rows("story_map_simulation@story_map_simulation.json")}
        self.simulation = {r["id"]: r for r in _rows("simulation_content_define@simulation_content_list.json")}
        self.stage = {r["id"]: r for r in _rows("wave_mode_stage_component@wave_mode_stage_component.json")}
        self.tier = {r["id"]: r for r in _rows("tier_monster_stat@tier_monster_stat.json")}
        self.mon_stat = {r["id"]: r for r in _rows("mon_stat@mon_stat.json")}
        self.hp_revise = {int(r["id"]): float(r["hp_revise"]) for r in _rows("powerstep_define@powerstep_define.json")}
        self.monster = {}
        for r in _rows("monster*@monster.json"):
            if isinstance(r, dict) and "stat_max_hp_pct_min" in r:
                self.monster.setdefault(r["id"], r)
        self.captured = self._scan()

    # ---- captured snapshots ------------------------------------------------------------------
    @staticmethod
    def _scan() -> list:
        """Every captured battle_start reply of a story or Simulation stage, oldest first."""
        out = []
        for f in sorted(CAPTURES.glob("*/traffic.jsonl")):
            pending, mode = {}, None
            for line in f.open(encoding="utf-8"):
                e = json.loads(line)
                if e.get("kind") != "ws":
                    continue
                body = e.get("body")
                if e["dir"] == "c2s" and isinstance(body, list):
                    for m in body:
                        p = m.get("params") or {}
                        pending[m.get("qid")] = p.get("cmd")
                        if p.get("cmd") == "enter_story_simulation_stage":
                            mode = "story"
                        elif p.get("cmd") == "enter_savedata_stage":
                            mode = "sim"
                        elif p.get("cmd") == "enter_embody_chaos_stage":
                            mode = "chaos"
                elif e["dir"] == "s2c":
                    for r in body if isinstance(body, list) else [body]:
                        if isinstance(r, dict) and pending.get(r.get("qid")) == "battle_start" \
                                and mode in ("story", "sim") and "snapshot" in r:
                            wt = r["snapshot"]["cache"]["battle_wt"]
                            out.append({"mode": mode, "wave1": wt["battle_step_mode"]["battle_ids"][0],
                                        "monsters": len(wt["monsters"]), "file": f.parent.name, "reply": r})
        return out

    # ---- stage description -------------------------------------------------------------------
    def describe(self, mode: str, ref: str):
        """Waves, powersteps and level tier of a story simulation id or Simulation stage id."""
        if mode == "story":
            row = self.story_sim.get(ref)
        elif mode == "sim":
            row = self.simulation.get(ref)
        else:
            return None
        if not row:
            return None
        stage = self.stage.get(row.get("stage_1_multiple_link"))
        tier = self.tier.get(row.get("link_tier_monster_stat_id"))
        if not stage or not tier:
            return None
        waves = _list(stage["link_battle_id"])
        if mode == "sim":   # Simulation stages carry their own powerstep
            pss = [int(row["link_powerstep_define_id"])] * len(waves)
        else:
            pss = [int(x) for x in _list(stage["link_powerstep_define_id"])]
        stat = self.mon_stat[tier["stage_enter_link_mon_stat_id"]]
        return {
            "mode": mode, "ref": ref, "stage_id": int(stage["id"]), "waves": waves, "pss": pss,
            "tier_id": int(tier["id"]), "level": int(tier["monster_level"]),
            "stat_id": tier["stage_enter_link_mon_stat_id"],
            "stat": {"S_HP": int(stat["stat_hp"]), "S_ATK": int(stat["stat_atk"]), "S_DEF": int(stat["stat_def"]),
                     "S_DMG_DECREASE_RATE": float(stat["dmg_decrease_rate"])},
            "bg": stage.get("link_battle_bg_id", ""),
        }

    def monster_hp(self, res_id: str, stat: dict, ps: int, ps_offset: float):
        mon = self.monster.get(res_id)
        if not mon:
            return None
        pct = (int(mon["stat_max_hp_pct_min"]) + int(mon["stat_max_hp_pct_max"])) / 2 / 100
        base = self.hp_revise.get(int(mon["default_powerstep"]))
        if not base or ps not in self.hp_revise:
            return None
        return round(stat["S_HP"] * self.hp_revise[ps] / base * ps_offset * pct)

    # ---- building ----------------------------------------------------------------------------
    def build(self, mode: str, ref: str, story_node: str = None):
        """(snapshot reply, how) for the stage, or (None, reason)."""
        target = self.describe(mode, ref)
        if not target:
            return None, "stage not in tables"
        same_mode = [c for c in self.captured if c["mode"] == mode]
        if not same_mode:
            return None, "no captured snapshot of this mode"
        direct = [c for c in same_mode if c["wave1"] == target["waves"][0]]
        if direct:
            donor, how = direct[-1], "direct"
        else:
            newest = same_mode[-1]["file"]   # current team; fewest monsters = shortest opening wave
            donor = min((c for c in same_mode if c["file"] == newest), key=lambda c: c["monsters"])
            how = "opening"
        reply = copy.deepcopy(donor["reply"])
        cache = reply["snapshot"]["cache"]
        init, st, wt = cache["battle_init_wt"], cache["battle_stage_wt"], cache["battle_wt"]
        step = wt["battle_step_mode"]

        stat_block = {"info": dict(target["stat"]), "stress_get_pct": init["monsterStat"].get("stress_get_pct", 0)}
        if how == "direct":
            step["battle_ids"], step["pss"] = list(target["waves"]), list(target["pss"])
            init["monster_lv"] = target["level"]
            init["monsterStat"] = copy.deepcopy(stat_block)
            for m in wt["monsters"]:
                m["ps"] = target["pss"][0]
                self._restat(m, target["stat"], self.monster_hp(m["res_id"], target["stat"], m["ps"], m["ps_offset"]))
            for slot in wt.get("monster_res_ids", []):
                slot["ps"] = target["pss"][0]
        else:
            # the opening wave keeps its own stats; the target's waves follow it
            step["battle_ids"] = [step["battle_ids"][0]] + target["waves"]
            step["pss"] = [step["pss"][0]] + target["pss"]
            for m in wt["monsters"]:
                info = m["status"]["info"]
                if OPENING_MODE == "dead":
                    info["S_CURRENT_HP"] = 0
                    m["state"] = "death"
                else:
                    info["S_HP"] = info["S_HP_REGIST"] = info["S_CURRENT_HP"] = 1
        step["cur"] = 0
        st["monsterStat"] = copy.deepcopy(stat_block)
        st["tier_monster_stat_id"] = target["tier_id"]
        sms = st.get("step_mode_stage") or {}
        sms.update(res_id=target["stage_id"], stage_count=len(step["battle_ids"]))
        if target["bg"].startswith("g_"):   # Simulation stages name no background ("content_growth")
            sms.update(battle_bg_id=target["bg"], first_battle_bg="b_" + target["bg"][2:])
            st["playing_battle_bg"] = sms["first_battle_bg"]
        st["step_mode_stage"] = sms
        if mode == "story":
            st["story_simulation_info"] = {"story_map_node_id": story_node, "story_map_simulation_id": ref}
        now = int(time.time())
        for k in ("enter_time", "stage_enter_time", "first_enter_time"):
            if k in init:
                init[k] = now
        reply["snapshot"]["seeds"]["3"] = now * 1000
        return reply, f"{how} (donor {donor['file']} {donor['wave1']})"

    @staticmethod
    def _restat(monster: dict, stat: dict, hp):
        info = monster["status"]["info"]
        info.update(S_ATK=stat["S_ATK"], S_DEF=stat["S_DEF"], S_DMG_DECREASE_RATE=stat["S_DMG_DECREASE_RATE"])
        if hp:
            info["S_HP"] = info["S_HP_REGIST"] = info["S_CURRENT_HP"] = hp


# ---- player side: combatant levels ------------------------------------------------------------
def _prune_logs(node, dead_res: set):
    """Drop battle log entries (battle_logs, action_battle_log subs) whose params name a removed effect."""
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(v, list) and k in ("battle_logs", "sub", "logs"):
                node[k] = [x for x in v if not (isinstance(x, dict) and set(map(str, x.get("params") or [])) & dead_res)]
            _prune_logs(node[k], dead_res)
    elif isinstance(node, list):
        for x in node:
            _prune_logs(x, dead_res)


def _number(value):
    """Whole numbers as int, like the server writes them (53, not 53.0); the client rejects 53.0."""
    if isinstance(value, float) and abs(value - round(value)) < 1e-9:
        return int(round(value))
    return value


class PlayerStats:
    """
    Base stats of a combatant = char_combatant s_atk/s_def/s_hp + combatant_level increments for
    levels 2..L + combatant_ascend increments for ascends 1..A (exact for every captured character).
    """

    def __init__(self):
        self.combatant = {r["id"]: r for r in _rows("char_base@char_combatant.json")}
        self.level = {(r["group"], int(r["level"])): r for r in _rows("char_base@combatant_level.json")}
        self.ascend = {(r["group"], int(r["ascend"])): r for r in _rows("char_base@combatant_ascend.json")}

    def base(self, res_id, level: int, ascend: int):
        c = self.combatant.get(str(res_id))
        if not c:
            return None
        out = {"S_ATK": int(c["s_atk"]), "S_DEF": int(c["s_def"]), "S_HP": int(c["s_hp"])}
        steps = [self.level.get((c["link_combatant_level_group"], n)) for n in range(2, level + 1)] + \
                [self.ascend.get((c["link_combatant_ascend_group"], n)) for n in range(1, ascend + 1)]
        for row in steps:
            for i in (1, 2, 3):
                if row and row.get(f"stat{i}_link_stat_list_id") in out:
                    out[row[f"stat{i}_link_stat_list_id"]] += int(row[f"stat{i}_value"])
        return out

    def apply(self, reply: dict, levels: dict) -> list:
        """
        Set each team member's level and base stats in a battle_start snapshot.
        levels: {res_id: (level, ascend)}. The team aggregate (player HP = sum of the members' HP,
        ATK/DEF = their average) is moved by the same differences, in every copy the snapshot holds:
        the player, battle_wt.char and each equipment/relic's changed_player_info_without_nonbattle.
        Returns the changed res_ids.
        """
        cache = reply.get("snapshot", {}).get("cache", {})
        st, wt, init = cache.get("battle_stage_wt", {}), cache.get("battle_wt", {}), cache.get("battle_init_wt", {})
        members = [c for c in st.get("chars") or [] if isinstance(c, dict)]
        if not members:
            return []
        live = {c.get("id"): c for c in wt.get("chars") or [] if isinstance(c, dict)}
        total = {"S_ATK": 0, "S_DEF": 0, "S_HP": 0}
        changed = []
        for ch in members:
            want = levels.get(ch.get("res_id"))
            if not want or (ch.get("level"), ch.get("ascend", 0)) == want:
                continue
            new = self.base(ch["res_id"], *want)
            info = ch["status"]["info"]
            if not new or "BASE_S_ATK" not in info:
                continue
            delta = {k: new[k] - info[f"BASE_{k}"] for k in new}
            for target in (info, (live.get(ch["id"]) or {}).get("status", {}).get("info")):
                if not target:
                    continue
                for k, d in delta.items():
                    target[f"BASE_{k}"] = target.get(f"BASE_{k}", 0) + d
                    target[k] = target.get(k, 0) + d
                if "S_DEF_SHIELD" in target:
                    target["S_DEF_SHIELD"] += delta["S_DEF"]
            ch["level"], ch["ascend"] = want
            for k in total:
                total[k] += delta[k]
            changed.append(ch["res_id"])
        if not changed:
            return []
        n = len(members)
        aggregates = [st.get("player"), wt.get("char")]
        aggregates += [e.get("changed_player_info_without_nonbattle") for e in st.get("equipments") or [] if isinstance(e, dict)]
        aggregates += [e.get("changed_player_info_without_nonbattle") for e in (wt.get("relicMap") or {}).values() if isinstance(e, dict)]
        for agg in aggregates:
            info = ((agg or {}).get("status") or {}).get("info")
            if not info:
                continue
            for k in ("S_HP", "S_HP_INIT", "S_CURRENT_HP", "S_HP_REGIST"):
                if k in info:
                    info[k] += total["S_HP"]
            for k, src in (("S_ATK", "S_ATK"), ("S_DEF", "S_DEF"), ("S_DEF_SHIELD", "S_DEF")):
                if k in info:
                    info[k] = _number(info[k] + total[src] / n)
        for k in ("max_hp_init", "init_curhp"):
            if k in init:
                init[k] += total["S_HP"]
        return changed


# ---- player side: supporters --------------------------------------------------------------------
class SupporterSwap:
    """
    Puts the account's supporter on a team member in a battle_start snapshot.

    A supporter brings into the battle state:
      - its stats on the combatant: S_PARTNER_BASE_ATK/DEF/HP = char_partner default_*_add plus
        partner_level increments; the supporter entries (stage supporters, init sups) carry them as
        S_*_INC_ADD_OUT
      - its skill card p_<id> (card(partner) cost and effects, skill_eff eff_value per effect), also
        listed in ep_skill_deck and in the battle-start deck-setting action
      - its tactic passive, only when the combatant's class matches the supporter's
        passive_condition_link_base_class_define_id: a stat passive (nb_eff, e.g. EFF_STAT_UP_PARTNER
        atk_inc_rate_8 -> S_ATK_INC_RATE_IN 8, ATK + round((base + supporter ATK) x 8%)) and status
        effects (cs, c1 / c2, some with trigger conditions)
    The old supporter's card, passives and status effects (with their skills, stacks, conditions,
    the effects they set up and their log entries) are removed; the new card reuses the old card's
    id. Status effects are copied, with fresh ids, from the newest recorded battle that has them
    (team.copy_effects); one never recorded is not built (logged). A member recorded without a
    supporter gets one (unit id = team size + slot, a new partner card), and a member whose account
    has none loses the recorded one.
    """

    def __init__(self, donors=None):
        """donors: captured battle_start replies (oldest first) to copy supporter status effects from."""
        self.donors = list(donors or [])
        self.partner = {r["id"]: r for r in _rows("partner_base@char_partner.json")}
        self.partner_level = {(r["group"], int(r["level"])): r for r in _rows("partner_base@partner_level.json")}
        self.combatant = {r["id"]: r for r in _rows("char_base@char_combatant.json")}
        self.card = {r["id"]: r for r in _rows("card(partner)@card.json")}
        self.skill = {r["id"]: r for r in _rows("card(partner)@skill_eff.json")}
        self.passive = {}
        for r in _rows("partner_passive*@partner_passive.json"):
            self.passive.setdefault(r["group"], []).append(r)
        self.nb = {r["id"]: r for r in _rows("partner_passive*@nb_eff.json")}

    def out_stats(self, res_id, level: int) -> dict:
        p = self.partner[str(res_id)]
        out = {"S_ATK_INC_ADD_OUT": int(p["default_atk_add"]), "S_DEF_INC_ADD_OUT": int(p["default_def_add"]),
               "S_HP_INC_ADD_OUT": int(p["default_hp_add"])}
        for n in range(2, level + 1):
            row = self.partner_level.get((p["link_partner_level_group"], n))
            for i in (1, 2, 3):
                if row and row.get(f"stat{i}_link_stat_list_id") in out:
                    out[row[f"stat{i}_link_stat_list_id"]] += int(row[f"stat{i}_value"])
        return out

    def passives(self, sup_res_id, combatant_res_id, level: int) -> list:
        """The supporter's tactic passive rows that apply to this combatant (class match), at its level."""
        p, c = self.partner.get(str(sup_res_id)), self.combatant.get(str(combatant_res_id))
        if not p or not c or p.get("passive_condition_link_base_class_define_id") != c.get("link_base_class_define_id"):
            return []
        return [r for r in self.passive.get(p["link_partner_passive_group"], []) if int(r["level"]) == level]

    def apply(self, reply: dict, wanted: dict) -> list:
        """
        wanted: {combatant res_id: (supporter res_id, level, passive level) or None for no supporter};
        members not listed keep the recorded supporter. Returns notes on what was changed.
        """
        cache = reply.get("snapshot", {}).get("cache", {})
        st, wt, init = cache.get("battle_stage_wt", {}), cache.get("battle_wt", {}), cache.get("battle_init_wt", {})
        notes = []
        members = [c for c in st.get("chars") or [] if isinstance(c, dict)]
        for i, ch in enumerate(st.get("chars") or []):
            sups = st.get("supporters") or []
            old = sups[i] if i < len(sups) else None
            if not isinstance(ch, dict) or ch.get("res_id") not in wanted:
                continue
            want = wanted[ch["res_id"]]
            if want is None:   # the member has no supporter on the account
                if old:
                    notes += self.remove(reply, i)
                continue
            if str(want[0]) not in self.partner:
                continue
            if old and old["res_id"] == want[0]:
                if old.get("level") != want[1]:   # same supporter, another level: its stats only
                    notes.append(f"{ch['res_id']}: supporter {want[0]} level {old.get('level')} -> {want[1]}")
                    self._stats(st, wt, init, i, ch, old, want[0], want[1], {}, {}, len(members))
                continue
            if not old:
                old = self._blank(st, wt, init, i, ch, len(members))
                if not old:
                    notes.append(f"{ch['res_id']}: supporter {want[0]} not added (unit id in use)")
                    continue
            notes += self._swap(st, wt, init, i, ch, old, want, len(members))
        return notes

    @staticmethod
    def _blank(st, wt, init, i, ch, n):
        """
        An empty supporter for slot i (as recorded when a member has one): unit id n + slot, an entry
        in stage `supporters` and init `sups`, and a partner card (ep_skill) listed in `ep_skill_deck`,
        `deck_info.all` and the deck-setting action. _swap then makes it the wanted supporter.
        """
        unit = n + i + 1
        used = {int(k) for k in (wt.get("cardMap") or {})} | {int(k) for k in (wt.get("relicMap") or {})}
        used |= {c.get("id") for c in st.get("chars") or [] if isinstance(c, dict)}
        if unit in used:
            return None
        entry = {"id": unit, "res_id": 0, "status": {"info": {"S_ATK_INC_ADD_OUT": 0, "S_DEF_INC_ADD_OUT": 0,
                                                              "S_HP_INC_ADD_OUT": 0}},
                 "limit_break": 0, "level": 1, "ascend": 0, "card_animations": [], "potential_node_ids": [],
                 "spark_count": 0, "total_spark_count": 0, "enhanced": 0, "equipped_pieces": {}, "ego_stress": 0,
                 "skill_ev_add": {}, "potential_cs": {}}
        for holder, value in ((st, entry), (init, None)):
            key = "supporters" if holder is st else "sups"
            lst = holder.setdefault(key, [])
            while len(lst) < n:
                lst.append(None)
            lst[i] = value if value is not None else {"id": unit, "res_id": 0, "status": {"info": dict(entry["status"]["info"])},
                                                      "total_spark_count": 0}
        cards = wt.setdefault("cardMap", {})
        cid = max(list(used) + [wt.get("last_unit_id", 0), st.get("gen_id", 0)]) + 1
        ego = next((c.get("curEgo") for c in cards.values() if c.get("char_id") == ch["id"] and c.get("curEgo")), None)
        card = {"id": cid, "res_id": "", "char_id": unit, "skill_eff_ids": [], "cost": 0, "cost_result": 0,
                "caster_id": unit, "interruptOutline": False, "ep_skill": True, "place_before_using": 0, "card_place": 0,
                **({"curEgo": ego} if ego else {}), "by_turn_draw": True, "is_tuning_card": False,
                "is_efficiency_card": False, "available": False}
        cards[str(cid)] = card
        ep = {"isPartner": True, "char_id": unit, "char_res_id": 0, "card_res_id": "", "cost": 0, "card_id": cid,
              "origin_cost": 0}
        deck = wt.setdefault("ep_skill_deck", [])
        last_partner = max((j for j, e in enumerate(deck) if e.get("isPartner")), default=len(deck) - 1)
        deck.insert(last_partner + 1, ep)

        def add_to_all(info):
            lst = (info or {}).get("all")
            if isinstance(lst, list):
                partners = [j for j, x in enumerate(lst) if str((cards.get(str(x)) or {}).get("res_id", "")).startswith("p_")]
                lst.insert((max(partners) + 1) if partners else len(lst), cid)
        add_to_all(wt.get("deck_info"))
        for block in wt.get("action_blocks") or []:
            for a in block.get("actions", []):
                if isinstance(a.get("card_map"), dict) and a["card_map"]:
                    a["card_map"][str(cid)] = dict(card)
                    add_to_all(a.get("deck_info"))
        return entry

    def _swap(self, st, wt, init, i, ch, old, want, n) -> list:
        new_res, level = want[0], want[1]
        passive_level = want[2] if len(want) > 2 else 1
        unit, member = old["id"], ch["id"]
        notes = [f"{ch['res_id']}: supporter {old['res_id']} -> {new_res}"]

        # 1. remove the old supporter's passives and status effects
        removed_rate = self._drop_effects(st, wt, unit, old["res_id"])

        # 2. the new supporter's passives (c1 stat passives) and status effects (copied from a recording)
        added_rate = {}
        for row in self.passives(new_res, ch["res_id"], passive_level):
            for nb_id in _list(row.get("link_nb_eff_id", "[]")):
                nb = self.nb.get(nb_id)
                rate = self._rate_of(nb)
                if not nb or not rate:
                    notes.append(f"  passive {nb_id} not built")
                    continue
                added_rate.update(rate)
                st["gen_id"] = st.get("gen_id", 0) + 1
                st.setdefault("passives", {}).setdefault(nb["nb_eff"], []).append({
                    "type": 0, "linked_id": row["id"], "linked_type": "TACTIC_PASSIVE", "id": st["gen_id"],
                    "res_id": nb_id, "stack_cnt": 0, "stack_restriction_cnt": 0, "use_flag": False,
                    "linked_char_id": unit, "eff_value": int(float(nb.get("eff_value") or 1)), "occured": False})
            cs_res = _list(row.get("link_cs_id", "[]"))
            if cs_res and not self._copy_effects(st, wt, i, ch, unit, cs_res):
                notes.append(f"  status effect {row['link_cs_id']} of {new_res} not built (never recorded)")

        # 3. stats: supporter entries and the combatant's partner stats
        self._stats(st, wt, init, i, ch, old, new_res, level, added_rate, removed_rate, n)

        # 4. the skill card
        self._card(wt, unit, member, new_res, notes)
        return notes

    def remove(self, reply: dict, i: int) -> list:
        """Take slot i's supporter out of the battle: effects, passives, stats, card and its listings."""
        cache = reply.get("snapshot", {}).get("cache", {})
        st, wt, init = cache.get("battle_stage_wt", {}), cache.get("battle_wt", {}), cache.get("battle_init_wt", {})
        sups = st.get("supporters") or []
        old = sups[i] if i < len(sups) else None
        ch = (st.get("chars") or [None] * (i + 1))[i]
        if not old or not isinstance(ch, dict):
            return []
        n = len([c for c in st.get("chars") or [] if isinstance(c, dict)])
        unit = old["id"]
        removed_rate = self._drop_effects(st, wt, unit, old["res_id"])
        self._stats(st, wt, init, i, ch, old, None, 0, {}, removed_rate, n)
        cards = wt.get("cardMap") or {}
        dead = {int(k) for k, c in cards.items() if c.get("char_id") == unit}
        for k in dead:
            cards.pop(str(k), None)
        for k in [k for k, v in (wt.get("skillMap") or {}).items()
                  if (v.get("parent") or {}).get("type") == "CARD" and (v.get("parent") or {}).get("id") in dead]:
            wt["skillMap"].pop(k)
        wt["ep_skill_deck"] = [e for e in wt.get("ep_skill_deck") or [] if e.get("char_id") != unit]

        def drop(info):
            if isinstance((info or {}).get("all"), list):
                info["all"] = [x for x in info["all"] if x not in dead]
        drop(wt.get("deck_info"))
        for block in wt.get("action_blocks") or []:
            for a in block.get("actions", []):
                if isinstance(a.get("card_map"), dict):
                    for k in dead:
                        a["card_map"].pop(str(k), None)
                    drop(a.get("deck_info"))
        sups[i] = None
        if i < len(init.get("sups") or []):
            init["sups"][i] = None
        return [f"{ch['res_id']}: supporter {old['res_id']} removed"]

    def _drop_effects(self, st, wt, unit, old_res) -> dict:
        """Remove a supporter unit's passives and status effects. Returns the stat rates it gave."""
        old_prefix = f"{old_res}_"
        removed_rate = {}
        for kind in list((st.get("passives") or {}).keys()):
            keep = []
            for p in st["passives"][kind]:
                if p.get("linked_char_id") == unit:
                    removed_rate.update(self._rate_of(self.nb.get(p.get("res_id"))))
                else:
                    keep.append(p)
            if keep:
                st["passives"][kind] = keep
            else:
                del st["passives"][kind]
        cs_map = wt.get("csMap") or {}
        dead_cs = {k for k, v in cs_map.items()
                   if v.get("origin") == "TACTIC_PASSIVE" and str(v.get("from_tactic_passive", "")).startswith(old_prefix)}
        skills = wt.get("skillMap") or {}
        dead_skills = set()
        while True:   # the effects' skills, and effects those skills set up (skill_added)
            dead_skills = {str(s) for k in dead_cs for s in cs_map[k].get("skillEffs", [])}
            more = {k for k, v in cs_map.items() if k not in dead_cs and str(v.get("skill_added")) in dead_skills}
            if not more:
                break
            dead_cs |= more
        dead_cs_res = {cs_map[k]["res_id"] for k in dead_cs}
        dead_stacks = {str(skills[s]["stack_trigger"]) for s in dead_skills
                       if s in skills and skills[s].get("stack_trigger") is not None}
        dead_stacks |= {k for k, v in (wt.get("stackParentMap") or {}).items()
                        if any(str(e.get("parent_id")) in dead_skills for e in v)}
        dead_conds = {k for k, v in (wt.get("condMap") or {}).items() if str(v.get("stack_id")) in dead_stacks}
        for table, keys in (("csMap", dead_cs), ("skillMap", dead_skills), ("stackMap", dead_stacks),
                            ("stackParentMap", dead_stacks), ("condMap", dead_conds)):
            for k in keys:
                (wt.get(table) or {}).pop(k, None)
        stack_ids = {int(s) for s in dead_stacks}
        cond_ids = {int(c) for c in dead_conds}
        for k in list((wt.get("timingMap") or {}).keys()):
            wt["timingMap"][k] = [x for x in wt["timingMap"][k] if x not in stack_ids]
            if not wt["timingMap"][k]:
                del wt["timingMap"][k]
        for group in (wt.get("eventMaps") or {}).values():
            for k in list(group.keys()):
                if isinstance(group[k], list):
                    group[k] = [x for x in group[k] if x not in cond_ids]
                    if not group[k]:
                        del group[k]
        for block in wt.get("action_blocks") or []:
            block["actions"] = [a for a in block.get("actions", [])
                                if (a.get("action_cs") or {}).get("cs_res_id") not in dead_cs_res
                                and not set(map(str, (a.get("action_battle_log") or {}).get("params") or [])) & dead_cs_res]
        _prune_logs(wt, dead_cs_res)
        return removed_rate

    def _copy_effects(self, st, wt, i, ch, unit, cs_res) -> bool:
        """Copy the status effects `cs_res` from the newest recorded battle that has them."""
        from team import _cache, copy_effects
        for donor in reversed(self.donors):
            dst, dwt, _ = _cache(donor)
            keys = [k for k, v in (dwt.get("csMap") or {}).items() if v.get("res_id") in cs_res]
            if not keys:
                continue
            dslot = dwt["csMap"][keys[0]].get("char_id")
            dsups = dst.get("supporters") or []
            dsup = dsups[dslot - 1] if isinstance(dslot, int) and 0 < dslot <= len(dsups) else None
            emap = {dslot: ch["id"], wt.get("char", {}).get("id"): wt.get("char", {}).get("id")}
            emap[dwt.get("char", {}).get("id")] = wt.get("char", {}).get("id")
            if dsup:
                emap[dsup["id"]] = unit
            copy_effects({"snapshot": {"cache": {"battle_stage_wt": st, "battle_wt": wt, "battle_init_wt": {}}}},
                         donor, [int(k) for k in keys], emap)
            return True
        return False

    def _stats(self, st, wt, init, i, ch, old, new_res, level, added_rate, removed_rate, n):
        """Supporter entries and the combatant's partner stats, then the team totals (new_res None: removed)."""
        member = ch["id"]
        out = self.out_stats(new_res, level) if new_res is not None else \
            {"S_ATK_INC_ADD_OUT": 0, "S_DEF_INC_ADD_OUT": 0, "S_HP_INC_ADD_OUT": 0}
        init_sups = init.get("sups") or []
        for entry in (old, init_sups[i] if i < len(init_sups) else None):
            if entry and new_res is not None:
                entry["res_id"] = new_res
                entry["status"]["info"].update(out)
                if "level" in entry:
                    entry["level"] = level
        info = ch["status"]["info"]
        before = {k: info.get(k, 0) for k in ("S_ATK", "S_DEF", "S_HP")}
        for stat in ("ATK", "DEF", "HP"):
            key = f"S_PARTNER_BASE_{stat}"
            value = out[f"S_{stat}_INC_ADD_OUT"]
            had = key in info
            if value and new_res is not None:   # recorded snapshots list only non-zero supporter stats
                info[key] = value
            else:
                info.pop(key, None)
            rate_key = f"S_{stat}_INC_RATE_IN"
            if stat in added_rate:
                info[rate_key] = added_rate[stat]
            elif stat in removed_rate:
                info.pop(rate_key, None)
            if stat in removed_rate or stat in added_rate or value or had or new_res is None:
                rate = info.get(rate_key, 0)
                base = info.get(f"BASE_S_{stat}", 0)
                # rate on base + supporter stat, rounded to nearest: Owen 166 + 16 + round(14.56) = 197,
                # Tressa 168 + 13 + 28 + round(14.48) = 223 (both recorded)
                flat = base + info.get(key, 0)
                info[f"S_{stat}"] = flat + info.get(f"S_{stat}_INC_ADD_IN", 0) + \
                    ((flat * rate + 50) // 100 if rate else 0)
        delta = {k: info[k] - before[k] for k in before}
        live = next((c for c in wt.get("chars") or [] if isinstance(c, dict) and c.get("id") == member), None)
        if live:
            for k in ("S_PARTNER_BASE_ATK", "S_PARTNER_BASE_DEF", "S_PARTNER_BASE_HP",
                      "S_ATK_INC_RATE_IN", "S_DEF_INC_RATE_IN", "S_HP_INC_RATE_IN", "S_ATK", "S_DEF", "S_HP"):
                if k in info:
                    live["status"]["info"][k] = info[k]
                else:
                    live["status"]["info"].pop(k, None)
        # team totals (HP sum, ATK/DEF averages, recomputed exactly) in every copy, incl. the deck-setting action
        from team import TeamSwap
        TeamSwap._totals(st, wt, init, {"S_HP": delta["S_HP"], "S_ATK": delta["S_ATK"], "S_DEF": delta["S_DEF"],
                                        "S_DEF_SHIELD": 0}, n)

    def _card(self, wt, unit, member, new_res, notes):
        """The supporter's skill card p_<id>: cost, effects (skills) and its copies."""
        card_id = next((cid for cid, c in (wt.get("cardMap") or {}).items() if c.get("char_id") == unit), None)
        new_card = self.card.get(f"p_{new_res}")
        if card_id is None or not new_card:
            notes.append("  card not swapped")
            return
        card = wt["cardMap"][card_id]
        old_skills = [str(s) for s in card.get("skill_eff_ids", [])]
        effects = _list(new_card["link_skill_eff_id"])
        ids = []
        for n_eff, eff in enumerate(effects):
            if n_eff < len(old_skills):
                sid = int(old_skills[n_eff])
            else:
                sid = wt.get("skill_id", 0)
                wt["skill_id"] = sid + 1
            ids.append(sid)
            rec = {"res_id": eff, "caster_id": unit, "skill_id": sid, "parent": {"type": "CARD", "id": card["id"]},
                   "action_char_id": member, "stat_source": member}
            links = _list((self.skill.get(eff) or {}).get("link_cs_id", "[]"))
            if links:
                rec["link_cs_ids"] = links
            rec["eff_value"] = int(float((self.skill.get(eff) or {}).get("eff_value") or 0))
            wt.setdefault("skillMap", {})[str(sid)] = rec
        for s in old_skills[len(effects):]:
            wt["skillMap"].pop(s, None)
        cost = int(new_card["cost"])
        card.update(res_id=new_card["id"], skill_eff_ids=ids, cost=cost, cost_result=cost)
        if new_card.get("card_category") == "CARD_ATK":
            card["stat_crit"] = True
        else:
            card.pop("stat_crit", None)
        for block in wt.get("action_blocks") or []:
            for a in block.get("actions", []):
                copy_card = (a.get("card_map") or {}).get(card_id)
                if copy_card:
                    copy_card.update({k: card[k] for k in ("res_id", "skill_eff_ids", "cost", "cost_result")})
                    if "stat_crit" in card:
                        copy_card["stat_crit"] = True
                    else:
                        copy_card.pop("stat_crit", None)
        for e in wt.get("ep_skill_deck") or []:
            if e.get("isPartner") and e.get("char_id") == unit:
                e.update(char_res_id=new_res, card_res_id=new_card["id"], cost=cost * 100, origin_cost=cost)

    @staticmethod
    def _rate_of(nb) -> dict:
        """{'ATK': 8} for an nb_eff row like EFF_STAT_UP_PARTNER 'atk_inc_rate_8'."""
        import re
        m = re.fullmatch(r"(atk|def|hp)_inc_rate_(\d+)", str((nb or {}).get("opt_multiple_link", "")))
        return {m.group(1).upper(): int(m.group(2))} if m else {}
