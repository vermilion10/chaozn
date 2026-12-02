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

import copy
import json
from pathlib import Path

from encounters import Encounters

DB = Path(__file__).resolve().parent.parent / "data" / "db"
SLOT_OF = {"EQUIP_WEAPON": 1, "EQUIP_ARMOR": 2, "EQUIP_ACC": 3}   # relic_type -> slot_type


def _rows(name):
    d = json.loads((DB / name).read_text(encoding="utf-8"))
    return d if isinstance(d, list) else list(d.values())


def _list(v):
    v = str(v or "").strip("[]")
    return [x.strip() for x in v.split(",") if x.strip()]


class ChaosRun:
    def __init__(self):
        self.enc = Encounters()   # encounter options played from the game's scripts and reward tables
        # health an accessory adds, by star grade (only accessories add health)
        self.acc_hp = {int(r["id"]): int(r["s_hp"]) for r in _rows("equip_stat_define@equip_stat_define.json")
                       if str(r.get("id")).isdigit()}
        self.eq_rarity = {r["id"]: r.get("rarity") for r in _rows("relic@relic.json")}
        self.eq_slot = {r["id"]: SLOT_OF[r["relic_type"]] for r in _rows("relic@relic.json")
                        if r.get("relic_type") in SLOT_OF}   # equipment res id -> slot type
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

    def _equipment(self, key, params, reply, state, exact):
        """
        Credits from equipment and rest-spot choices: an equipment placed in an occupied slot sells the
        old one for its discard value; training (a card for a cost) charges when the card is taken.
        """
        slots = self.eq_slot
        for e in reply.get("equipments") or []:
            if isinstance(e, dict) and "res_id" in e and "slot_type" in e:
                slots[e["res_id"]] = e["slot_type"]
        worn = state.setdefault("chaos_eq", {})   # "char:slot" -> sell value
        if key == "spot_reward/get" and isinstance(reply.get("reward_info"), dict):
            state["chaos_eq_offer"] = {str(r.get("index")): (int(r.get("discard_currency") or 0),
                                       [x.get("res_id") for x in r.get("reward") or [] if isinstance(x, dict) and x.get("type") == "EQUIPMENT"])
                                       for r in reply["reward_info"].get("info") or [] if isinstance(r, dict)}
        elif key == "spot_reward/select":
            value, offered = (state.get("chaos_eq_offer") or {}).get(str(params.get("index")), (0, []))
            (state.get("chaos_discard") or {}).pop(str(params.get("index")), None)
            i = int(params.get("slot_index") or 0)
            res = offered[i] if i < len(offered) else None
            got = (reply.get("reward") or {}).get("equipment") if exact else None
            slot = got.get("slot_type") if isinstance(got, dict) and got.get("res_id") == res else slots.get(res)
            if res and slot is not None:
                where = f"{params.get('char_index')}:{slot}"
                old = worn.get(where, 0)
                worn[where] = value
                return old
        elif key == "nonbattle/select" and params.get("slot_id") is not None:
            res = next((r for r in params.get("select_resids") or [] if str(r).startswith("eq_")), None)
            if res and slots.get(res) is not None:
                where = f"{params['slot_id']}:{slots[res]}"
                old = worn.get(where, 0)
                worn[where] = 0   # an encounter's equipment: its sell value isn't in the reply
                return old
        elif key == "safety_spot/select":
            sel = (reply.get("safety_info") or {}).get("select_ability") or {}
            state["chaos_cost"] = int(sel.get("cost") or 0) if exact and sel.get("ability_id") == params.get("ability_id") else 0
        elif key == "nonbattle/select" and state.get("chaos_cost") and params.get("select_resids"):
            cost, state["chaos_cost"] = state["chaos_cost"], 0
            return -cost
        elif key == "nonbattle/skip":
            state["chaos_cost"] = 0
        return 0

    def _gear(self, key, params, reply, state, exact):
        """
        The run's equipment. A pick answered with another pick's reply (another item or combatant)
        is rewritten to put the chosen item on the chosen combatant; equipment turned into credits
        is answered with that reward marked done; replies listing the run's equipment show this run's.
        """
        if key == "chaos/enter_embody_chaos_stage":
            si = reply.get("stage_info") if isinstance(reply.get("stage_info"), dict) else {}
            state["chaos_equipments"] = copy.deepcopy(reply.get("equipments") or si.get("equipments") or [])
        if key == "spot_reward/get" and isinstance(reply.get("reward_info"), dict):
            state["chaos_rewards"] = {str(r.get("index")): copy.deepcopy(r) for r in reply["reward_info"].get("info") or []
                                      if isinstance(r, dict)}
        entry = (state.get("chaos_rewards") or {}).get(str(params.get("index")))
        if key == "spot_reward/select" and entry:
            eqs = [x for x in entry.get("reward") or [] if isinstance(x, dict) and x.get("type") == "EQUIPMENT"]
            i, char = int(params.get("slot_index") or 0), params.get("char_index")
            if i < len(eqs):
                res = eqs[i].get("res_id")
                got = (reply.get("reward") or {}).get("equipment")
                if not (isinstance(got, dict) and got.get("res_id") == res and got.get("char_id") == char):
                    got = self._new_eq(state, got, char, res)
                    r = copy.deepcopy(entry)
                    r.update(completed="yes", completed_index=i, equipment=got)
                    reply.update(index=params.get("index"), slot_index=i, reward=r)
                self._wear(state, got)
        elif key == "spot_reward/discard" and entry:
            r = copy.deepcopy(entry)
            r["completed"] = "discard"
            reply.update(index=params.get("index"), reward=r)
        elif key == "nonbattle/select" and params.get("slot_id") is not None:
            res = next((r for r in params.get("select_resids") or [] if str(r).startswith("eq_")), None)
            char = params["slot_id"]
            acts = [a for a in reply.get("actions") or [] if isinstance(a, dict) and a.get("type") == "EQUIPMENT_GET"]
            if res:
                given = [e for a in acts for e in a.get("result_equipments") or [] if isinstance(e, dict)]
                got = next((e for e in given if e.get("res_id") == res and e.get("char_id") == char), None)
                if got is None:
                    got = self._new_eq(state, given[0] if given else None, char, res)
                    if not acts:   # another kind of pick's reply (e.g. a card copy)
                        acts = [{"id": got["id"], "type": "EQUIPMENT_GET", "done": True, "result_msg": "",
                                 "show_cant_spark_popup": []}]
                        reply["actions"] = acts
                    for a in acts:
                        a["result_equipments"] = [copy.deepcopy(got)]
                self._wear(state, got)
        own = state.get("chaos_equipments")
        if isinstance(reply.get("equipments"), list):
            # even a reply recorded for this exact request lists the recorded run's equipment
            if own is None:
                state["chaos_equipments"] = copy.deepcopy(reply["equipments"])
            else:
                reply["equipments"] = copy.deepcopy(own)
        elif key in ("nonbattle/select", "spot_reward/select") and own and reply.get("res") == "ok" and                 (params.get("slot_id") is not None or key == "spot_reward/select"):
            reply["equipments"] = copy.deepcopy(own)

    # ---- the run's map ---------------------------------------------------------------------------
    # Every Chaos map is generated per run; replies carry the whole map (spot_list) with the spots
    # cleared on the recorded path. The run follows the recording it entered with; a spot that
    # recording never entered is played as one it did enter, of the same type and nearest floor.
    NEAR = {"SPOT_TYPE_ELITE": ["SPOT_TYPE_BATTLE"], "SPOT_TYPE_BATTLE": ["SPOT_TYPE_ELITE"],
            "SPOT_TYPE_SUPPLY": ["SPOT_TYPE_UNKNOWN"], "SPOT_TYPE_UNKNOWN": ["SPOT_TYPE_SUPPLY"]}

    def spot_alias(self, real, state, recorded):
        """The recorded spot that answers for the run's spot `real` (recorded: {spot: (type, floor)})."""
        spots = {s.get("id"): s for s in state.get("chaos_map") or [] if isinstance(s, dict)}
        visited = state.setdefault("chaos_visited", [])
        cur = state.get("chaos_cur")
        if cur is not None and cur != real and cur not in visited:
            visited.append(cur)
        state["chaos_cur"] = real
        aliases = state.setdefault("chaos_alias", {})
        if real in recorded or real not in spots or not recorded:
            alias = real
        else:
            kind, floor = spots[real].get("type"), int(spots[real].get("floor") or 0)
            used = set(aliases.values())
            alias = real
            for kinds in ([kind], self.NEAR.get(kind, []), None):
                cands = [sid for sid, (t, f) in recorded.items()
                         if (t in kinds if kinds is not None else t != "SPOT_TYPE_BOSS")]
                if cands:
                    alias = min(cands, key=lambda sid: (sid in used, abs(int(recorded[sid][1] or 0) - floor)))
                    break
        aliases[str(real)] = alias
        return alias

    @classmethod
    def _maps(cls, node):
        if isinstance(node, dict):
            if isinstance(node.get("spot_list"), list):
                yield node
            for k, v in node.items():
                if k != "spot_list":
                    yield from cls._maps(v)
        elif isinstance(node, list):
            for x in node:
                yield from cls._maps(x)

    def show_map(self, key, reply, state):
        """Every map in a reply shows the run's map, with the spots this run cleared."""
        if key == "chaos/enter_embody_chaos_stage":
            stage = (reply.get("stage_info") or {}).get("stage") or {}
            state.update(chaos_map=copy.deepcopy(stage.get("spot_list") or []), chaos_cur=stage.get("playing_spot_id"),
                         chaos_visited=[], chaos_alias={})
            return
        base = state.get("chaos_map")
        if not base:
            return
        real = state.get("chaos_cur")
        alias = (state.get("chaos_alias") or {}).get(str(real), real)
        visited = set(state.get("chaos_visited") or [])
        floors = {s.get("id"): s.get("floor") for s in base if isinstance(s, dict)}
        for node in self._maps(reply):
            done = {s.get("id"): s.get("clear") for s in node["spot_list"] if isinstance(s, dict)}
            spots = copy.deepcopy(base)
            for s in spots:
                s["clear"] = 1 if s.get("id") in visited else (done.get(alias) or 0) if s.get("id") == real else 0
            node["spot_list"] = spots
            for k in ("last_spot_id", "playing_spot_id"):
                if k in node and real is not None:
                    node[k] = real
        si = reply.get("spot_info")
        if isinstance(si, dict) and si.get("spot_id") == alias and real is not None:
            si["spot_id"] = real
            if real in floors:
                si["floor"] = floors[real]

    @staticmethod
    def _effects(key, params, reply, state):
        """
        Choices waiting on the map (e.g. the entrance's equipment pick). A get_nonebattle_effects reply
        recorded in another run can still list a choice this run already made: it is left out, or
        the client offers it again after every reward.
        """
        def tag(a):
            return f"{a.get('id')}:{a.get('type')}:{','.join(map(str, a.get('select_equipment_resids') or []))}"
        done = state.setdefault("chaos_resolved", [])
        if key == "stage/get_nonebattle_effects" and isinstance(reply.get("actions"), list):
            reply["actions"] = [a for a in reply["actions"] if not (isinstance(a, dict) and tag(a) in done)]
            state["chaos_pending"] = [{"tag": tag(a), "eq": list(a.get("select_equipment_resids") or []),
                                       "discard": int(a.get("discard_currency") or 0)}
                                      for a in reply["actions"] if isinstance(a, dict) and a.get("done") is False]
        elif key in ("nonbattle/select", "nonbattle/skip", "nonbattle/discard"):
            pending = state.get("chaos_pending") or []
            picked = set(params.get("select_resids") or [])
            hit = next((p for p in pending if key != "nonbattle/select" or picked & set(p["eq"])), None)
            if hit:
                pending.remove(hit)
                done.append(hit["tag"])
                if key == "nonbattle/discard":
                    state["chaos_nb_discard"] = hit["discard"]

    @staticmethod
    def _card_copy(key, params, reply, state):
        """A card copy answered with another copy's reply copies the card the player picked."""
        cards = state.setdefault("chaos_cards", {})
        for c in reply.get("cards") or []:
            if isinstance(c, dict) and "id" in c:
                cards[str(c["id"])] = c
        if key != "nonbattle/select" or len(params.get("select_ids") or []) != 1:
            return
        picked = cards.get(str(params["select_ids"][0]))
        acts = [a for a in reply.get("actions") or [] if isinstance(a, dict) and a.get("type") == "CARD_COPY"]
        if not picked or not acts:
            return
        for a in acts:
            out = []
            for c in a.get("result_cards") or []:
                if isinstance(c, dict) and c.get("res_id") != picked.get("res_id"):
                    new = {k: v for k, v in c.items() if k in ("id", "add_talents")}
                    new.update({k: copy.deepcopy(v) for k, v in picked.items() if k != "id"})
                    c = new
                out.append(c)
            a["result_cards"] = out

    @staticmethod
    def _latent(key, params, reply, state):
        """
        Latent Epiphany (a battle reward): resolve_sparks offers a card (card_id) and candidate upgrades
        (r_spark_candis); the pick (nonbattle/select select_ids [n]) is the candidate's index, answered
        with CARD_R_SPARK {result_cards: [that card with r_spark = candidate n]}.
        """
        if key == "spot_reward/resolve_sparks":
            act = next((a for a in reply.get("actions") or [] if isinstance(a, dict) and a.get("type") == "SELECT_CARD_R_SPARK"), None)
            state["chaos_rspark"] = {"card": act.get("card_id"), "candis": act.get("r_spark_candis") or [],
                                     "id": act.get("id")} if act else None
            return
        offer = state.get("chaos_rspark")
        if key != "nonbattle/select" or not offer or len(params.get("select_ids") or []) != 1:
            return
        state["chaos_rspark"] = None
        n = params["select_ids"][0]
        if not isinstance(n, int) or not 0 <= n < len(offer["candis"]):
            return
        card = dict((state.get("chaos_cards") or {}).get(str(offer["card"])) or {"id": offer["card"]})
        card.update(id=offer["card"], r_spark=copy.deepcopy(offer["candis"][n]))
        card.pop("r_spark_candis", None)
        acts = [a for a in reply.get("actions") or [] if isinstance(a, dict) and a.get("type") == "CARD_R_SPARK"]
        if not acts:
            acts = [{"id": (offer.get("id") or 0) + 1, "type": "CARD_R_SPARK", "done": True, "result_msg": ""}]
        for a in acts:
            a["result_cards"] = [copy.deepcopy(card)]
        reply["actions"] = acts

    def _deck(self, key, reply, state):
        """
        The run's deck as replies list it: the recording's deck (it also changes inside battles, which
        are not simulated here), with every card this run gained or changed through its own choices
        on top (an action's result_cards: CARD_GET, CARD_COPY, an Epiphany's COMBATANT_SPARK, a Latent
        Epiphany's CARD_R_SPARK). After a battle the reward list also carries the run's equipment: the
        battle's own list is the recording's.
        """
        own = state.setdefault("chaos_own_cards", {})
        res = reply.get("result") if isinstance(reply.get("result"), dict) else {}
        for a in (reply.get("actions") or []) + (res.get("actions") or []):
            for c in (a.get("result_cards") or []) if isinstance(a, dict) else []:
                if isinstance(c, dict) and "id" in c and c.get("res_id"):
                    own[str(c["id"])] = {**own.get(str(c["id"]), {}), **copy.deepcopy(c)}
        listed = reply.get("cards")
        if isinstance(listed, list) and own:
            ids = {str(c.get("id")) for c in listed if isinstance(c, dict)}
            reply["cards"] = [{**c, **copy.deepcopy(own[str(c.get("id"))])} if isinstance(c, dict) and str(c.get("id")) in own
                              else c for c in listed] + [copy.deepcopy(c) for k, c in sorted(own.items(), key=lambda x: int(x[0]))
                                                        if k not in ids]
        cards = state.setdefault("chaos_cards", {})
        for c in reply.get("cards") or []:
            if isinstance(c, dict) and "id" in c:
                cards[str(c["id"])] = c
        if key == "spot_reward/get" and state.get("chaos_equipments") is not None:
            reply["equipments"] = copy.deepcopy(state["chaos_equipments"])

    def _new_eq(self, state, template, char, res):
        e = copy.deepcopy(template) if isinstance(template, dict) else {"active": True, "star_grade": 1}
        state["chaos_eq_id"] = n = int(state.get("chaos_eq_id") or 90000) + 1
        e.update(id=n, char_id=char, res_id=res, slot_type=self.eq_slot.get(res, e.get("slot_type")))
        return e

    @staticmethod
    def _wear(state, e):
        """Put e on its combatant, replacing what that combatant had in the same slot."""
        own = [x for x in state.get("chaos_equipments") or []
               if not (x.get("char_id") == e.get("char_id") and x.get("slot_type") == e.get("slot_type"))]
        state["chaos_equipments"] = own + [copy.deepcopy(e)]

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
            if not slots:   # not recorded: the live reply carries the credits after the discard
                reply["ingame_currency"] = 0
                slots = [reply]
        elif key == "nonbattle/discard":   # a waiting equipment pick turned into credits (not recorded live)
            gain = state.pop("chaos_nb_discard", 0)
            if not slots:
                reply["ingame_currency"] = 0
                slots = [reply]
        elif key == "encounter/select_option":
            # the option's own credits, from get_options; the recorded replies that follow belong to
            # the recording's choice and history, so their credit changes don't apply
            state["chaos_option_borrowed"] = True
            sid = (params.get("info") or {}).get("select_id")
            # paid out by the next encounter step, as the live server shows it (play_reward still shows
            # the credits before it)
            state["chaos_option_gain"] = sum(int(x.get("value") or 0) for x in self._option(state, sid)
                                             if x.get("type") == "CREDIT_VALUE")
        if key in ("stage/enter_spot", "encounter/exit_encounter"):
            state["chaos_option_borrowed"] = False
        # choices that change credits by rules not modelled yet (an equipment pick selling the one it
        # replaces, a training's cost): the recorded change, when this choice was recorded
        equip = self._equipment(key, params, reply, state, exact)
        if equip:
            gain = (gain or 0) + equip
        credits = state.get("chaos_credits")
        if credits is None:   # the run's first reply that carries credits
            credits = recorded
            if credits is None:
                return
        else:
            credits = max(0, credits + (gain or 0))
        # effects that change credits on the way (e.g. a fate bonus when entering a spot) carry the
        # recorded before/after values: apply their change to the run's credits
        for d in slots:   # the value before the reply's own effects, as the server sends it
            d["ingame_currency"] = credits
        done = {}   # the same action can be listed twice (in actions and in the encounter history)
        for act in self._currency_actions(reply):
            aid = act.get("id", id(act))
            own = act.pop("_own", False)   # built for this run's choice (encounters.py)
            if aid not in done:
                change = int(act.get("value") or 0) - int(act.get("from_value") or 0)
                if own:
                    state["chaos_option_gain"] = 0   # paid by this action
                elif state.get("chaos_option_borrowed"):
                    change = 0   # another option's effect
                done[aid] = (credits, max(0, credits + change))
                credits = done[aid][1]
            act["from_value"], act["value"] = done[aid]
        if key.startswith("encounter/") and key not in ("encounter/select_option", "encounter/roll_dice")                 and state.get("chaos_option_gain"):
            credits = max(0, credits + state.pop("chaos_option_gain"))
        state["chaos_credits"] = credits
        amount = ((((reply.get("snapshot") or {}).get("cache") or {}).get("battle_stage_wt") or {})
                  .get("ingame_currency") or {}).get("ingame_currency")
        if isinstance(amount, dict) and "amount" in amount:
            amount["amount"] = credits

    @classmethod
    def _currency_actions(cls, node):
        if isinstance(node, dict):
            if node.get("currency_id") == "ingame_currency" and "from_value" in node and "value" in node:
                yield node
                return
            for k, v in node.items():
                if k != "snapshot":
                    yield from cls._currency_actions(v)
        elif isinstance(node, list):
            for x in node:
                yield from cls._currency_actions(x)

    def apply(self, key: str, params: dict, reply: dict, state: dict, exact: bool = True, same_run: bool = True):
        """exact + same_run: the reply was recorded at this run's map spot for this request."""
        if key == "chaos/enter_embody_chaos_stage":
            state.update(chaos_hp=None, chaos_rec=None, chaos_regist=None, chaos_discard={}, chaos_coins={},
                         chaos_options=[], chaos_credits=None,
                         chaos_eq={}, chaos_eq_offer={}, chaos_cost=0, chaos_rewards={},
                         chaos_pending=[], chaos_resolved=[], chaos_equipments=None, chaos_cards={}, chaos_own_cards={})
        if key == "stage/enter_spot":   # not followed by a recording: the spot is played as itself
            sid = (params.get("info") or {}).get("spot_id")
            cur = state.get("chaos_cur")
            if sid is not None and sid != cur and sid != (state.get("chaos_alias") or {}).get(str(cur)):
                self.spot_alias(sid, state, {})
        self.show_map(key, reply, state)
        self._effects(key, params, reply, state)
        self._card_copy(key, params, reply, state)
        self._latent(key, params, reply, state)
        chars = reply.get("chars")
        if isinstance(chars, list) and chars and all(isinstance(c, dict) and "res_id" in c and "status" in c for c in chars):
            state["chaos_chars"] = copy.deepcopy(chars)   # the team, for picks like a combatant's Epiphany
        if key.startswith("encounter/") or key == "stage/enter_spot":
            self.enc.apply(key, params, reply, state, self)
        self.enc.spark_pick(key, params, reply, state)
        self._deck(key, reply, state)
        self._gear(key, params, reply, state, exact)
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
            state["chaos_max"] = state["chaos_rec_max"] = info["S_HP"]
            state["chaos_break"] = 0
            state["chaos_gear_hp"] = 0
            state["chaos_base"] = info.get("S_HP_INIT") or info["S_HP"]
        else:
            cur_max = self.recorded_max(key, reply)
            if cur_max and exact and same_run:
                # the recording's change (a mental break, its equipment), on top of the run's own
                # changes (an option raising max HP): a recorded value alone would undo those
                # only a mental break (max HP down) and its recovery: a rise past that came from the
                # recording's own equipment
                prev = state.get("chaos_rec_max")
                if prev is None or not state.get("chaos_max"):
                    state["chaos_max"] = cur_max
                elif cur_max < prev:
                    state["chaos_max"] = max(1, state["chaos_max"] - (prev - cur_max))
                    state["chaos_break"] = int(state.get("chaos_break") or 0) + prev - cur_max
                elif cur_max > prev and state.get("chaos_break"):
                    back = min(cur_max - prev, state["chaos_break"])
                    state["chaos_max"] += back
                    state["chaos_break"] -= back
                state["chaos_rec_max"] = cur_max
        if state.get("chaos_hp") is None:   # a new run, or a run continued after a server restart
            if "S_CURRENT_HP" in info:
                state["chaos_hp"] = info["S_CURRENT_HP"]
            else:
                return
        # the run's own accessories add health (equipping one raises current HP too)
        # (recorded: a Legendary 1-star ring +22, the table's value; a Rare one +20). Equipped from an
        # encounter it raises current HP too; from a battle reward it didn't (recorded 52 stayed 52).
        gear_hp = sum(round(self.acc_hp.get(int(e.get("star_grade") or 1), 0)
                            * (0.9 if self.eq_rarity.get(e.get("res_id")) == "RARITY_RARE" else 1))
                      for e in state.get("chaos_equipments") or [] if isinstance(e, dict) and e.get("slot_type") == 3)
        if state.get("chaos_max") and gear_hp != int(state.get("chaos_gear_hp") or 0):
            diff = gear_hp - int(state.get("chaos_gear_hp") or 0)
            state["chaos_max"] = max(1, state["chaos_max"] + diff)
            if key != "spot_reward/select":
                state["chaos_hp"] = max(1, state["chaos_hp"] + max(diff, 0))
        state["chaos_gear_hp"] = gear_hp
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
            if "S_HP" in ci:
                ci["S_HP"] = top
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
        elif key == "encounter/select_option":   # the option's own HP effects, from get_options
            state["chaos_opt_max"] = top
            for x in self._option(state, (params.get("info") or {}).get("select_id")):
                v = int(x.get("value") or 0)
                if x.get("type") == "MAX_HP_PCT":
                    grow = round(top * v / 100)
                    top = state["chaos_max"] = top + grow
                    hp = hp + max(grow, 0)
                elif x.get("type") == "HP_PCT":
                    hp = max(1, min(top, hp + round(top * v / 100)))   # % of max HP (recorded 402 -> 360 of 420)
            state["chaos_rec"] = None
        elif exact and same_run and recorded is not None and prev_rec is not None and recorded != prev_rec:
            hp = max(1, min(top, hp + recorded - prev_rec))   # e.g. a reward that heals
        res = reply.get("result") if isinstance(reply.get("result"), dict) else {}
        for a in (reply.get("actions") or []) + (res.get("actions") or []):
            if isinstance(a, dict) and a.get("type") in ("MAX_HP_UP", "DAMAGE") and "hp" in a:
                a.update(hp=hp, max_hp=top)
                if "prev_max_hp" in a:
                    a["prev_max_hp"] = state.get("chaos_opt_max") or top
        state["chaos_hp"] = hp
        self._show(reply, hp, {"S_HP": top, "S_HP_INIT": state.get("chaos_base") or top,
                               "S_HP_REGIST": state.get("chaos_regist")})

    @staticmethod
    def quick_battle(reply):
        """
        Opt-in quick battles: the enemies start at 1 HP (one hit ends the fight), and enemies that
        appear later (summons, waves) get 1% of their stats.
        """
        cache = (reply.get("snapshot") or {}).get("cache") or {}
        wt, st = cache.get("battle_wt") or {}, cache.get("battle_stage_wt") or {}
        init = cache.get("battle_init_wt") or {}
        if "monster_stat_pct" in init:
            init["monster_stat_pct"] = 1
        step = wt.get("battle_step_mode")
        if isinstance(step, dict):
            for k in ("battle_ids", "pss"):
                if isinstance(step.get(k), list):
                    step[k] = step[k][:1]
            step["cur"] = 0
        if isinstance(st.get("step_mode_stage"), dict):
            st["step_mode_stage"]["stage_count"] = 1
        for m in wt.get("monsters") or []:
            info = ((m or {}).get("status") or {}).get("info") or {}
            for k in ("S_HP", "S_HP_REGIST", "S_CURRENT_HP"):
                if k in info:
                    info[k] = 1
        for block in wt.get("action_blocks") or []:   # the HP bars: monsters_hp {unit id: [current, max]}
            for a in (block or {}).get("actions") or []:
                if isinstance(a, dict) and isinstance(a.get("monsters_hp"), dict):
                    a["monsters_hp"] = {u: [1, 1] for u in a["monsters_hp"]}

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
