"""
Chaos run state kept by the server: the team's HP pool.

The live server plays every Chaos battle itself (card_use answers carry its battle log; the client
only sends card ids), so a battle's real damage can't be known here. The run's HP is approximated:
  - it starts at the entered run's HP (enter reply stage_info.player)
  - a battle changes it as the recorded battle did: its battle_end HP minus its init_curhp (a battle
    can also heal)
  - any other replayed reply tied to the map spot (replay_server.STAGE_CONTEXT) that matches the
    request exactly moves it as the recording moved (e.g. a reward that heals); other replies can
    come from another recorded run and only show the run's HP
  - a rest (safety_spot/select with an ability whose effect is EFF_HP_HEAL_PCT_SAFETY) heals
    eff_value % of max HP, rounded down (recorded: 61 -> 127 of 333), up to max
and every reply of the run shows it: the battle snapshot (player, battle_wt.char, init_curhp, the
deck-setting action), battle_end, the rest action, and every `player` record.
"""

import json
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "data" / "db"


def _rows(name):
    d = json.loads((DB / name).read_text(encoding="utf-8"))
    return d if isinstance(d, list) else list(d.values())


def _list(v):
    v = str(v or "").strip("[]")
    return [x.strip() for x in v.split(",") if x.strip()]


class ChaosRun:
    def __init__(self):
        nb = {r["id"]: r for r in _rows("nb_eff(etc)@nb_eff.json")}
        self.heal_pct = {}   # safety ability id -> heal % of max HP
        for a in _rows("ability@ability.json"):
            for n in _list(a.get("link_nb_eff_id")):
                if (nb.get(n) or {}).get("nb_eff") == "EFF_HP_HEAL_PCT_SAFETY":
                    self.heal_pct[a["id"]] = int(float(nb[n]["eff_value"]))

    # ---- state (kept in the play state, shared by reconnects) ----------------------------------
    @staticmethod
    def _player_info(reply):
        p = reply.get("player") or ((reply.get("stage_info") or {}).get("player") if isinstance(reply.get("stage_info"), dict) else None)
        return ((p or {}).get("status") or {}).get("info") or {}

    @staticmethod
    def recorded_hp(key, reply):
        """The run HP a reply reports, before it is rewritten."""
        if key == "battle/battle_start":
            return (((reply.get("snapshot") or {}).get("cache") or {}).get("battle_init_wt") or {}).get("init_curhp")
        if key == "battle/battle_end":
            return ((((reply.get("battle_info") or {}).get("char") or {}).get("status") or {}).get("info") or {}).get("S_CURRENT_HP")
        if key == "safety_spot/select":
            return next((a["hp"] for a in reply.get("actions") or [] if isinstance(a, dict) and "hp" in a), None)
        return ChaosRun._player_info(reply).get("S_CURRENT_HP")

    @staticmethod
    def recorded_max(key, reply):
        """The current max HP a reply reports (S_HP: lowered by a mental break, raised by equipment)."""
        if key == "battle/battle_start":
            return None   # the battle is built from the team's stats; max HP comes from the map replies
        if key == "battle/battle_end":
            return ((((reply.get("battle_info") or {}).get("char") or {}).get("status") or {}).get("info") or {}).get("S_HP")
        return ChaosRun._player_info(reply).get("S_HP")

    @staticmethod
    def _credit_slots(reply):
        """The dicts that carry the run's credits: the reply itself, or its encounter `result`."""
        out = [d for d in (reply, reply.get("result")) if isinstance(d, dict) and isinstance(d.get("ingame_currency"), int)]
        return out

    @staticmethod
    def _option(state, select_id):
        """Rewards of an encounter option, from the last get_options reply."""
        for o in state.get("chaos_options") or []:
            if isinstance(o, dict) and o.get("id") == select_id:
                return [x for grp in o.get("succ_rewards") or [] for x in grp if isinstance(x, dict)]
        return []

    def credits(self, key: str, params: dict, reply: dict, state: dict, exact: bool, same_run: bool):
        """
        The run's credits. Gains the server can work out itself (a reward's credits, equipment turned
        into credits, an encounter option) are added here; other changes come from replies recorded at
        this run's spot. Every reply then shows the run's credits, not a recorded run's.
        """
        slots = self._credit_slots(reply)
        recorded = slots[0]["ingame_currency"] if slots else None
        gain = None
        if key == "spot_reward/get" and isinstance(reply.get("reward_info"), dict):
            info = [r for r in reply["reward_info"].get("info") or [] if isinstance(r, dict)]
            state["chaos_discard"] = {str(r.get("index")): int(r["discard_currency"]) for r in info if "discard_currency" in r}
            state["chaos_coins"] = {str(r.get("index")): sum(int(x.get("value") or 0) for x in r.get("reward") or []
                                                            if isinstance(x, dict) and x.get("type") == "INGAME_CURRENCY")
                                    for r in info}
        elif key == "encounter/get_options" and isinstance(reply.get("result"), dict):
            state["chaos_options"] = reply["result"].get("options") or []
        elif key == "spot_reward/get_ingame_currency":
            gain = (state.get("chaos_coins") or {}).pop(str(params.get("index")), 0)
        elif key == "spot_reward/discard" and reply.get("res") == "ok":
            gain = (state.get("chaos_discard") or {}).pop(str(params.get("index")), 0)
            if not slots:   # not recorded: answer like the other reward choices
                reply.update(res_id="ingame_currency", ingame_currency=0, actions=[])
                slots = [reply]
        elif key == "encounter/select_option":
            sid = (params.get("info") or {}).get("select_id")
            gain = sum(int(x.get("value") or 0) for x in self._option(state, sid) if x.get("type") == "CREDIT_VALUE")
        credits, rec = state.get("chaos_credits"), state.get("chaos_credit_rec")
        # a reply recorded at this spot for this choice already has the change (bonuses included)
        if exact and (same_run or key == "encounter/select_option") and key != "spot_reward/discard":
            gain = None
        if gain is not None and credits is not None:
            credits, rec = max(0, credits + gain), None   # the next recorded value is a new baseline
        elif recorded is not None:
            if credits is None:
                credits = recorded
            elif exact and same_run and rec is not None:
                credits = max(0, credits + recorded - rec)
            if exact and same_run:
                rec = recorded
        state["chaos_credits"], state["chaos_credit_rec"] = credits, rec
        if credits is not None:
            for d in slots:
                d["ingame_currency"] = credits

    def apply(self, key: str, params: dict, reply: dict, state: dict, exact: bool = True, same_run: bool = True):
        """exact + same_run: the reply was recorded at this run's map spot for this request."""
        if key == "chaos/enter_embody_chaos_stage":
            state.update(chaos_hp=None, chaos_rec=None, chaos_regist=None, chaos_discard={}, chaos_coins={},
                         chaos_options=[], chaos_credits=None, chaos_credit_rec=None)
        self.credits(key, params, reply, state, exact, same_run)
        recorded = self.recorded_hp(key, reply)
        prev_rec = state.get("chaos_rec")
        if recorded is not None and exact and same_run:
            state["chaos_rec"] = recorded   # a borrowed reply's numbers belong to another run
        info = self._player_info(reply)
        # max HP starts from the run's entry; later only replies recorded at this run's spot change it
        # (a mental break cuts it by a third, equipment raises it). Replies from another recorded run
        # had another team and equipment.
        if key == "chaos/enter_embody_chaos_stage" and "S_HP" in info:
            state["chaos_max"] = info["S_HP"]
            state["chaos_base"] = info.get("S_HP_INIT") or info["S_HP"]
        else:
            cur_max = self.recorded_max(key, reply)
            if cur_max and exact and same_run:
                state["chaos_max"] = cur_max
        if state.get("chaos_hp") is None:   # a new run, or a run continued after a server restart
            if "S_CURRENT_HP" in info:
                state["chaos_hp"] = info["S_CURRENT_HP"]
            else:
                return
        hp, top = state["chaos_hp"], state.get("chaos_max") or state["chaos_hp"]
        hp = min(hp, top)   # a mental break lowers max HP below the current HP

        if key == "battle/battle_start":
            state["chaos_regist"] = hp
            cache = (reply.get("snapshot") or {}).get("cache") or {}
            st, wt, init = cache.get("battle_stage_wt") or {}, cache.get("battle_wt") or {}, cache.get("battle_init_wt") or {}
            for rec in (st.get("player"), wt.get("char")):
                i = ((rec or {}).get("status") or {}).get("info")
                if i and "S_CURRENT_HP" in i:
                    i["S_CURRENT_HP"] = hp
                    if "S_HP" in i:
                        i["S_HP"] = top
                    if "S_HP_REGIST" in i:
                        i["S_HP_REGIST"] = hp
            if "init_curhp" in init:
                init["init_curhp"] = hp
            for block in wt.get("action_blocks") or []:
                for a in block.get("actions", []):
                    if a.get("type") == "action_deck_setting" and "hp" in a:
                        a["hp"] = hp
                        if "max_hp" in a:
                            a["max_hp"] = top
        elif key == "battle/battle_end" and isinstance(reply.get("battle_info"), dict):
            bi = reply["battle_info"]
            ci = ((bi.get("char") or {}).get("status") or {}).get("info") or {}
            if "init_curhp" in bi and "S_CURRENT_HP" in ci:
                change = int(ci["S_CURRENT_HP"]) - int(bi["init_curhp"])
                bi["init_curhp"] = hp
                hp = max(1, min(top, hp + change))
                ci["S_CURRENT_HP"] = hp
                if not (exact and same_run):
                    state["chaos_rec"] = None   # the recorded loss was this battle's; don't count it again
        elif key == "safety_spot/select" and params.get("ability_id") in self.heal_pct:
            before = hp
            hp = min(top, hp + top * self.heal_pct[params["ability_id"]] // 100)
            for a in reply.get("actions") or []:
                if isinstance(a, dict) and "hp" in a:   # the client shows old_hp + value
                    a.update(old_hp=before, hp=hp, max_hp=top, value=hp - before)
            if not (exact and same_run):
                state["chaos_rec"] = None
        elif key == "encounter/select_option" and not exact:   # recorded: its HP change comes later
            for x in self._option(state, (params.get("info") or {}).get("select_id")):
                v = int(x.get("value") or 0)
                if x.get("type") == "MAX_HP_PCT":
                    grow = round(top * v / 100)
                    top = state["chaos_max"] = top + grow
                    hp = hp + max(grow, 0)
                elif x.get("type") == "HP_PCT":
                    hp = max(1, min(top, hp + round(hp * v / 100)))
            state["chaos_rec"] = None
        elif exact and same_run and recorded is not None and prev_rec is not None and recorded != prev_rec:
            hp = max(1, min(top, hp + recorded - prev_rec))   # e.g. a reward that heals
        state["chaos_hp"] = hp
        self._show(reply, hp, {"S_HP": top, "S_HP_INIT": state.get("chaos_base") or top,
                               "S_HP_REGIST": state.get("chaos_regist")})

    @classmethod
    def _show(cls, node, hp, maxes):
        """Every `player` record (not the 'without this item' copies kept by equipment) shows the run HP."""
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "changed_player_info_without_nonbattle" or k == "snapshot":
                    continue
                if k == "player" and isinstance(v, dict):
                    i = (v.get("status") or {}).get("info") or {}
                    if "S_CURRENT_HP" in i:
                        i["S_CURRENT_HP"] = hp
                        for m, value in maxes.items():
                            if m in i and value is not None:
                                i[m] = value
                cls._show(v, hp, maxes)
        elif isinstance(node, list):
            for x in node:
                cls._show(x, hp, maxes)
