"""
Chaos encounter options played from the game's data instead of a recording.

An encounter choice is answered in steps (seen in every recorded encounter):
  select_option   result.step 2, result.info.actions = the option's script up to and including its
                  first "reward" step (each listed as {idx, type, eff_id, act_idx, target: ""})
  play_reward     result.actions = the reward actions for that reward step; info.actions = []
  continue        the next part of the script (up to the next "reward" step), step 2;
                  step 3 with no actions once the script has ended
  select_end      step 5
The script is the client's enact/<encounter>/<option>_o.sract (extracted to data/enact), and the
option's success rewards (get_options succ_rewards) come in groups, one group per "reward" step.

A recorded reply is kept when it already belongs to the chosen option. Otherwise the steps are
rebuilt from the script, and the rewards from the encounter_reward table:
  CREDIT_VALUE          INGAME_CURRENCY {currency_id, from_value, value}
  HP_PCT                DAMAGE {damage, hp, max_hp}             (% of max HP)
  MAX_HP_PCT            MAX_HP_UP {prev_max_hp, hp, max_hp}
  EQUIPMENT_RANDOM /
  EQUIPMENT_PRE_RANDOM  SELECT_EQUIPMENT_GET {select_equipment_resids: [one item rolled from the
                        reward's relic_filter pool], recommend, discard_currency 30 Rare / 60 Legendary}
  EQUIPMENT_ID          SELECT_EQUIPMENT_GET with the reward's item
  COMBATANT_SPARK_SELECT  COMBATANT_SPARK_SELECT (the client then asks which card)
  COMBATANT_SPARK_RANDOM  COMBATANT_SPARK {result_cards: [a card of the run's deck]}
  STAGE_PARAMETER_ADD   STAGE_PARAMETER_CHANGE {from_value, value, min, max, stage_parameter_resid}
Options whose script leads into another encounter, a battle or a story scene keep the recorded flow.
"""

import copy
import json
import random
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "db"
ENACT = ROOT / "data" / "enact"
# script steps that hand over to something the recording drives
LEAVES = {"encounter", "battle", "battle_wave", "battle_seq", "simulate_battle", "story", "map_command",
          "proc_fate", "enter_replay"}
DISCARD = {"RARITY_RARE": 30, "RARITY_LEGEND": 60}


def _rows(pattern):
    out = []
    for f in sorted(DB.glob(pattern)):
        d = json.loads(f.read_text(encoding="utf-8"))
        out += d if isinstance(d, list) else list(d.values())
    return out


def _list(v):
    return [x.strip() for x in str(v or "").strip("[]").split(",") if x.strip()]


class Encounters:
    def __init__(self):
        self.scripts = {p.stem: p for p in ENACT.glob("*/*.sract")} if ENACT.exists() else {}
        self.rewards = {r["id"]: r for r in _rows("encounter_reward*@encounter_reward.json")}
        self.filters = {r["id"]: r for r in _rows("relic_filter@relic_filter.json")}
        self.relics = [r for r in _rows("relic@relic.json") if r.get("relic_category") == "EQUIPMENT"]
        self.rarity = {r["id"]: r.get("rarity") for r in self.relics}
        self.params = {r["id"]: r for r in _rows("stage_parameter*@stage_parameter.json")}
        # a combatant's Epiphany gives one of its unique cards: combatant res id -> [c_<res>_uniN]
        self.uniques = {}
        for r in _rows("card(*)@card.json"):
            m = re.fullmatch(r"c_(\d+)_uni\d+", str(r.get("id")))
            if m:
                self.uniques.setdefault(int(m.group(1)), []).append(r["id"])
        self.rng = random.Random()

    # ---- data --------------------------------------------------------------------------------
    def script(self, eff_id):
        """The option's script as parts split after each "reward" step, or None to keep the recording."""
        path = self.scripts.get(eff_id)
        if not path:
            return None
        try:
            acts = json.loads(path.read_text(encoding="utf-8-sig")).get("actions") or []
        except (OSError, ValueError):
            return None
        if any(a.get("type") in LEAVES for a in acts):
            return None
        parts, cur = [], []
        for a in acts:
            cur.append({"idx": str(a.get("idx")), "type": a.get("type"), "eff_id": eff_id,
                        "act_idx": str(a.get("idx")), "target": ""})
            if a.get("type") == "reward":
                parts.append(cur)
                cur = []
        parts.append(cur)
        final = str(acts[-1].get("idx")) if acts else "0"
        return parts, final

    def roll_equipment(self, link):
        """One item from a relic_filter pool (rarity list, tags, slot type), weighted by reward_ratio."""
        f = self.filters.get(link)
        if not f:
            return link if link in self.rarity else None
        rar, tags, kind = set(_list(f.get("relic_rarity"))), set(_list(f.get("tag"))), f.get("relic_type")
        pool = [r for r in self.relics
                if (not rar or r.get("rarity") in rar)
                and (not tags or tags & set(_list(r.get("reward_tag"))))
                and (kind in (None, "", "NONE") or r.get("relic_type") == kind)]
        if not pool:
            return None
        weights = [max(1, int(float(r.get("reward_ratio") or 1))) for r in pool]
        return self.rng.choices(pool, weights)[0]["id"]

    # ---- steps -------------------------------------------------------------------------------
    def apply(self, key, params, reply, state, run):
        """Rewrite an encounter step for the option this run chose. `run` is the ChaosRun."""
        res = reply.get("result") if isinstance(reply.get("result"), dict) else None
        if key == "encounter/select_option":
            state["chaos_enc"] = None
            sid = (params.get("info") or {}).get("select_id")
            opt = next((o for o in state.get("chaos_options") or [] if isinstance(o, dict) and o.get("id") == sid), None)
            if opt is None or res is None:
                return
            eff = opt.get("option_eff_id") or f"{sid}_o"
            info = res.get("info") if isinstance(res.get("info"), dict) else None
            if info is not None and info.get("option_eff_id") == eff and state.get("from_run", True):
                return   # the followed recording chose this option here: its next steps fit
            built = self.script(eff)
            if not built:
                return
            parts, final = built
            info = res.setdefault("info", {})
            info.update(option_id=sid, option_eff_id=eff, final_action_idx=final, actions=parts[0], effects=[])
            res["step"] = 2
            state["chaos_enc"] = {"eff": eff, "sid": sid, "parts": parts, "part": 0, "final": final,
                                  "groups": opt.get("succ_rewards") or [], "group": 0,
                                  "max_before": state.get("chaos_max")}
            return
        enc = state.get("chaos_enc")
        if not enc or res is None:
            if key in ("encounter/exit_encounter", "encounter/get_options", "stage/enter_spot"):
                state["chaos_enc"] = None
            return
        info = res.setdefault("info", {})
        info.update(option_id=enc["sid"], option_eff_id=enc["eff"], final_action_idx=enc["final"])
        if key == "encounter/play_reward":
            group = enc["groups"][enc["group"]] if enc["group"] < len(enc["groups"]) else []
            enc["group"] += 1
            acts = [a for x in group if isinstance(x, dict) for a in [self.reward_action(x, state, enc)] if a]
            res["actions"] = acts
            info.update(actions=[], effects=copy.deepcopy(acts))
            res["step"] = 2
        elif key == "encounter/continue":
            enc["part"] += 1
            part = enc["parts"][enc["part"]] if enc["part"] < len(enc["parts"]) else []
            info.update(actions=part, effects=[])
            res["step"] = 2 if part else 3
            res.pop("actions", None)
        elif key in ("encounter/select_end", "encounter/exit_encounter"):
            info.update(actions=[], effects=[])
            if key == "encounter/select_end":
                res["step"] = 5
            else:
                state["chaos_enc"] = None

    def spark_card(self, char, state):
        """A new unique card for a combatant (a `chars` entry), added to the run's cards."""
        pool = self.uniques.get(int(char.get("res_id") or 0)) or []
        if not pool:
            return None
        have = {c.get("res_id") for c in (state.get("chaos_cards") or {}).values() if isinstance(c, dict)}
        res = self.rng.choice([c for c in pool if c not in have] or pool)
        card = {"id": self._id(state), "res_id": res, "char_id": char.get("id")}
        state.setdefault("chaos_cards", {})[str(card["id"])] = card
        return card

    def spark_pick(self, key, params, reply, state):
        """The combatant picked for an Epiphany (nonbattle/select {slot_id}) gets a new unique card."""
        if key == "encounter/play_reward" or key == "spot_reward/get":
            for a in ((reply.get("result") or {}) if isinstance(reply.get("result"), dict) else reply).get("actions") or []:
                if isinstance(a, dict) and a.get("type") == "COMBATANT_SPARK_SELECT" and not a.get("done"):
                    state["chaos_spark_pick"] = a.get("enc_reward_resid") or "spark"
            return
        if key != "nonbattle/select" or not state.get("chaos_spark_pick") or params.get("slot_id") is None                 or params.get("select_resids"):
            return
        rid = state.pop("chaos_spark_pick")
        if any(isinstance(a, dict) and a.get("type") == "COMBATANT_SPARK"
               and any(c.get("char_id") == params["slot_id"] for c in a.get("result_cards") or [])
               for a in reply.get("actions") or []):
            return   # recorded for this combatant
        char = next((c for c in state.get("chaos_chars") or [] if isinstance(c, dict) and c.get("id") == params["slot_id"]), None)
        card = self.spark_card(char, state) if char else None
        if not card:
            return
        reply["actions"] = [{"id": self._id(state), "type": "COMBATANT_SPARK", "done": True, "result_msg": "",
                             "result_cards": [card], "enc_reward_resid": rid}]

    def _id(self, state):
        state["chaos_act_id"] = n = int(state.get("chaos_act_id") or 80000) + 1
        return n

    def reward_action(self, x, state, enc):
        rid, kind = x.get("res_id"), x.get("type")
        row = self.rewards.get(rid) or {}
        link = row.get("reward_multiple_link")
        value = int(x.get("value") or row.get("amount_min") or 0)
        base = {"id": self._id(state), "type": None, "done": True, "result_msg": "", "enc_reward_resid": rid}
        hp, top = state.get("chaos_hp") or 0, state.get("chaos_max") or 0
        if kind == "CREDIT_VALUE":
            return dict(base, type="INGAME_CURRENCY", currency_id="ingame_currency", from_value=0, value=value,
                        _own=True)   # ChaosRun.credits() applies it to the run's credits
        if kind == "HP_PCT":   # HP itself was changed when the option was chosen (ChaosRun.apply)
            return dict(base, type="DAMAGE", damage=abs(round(top * value / 100)), hp=hp, max_hp=top)
        if kind == "MAX_HP_PCT":   # max HP was raised when the option was chosen
            return dict(base, type="MAX_HP_UP", prev_max_hp=enc.get("max_before") or top, hp=hp, max_hp=top)
        if kind in ("EQUIPMENT_RANDOM", "EQUIPMENT_PRE_RANDOM", "EQUIPMENT_ID"):
            res = link if kind == "EQUIPMENT_ID" else self.roll_equipment(link)
            if not res:
                return None
            discard = DISCARD.get(self.rarity.get(res), 30)
            # waiting for the player: a pick (nonbattle/select) or turning it into credits (nonbattle/discard)
            state.setdefault("chaos_pending", []).append({"tag": f"{base['id']}:SELECT_EQUIPMENT_GET:{res}",
                                                          "eq": [res], "discard": discard})
            return dict(base, type="SELECT_EQUIPMENT_GET", done=False, select_equipment_resids=[res], recommend=[0],
                        show_cant_spark_popup=[], discard_currency=discard)
        if kind == "COMBATANT_SPARK_SELECT":   # the player picks a combatant from `chars`
            state["chaos_spark_pick"] = rid
            return dict(base, type="COMBATANT_SPARK_SELECT", done=False, chars=copy.deepcopy(state.get("chaos_chars") or []))
        if kind == "COMBATANT_SPARK_RANDOM":
            chars = [c for c in state.get("chaos_chars") or [] if isinstance(c, dict) and c.get("id")]
            card = self.spark_card(self.rng.choice(chars), state) if chars else None
            return dict(base, type="COMBATANT_SPARK", result_cards=[card]) if card else None
        if kind == "STAGE_PARAMETER_ADD":
            pid = (_list(x.get("link_res_ids")) or [None])[0] if isinstance(x.get("link_res_ids"), str) \
                else ((x.get("link_res_ids") or [None])[0])
            if not pid:
                return None
            vals = state.setdefault("chaos_params", {})
            p = self.params.get(pid) or {}
            lo, hi = int(float(p.get("min_value") or p.get("min") or 0)), int(float(p.get("max_value") or p.get("max") or 10))
            before = int(vals.get(pid, 0))
            vals[pid] = max(lo, min(hi, before + value))
            return dict(base, type="STAGE_PARAMETER_CHANGE", from_value=before, min=lo, max=hi, value=vals[pid],
                        stage_parameter_resid=pid, stage_parameter_open=True)
        return None
