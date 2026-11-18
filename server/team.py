"""
Team members in a battle_start snapshot.

The snapshot holds each team member as a set of linked records. Member slot s (char id s):
  - battle_stage_wt.chars[s-1], battle_wt.chars[s-1] (stats), spark.spark_cards[s], ep_skill_deck
  - cards with char_id s (cardMap, stage `all`, deck lists, the deck-setting action's card_map),
    including the Ego skill card
  - equipment (relics) with char_id s: stage equipments, relicMap, relicActionMap, relicStackMap
  - status effects (csMap) with char_id s: equipment effects and effects set up by its cards
  - skills of those cards and status effects (skillMap), the triggers they own (stackMap via
    stack_trigger / stackParentMap) with their conditions (condMap), registered in timingMap and
    eventMaps
  - triggers named after the member's cards (userStackMap res -> stack) that only teams with
    this member have; found by comparing the captured snapshots
  - its supporter (stage supporters[s-1], init sups[s-1]): a unit with its own card and passives
Cards, units and relics share one id space; skills, triggers (stacks), conditions and status
effects each have their own counter (skill_id, stack_id, cond_id, cs_id).

A member is replaced by lifting the member (and its supporter) out of a recorded snapshot that has
it: its records are copied with fresh ids, and the slot's old records are removed. The new
member's cards take over the old member's card ids one for one, so the shuffled deck, the opening
hand and the actions that list them stay valid; extra cards go to the bottom of the deck, and a
removed card in the hand is replaced by the top card of the deck. Team totals (player HP = sum of
member HP, ATK/DEF = average) follow the new members.
"""

import copy
import re

ENTITY_FIELDS = ("char_id", "caster_id", "owner_id", "action_char_id", "stat_source", "action_target_id",
                 "card_id", "linked_char_id", "source_id")
STATE_FIELDS = ("card_place", "known", "dim", "available", "by_turn_draw", "outline")


def _cache(reply):
    c = reply["snapshot"]["cache"]
    return c["battle_stage_wt"], c["battle_wt"], c["battle_init_wt"]


def members(reply) -> list:
    st = reply.get("snapshot", {}).get("cache", {}).get("battle_stage_wt", {})
    return [c.get("res_id") for c in st.get("chars") or [] if isinstance(c, dict)]


class Bundle:
    """The records of one member slot (and its supporter) in a snapshot, by id."""

    def __init__(self, reply, slot: int, owned_stack_res: set):
        st, wt, init = _cache(reply)
        self.slot = slot
        self.res_id = st["chars"][slot - 1]["res_id"]
        sups = st.get("supporters") or []
        self.sup = sups[slot - 1] if slot - 1 < len(sups) else None
        self.sup_unit = self.sup["id"] if self.sup else None
        owners = {slot} | ({self.sup_unit} if self.sup_unit else set())
        cards = wt.get("cardMap") or {}
        self.cards = sorted(int(k) for k, c in cards.items() if c.get("char_id") in owners)
        self.relics = sorted(int(k) for k, r in (wt.get("relicMap") or {}).items() if r.get("char_id") == slot)
        ents = set(self.cards) | set(self.relics) | owners
        cs_map = wt.get("csMap") or {}
        self.cs = sorted(int(k) for k, v in cs_map.items()
                         if v.get("char_id") in owners or v.get("caster_id") in ents
                         or (self.sup and str(v.get("from_tactic_passive", "")).startswith(f"{self.sup['res_id']}_")))
        skills = wt.get("skillMap") or {}
        own = {("CARD", c) for c in self.cards} | {("CS", c) for c in self.cs}
        self.skills = set()
        changed = True
        while changed:   # skills of the cards and effects, and skills of those skills
            changed = False
            for k, s in skills.items():
                p = s.get("parent") or {}
                if int(k) not in self.skills and ((p.get("type"), p.get("id")) in own
                                                  or (p.get("type") == "SKILL" and p.get("id") in self.skills)):
                    self.skills.add(int(k))
                    changed = True
        for k in (wt.get("relicActionMap") or {}):
            if (wt["relicActionMap"][k]) in self.relics:
                self.skills.add(int(k))
        stacks = {int(skills[str(s)]["stack_trigger"]) for s in self.skills
                  if str(s) in skills and skills[str(s)].get("stack_trigger") is not None}
        stacks |= {int(k) for k, v in (wt.get("stackParentMap") or {}).items()
                   if any(e.get("from") == "SKILL" and e.get("parent_id") in self.skills for e in v)}
        stacks |= {int(k) for k, r in (wt.get("relicStackMap") or {}).items() if r in self.relics}
        self.named = {res: sid for res, sid in (wt.get("userStackMap") or {}).items() if res in owned_stack_res}
        stacks |= set(self.named.values())
        # a Chaos battle mid-run can still list triggers that were used up: keep only existing ones
        stacks = {x for x in stacks if str(x) in (wt.get("stackMap") or {})}
        self.stacks = stacks
        self.conds = {int(k) for k, v in (wt.get("condMap") or {}).items() if v.get("stack_id") in stacks}
        self.passives = [p for kind in (st.get("passives") or {}).values() for p in kind
                         if self.sup_unit and p.get("linked_char_id") == self.sup_unit]


class TeamSwap:
    def __init__(self, snapshots: list):
        """snapshots: captured battle_start replies (oldest first) to take members from."""
        self.snapshots = [s for s in snapshots if members(s)]
        self.owned = self._stack_owners()

    def _stack_owners(self) -> dict:
        """
        Named triggers (userStackMap) that belong to one member: present in every snapshot with that
        member and only in snapshots with it. res -> member res_id.
        """
        seen = []
        for s in self.snapshots:
            _, wt, _ = _cache(s)
            seen.append((set(members(s)), set((wt.get("userStackMap") or {}).keys())))
        out = {}
        everywhere = set.intersection(*(names for _, names in seen)) if seen else set()
        for res in set().union(*(names for _, names in seen)) - everywhere:
            teams = [team for team, names in seen if res in names]
            for m in set.intersection(*teams):
                if all(res in names for team, names in seen if m in team):
                    out.setdefault(res, set()).add(m)
        return out

    def owned_by(self, res_id) -> set:
        return {r for r, ms in self.owned.items() if res_id in ms}

    def donor(self, res_id):
        """(snapshot, slot) of the newest captured snapshot with this member."""
        for s in reversed(self.snapshots):
            team = members(s)
            if res_id in team:
                return s, team.index(res_id) + 1
        return None, None

    def apply(self, reply: dict, team: list) -> list:
        """Make the snapshot's team `team` (combatant res_ids in slot order). Returns notes."""
        cur = members(reply)
        if not cur or len(team) != len(cur) or cur == list(team):
            return []
        notes = []
        pristine = copy.deepcopy(reply)
        for i, want in enumerate(team):
            if cur[i] == want:
                continue
            if want in cur:   # moved within the team
                donor, dslot = pristine, cur.index(want) + 1
            else:
                donor, dslot = self.donor(want)
            if donor is None:
                notes.append(f"slot {i + 1}: no recorded battle with {want}; kept {cur[i]}")
                continue
            self._replace(reply, i + 1, donor, dslot)
            notes.append(f"slot {i + 1}: {cur[i]} -> {want}")
        return notes

    # ---- one slot ----------------------------------------------------------------------------
    def _replace(self, reply, ts, donor, ds):
        st, wt, init = _cache(reply)
        dst, dwt, dinit = _cache(donor)
        old_res = st["chars"][ts - 1]["res_id"]
        new_res = dst["chars"][ds - 1]["res_id"]
        remaining = [m for i, m in enumerate(members(reply)) if i != ts - 1]
        keep_named = set().union(*(self.owned_by(m) for m in remaining)) if remaining else set()
        old = Bundle(reply, ts, self.owned_by(old_res) - keep_named)
        new = Bundle(donor, ds, self.owned_by(new_res) - set((wt.get("userStackMap") or {}).keys()))
        old_agg = self._member_stats(st, ts)
        player = wt.get("char", {}).get("id")
        dplayer = dwt.get("char", {}).get("id")

        # ids: cards one for one by order (the Ego card to the Ego card), relics likewise
        def split(bundle, cardmap):
            ego = [c for c in bundle.cards if str(cardmap[str(c)]["res_id"]).endswith("_eps")]
            partner = [c for c in bundle.cards if str(cardmap[str(c)]["res_id"]).startswith("p_")]
            rest = [c for c in bundle.cards if c not in ego and c not in partner]
            return rest, ego, partner

        o_rest, o_ego, o_partner = split(old, wt["cardMap"])
        n_rest, n_ego, n_partner = split(new, dwt["cardMap"])
        next_id = [max([int(k) for k in wt.get("cardMap", {})] + [int(k) for k in wt.get("relicMap", {})]
                       + [wt.get("last_unit_id", 0), st.get("gen_id", 0)]) + 1]

        def fresh():
            next_id[0] += 1
            return next_id[0] - 1

        emap = {ds: ts}
        if new.sup_unit:
            emap[new.sup_unit] = old.sup_unit or (len(st["chars"]) + ts)
        if dplayer is not None and player is not None:
            emap[dplayer] = player
        reused = {}
        for olds, news in ((o_rest, n_rest), (o_ego, n_ego), (o_partner, n_partner), (old.relics, new.relics)):
            for j, n in enumerate(news):
                emap[n] = olds[j] if j < len(olds) else fresh()
                if j < len(olds):
                    reused[olds[j]] = n
        dropped = [c for c in old.cards if c not in reused]
        added = [c for c in new.cards if emap[c] not in reused]

        def counter(name, items):
            m = {}
            for x in sorted(items):
                m[x] = wt.get(name, 0)
                wt[name] = wt.get(name, 0) + 1
            return m

        # remove the old member's records
        self._remove(st, wt, init, old, ts)

        smap = counter("skill_id", new.skills)
        kmap = counter("stack_id", new.stacks)
        cmap = counter("cond_id", new.conds)
        csmap = counter("cs_id", new.cs)
        R = Remap(emap, smap, kmap, cmap, csmap)

        # cards, skills, effects, triggers, conditions, relics
        for c in new.cards:
            card = R.obj(dwt["cardMap"][str(c)])
            nid = emap[c]
            prev = old_cards_state = self._old_state.get(nid)
            if prev is not None:
                for f in STATE_FIELDS:
                    if f in prev:
                        card[f] = prev[f]
                    else:
                        card.pop(f, None)
            elif not str(card["res_id"]).endswith("_eps") and not str(card["res_id"]).startswith("p_"):
                card.update(card_place=1, known=False, available=False)
            wt["cardMap"][str(nid)] = card
        for s in new.skills:
            wt["skillMap"][str(smap[s])] = R.obj(dwt["skillMap"][str(s)])
        for k in new.cs:
            wt.setdefault("csMap", {})[str(csmap[k])] = R.obj(dwt["csMap"][str(k)])
        for k in new.stacks:
            wt["stackMap"][str(kmap[k])] = R.obj(dwt["stackMap"][str(k)])
            if str(k) in (dwt.get("stackParentMap") or {}):
                wt.setdefault("stackParentMap", {})[str(kmap[k])] = R.obj(dwt["stackParentMap"][str(k)])
        for k in new.conds:
            wt["condMap"][str(cmap[k])] = R.obj(dwt["condMap"][str(k)])
        for res, sid in (dwt.get("userStackMap") or {}).items():
            if sid in new.stacks:
                wt.setdefault("userStackMap", {})[res] = kmap[sid]
        _register(wt, dwt, new.stacks, new.conds, kmap, cmap)
        # equipment records carry the team totals of the donor's team: move them to this team's
        n = len(st["chars"])
        shift = {k: self._sum(self._agg(st), k, n) - self._sum(self._agg(dst), k, len(dst["chars"]))
                 for k in ("S_HP", "S_ATK", "S_DEF", "S_DEF_SHIELD")}
        for r in new.relics:
            rec = R.obj(dwt["relicMap"][str(r)])
            self._shift(rec, shift, n)
            wt.setdefault("relicMap", {})[str(emap[r])] = rec
        for e in dst.get("equipments") or []:
            if e.get("id") in new.relics:
                rec = R.obj(e)
                self._shift(rec, shift, n)
                st.setdefault("equipments", []).append(rec)
        for k, r in (dwt.get("relicActionMap") or {}).items():
            if r in new.relics and int(k) in smap:
                wt.setdefault("relicActionMap", {})[str(smap[int(k)])] = emap[r]
        for k, r in (dwt.get("relicStackMap") or {}).items():
            if r in new.relics and int(k) in kmap:
                wt.setdefault("relicStackMap", {})[str(kmap[int(k)])] = emap[r]

        # the member itself, its supporter and passives
        for side, dside in ((st, dst), (wt, dwt)):
            ch = R.obj(dside["chars"][ds - 1])
            ch["id"] = ts
            side["chars"][ts - 1] = ch
        sups = st.setdefault("supporters", [None] * len(st["chars"]))
        dsups = dst.get("supporters") or []
        sups[ts - 1] = R.obj(dsups[ds - 1]) if ds - 1 < len(dsups) and dsups[ds - 1] else None
        isups = init.setdefault("sups", [None] * len(st["chars"]))
        disups = dinit.get("sups") or []
        isups[ts - 1] = R.obj(disups[ds - 1]) if ds - 1 < len(disups) and disups[ds - 1] else None
        for p in new.passives:
            q = R.obj(p)
            st["gen_id"] = st.get("gen_id", 0) + 1
            q["id"] = st["gen_id"]
            kind = next(k for k, v in dst["passives"].items() if p in v)
            st.setdefault("passives", {}).setdefault(kind, []).append(q)
        spark, dspark = st.get("spark") or {}, dst.get("spark") or {}
        for k, v in dspark.items():
            if isinstance(v, list) and len(v) >= ds and isinstance(spark.get(k), list) and len(spark[k]) >= ts:
                spark[k][ts - 1] = copy.deepcopy(v[ds - 1])
        if isinstance(spark.get("spark_cards"), dict):
            spark["spark_cards"][str(ts)] = copy.deepcopy((dspark.get("spark_cards") or {}).get(str(ds), []))
        st["all"] = sorted([e for e in st.get("all") or [] if e.get("char_id") != ts]
                           + [R.obj(e) for e in dst.get("all") or [] if e.get("char_id") == ds],
                           key=lambda e: e["id"])
        wt["ep_skill_deck"] = [e for e in wt.get("ep_skill_deck") or []
                               if e.get("char_id") not in (ts, old.sup_unit)]
        wt["ep_skill_deck"] += [R.obj(e) for e in dwt.get("ep_skill_deck") or []
                                if e.get("char_id") in (ds, new.sup_unit)]
        for dpt in self._dpts(wt):
            stats = dpt.get("char_stats")
            if isinstance(stats, dict) and str(old_res) in stats:
                stats[str(new_res)] = stats.pop(str(old_res))

        # deck lists: dropped cards leave, added cards join the deck
        self._deck(wt, dropped, [emap[c] for c in added if not str(dwt["cardMap"][str(c)]["res_id"]).endswith("_eps")
                                 and not str(dwt["cardMap"][str(c)]["res_id"]).startswith("p_")],
                   [emap[c] for c in added], donor_setting=self._setting(dwt), R=R, new_cards=new.cards)

        # team totals
        new_agg = self._member_stats(st, ts)
        self._totals(st, wt, init, {k: new_agg[k] - old_agg[k] for k in new_agg}, len(st["chars"]))

    _old_state = {}

    def _remove(self, st, wt, init, b: Bundle, ts):
        self._old_state = {c: {f: wt["cardMap"][str(c)].get(f) for f in STATE_FIELDS if f in wt["cardMap"][str(c)]}
                           for c in b.cards}
        cs_res = {wt["csMap"][str(k)]["res_id"] for k in b.cs if str(k) in wt.get("csMap", {})}
        for table, keys in (("cardMap", b.cards), ("skillMap", b.skills), ("csMap", b.cs), ("stackMap", b.stacks),
                            ("stackParentMap", b.stacks), ("condMap", b.conds), ("relicMap", b.relics)):
            for k in keys:
                (wt.get(table) or {}).pop(str(k), None)
        for table, keys in (("relicActionMap", b.skills), ("relicStackMap", b.stacks)):
            for k in keys:
                (wt.get(table) or {}).pop(str(k), None)
        wt["userStackMap"] = {r: s for r, s in (wt.get("userStackMap") or {}).items() if s not in b.stacks}
        for t in list((wt.get("timingMap") or {}).keys()):
            wt["timingMap"][t] = [x for x in wt["timingMap"][t] if x not in b.stacks]
            if not wt["timingMap"][t]:
                del wt["timingMap"][t]
        for group in (wt.get("eventMaps") or {}).values():
            for ev in list(group.keys()):
                val = group[ev]
                if isinstance(val, list):
                    group[ev] = [x for x in val if x not in b.conds]
                    if not group[ev]:
                        del group[ev]
                elif isinstance(val, dict):
                    for sub in list(val.keys()):
                        val[sub] = [x for x in val[sub] if x not in b.conds]
                        if not val[sub]:
                            del val[sub]
                    if not val:
                        del group[ev]
        st["equipments"] = [e for e in st.get("equipments") or [] if e.get("id") not in b.relics]
        for kind in list((st.get("passives") or {}).keys()):
            st["passives"][kind] = [p for p in st["passives"][kind] if p not in b.passives]
            if not st["passives"][kind]:
                del st["passives"][kind]
        for block in wt.get("action_blocks") or []:
            block["actions"] = [a for a in block.get("actions", [])
                                if (a.get("action_cs") or {}).get("cs_res_id") not in cs_res
                                or a.get("source_id") not in set(b.cards) | {ts}]

    @staticmethod
    def _setting(wt):
        for block in wt.get("action_blocks") or []:
            for a in block.get("actions", []):
                if a.get("type") == "action_deck_setting":
                    return a
        return None

    @staticmethod
    def _dpts(wt):
        out = [wt.get("dpt") or {}]
        for block in wt.get("action_blocks") or []:
            for a in block.get("actions", []):
                if isinstance(a.get("dpt_info"), dict):
                    out.append(a["dpt_info"])
        return out

    def _deck(self, wt, dropped, added_deck, added_all, donor_setting, R, new_cards):
        """Keep the deck lists in step: drop removed cards, add new ones, refill the hand."""
        dropped = set(dropped)
        di = wt.setdefault("deck_info", {})
        refill = []
        for k in ("all", "deck", "hand", "discard", "exhaust", "using", "used"):
            if isinstance(di.get(k), list):
                if k == "hand":
                    refill = [c for c in di[k] if c in dropped]
                di[k] = [c for c in di[k] if c not in dropped]
        di.setdefault("all", []).extend(c for c in added_all if c not in di["all"])
        di.setdefault("deck", []).extend(added_deck)
        swaps = {}
        for gone in refill:   # a hand card left: draw the top deck card instead
            if di.get("deck"):
                top = di["deck"].pop(0)
                di["hand"].append(top)
                swaps[gone] = top
                card = wt["cardMap"].get(str(top))
                if card:
                    card.update(card_place=2, known=True, by_turn_draw=True)
                    card.pop("available", None)
        wt["turn_draw_cards"] = [swaps.get(c, c) for c in wt.get("turn_draw_cards") or [] if c not in dropped or c in swaps]
        wt["lead_cards"] = [swaps.get(c, c) for c in wt.get("lead_cards") or [] if c not in dropped or c in swaps]
        for block in wt.get("action_blocks") or []:
            for a in block.get("actions", []):
                if a.get("type") == "action_deck_setting":
                    cm = a.get("card_map") or {}
                    for c in dropped:
                        cm.pop(str(c), None)
                    src = (donor_setting or {}).get("card_map") or {}
                    for c in new_cards:
                        if str(c) in src:
                            cm[str(R.e(c))] = R.obj(src[str(c)])
                    ddi = a.get("deck_info") or {}
                    for k in ("all", "deck"):
                        if isinstance(ddi.get(k), list):
                            ddi[k] = [c for c in ddi[k] if c not in dropped]
                    ddi.setdefault("all", []).extend(c for c in added_all if c not in ddi["all"])
                    ddi.setdefault("deck", []).extend(c for c in added_deck if c not in ddi["deck"])
                    rm = a.get("relic_map")
                    if isinstance(rm, dict):
                        for k in list(rm):
                            if str(k) not in (wt.get("relicMap") or {}):
                                del rm[k]
                        for k, v in (wt.get("relicMap") or {}).items():
                            if k not in rm:
                                rm[k] = {f: copy.deepcopy(x) for f, x in v.items() if f != "cs_ids"}
                act = a.get("action_card")
                if isinstance(act, dict):
                    for k in ("cards", "hand_cards"):
                        if isinstance(act.get(k), list):
                            act[k] = [swaps.get(c, c) for c in act[k] if c not in dropped or c in swaps]
                prop = a.get("action_card_property")
                if isinstance(prop, dict) and prop.get("card") in dropped:
                    if prop["card"] in swaps:
                        prop["card"] = swaps[prop["card"]]

    @staticmethod
    def _agg(st) -> dict:
        return (((st.get("player") or {}).get("status") or {}).get("info") or {})

    @staticmethod
    def _sum(info, k, n):
        """A team total as the members' sum (ATK/DEF are stored as the average)."""
        v = info.get(k, 0)
        return v if k == "S_HP" else round(v * n)

    @staticmethod
    def _shift_info(info, delta, n):
        """Move a team-total record by member-sum differences, recomputing averages exactly."""
        from snapshots import _number
        if not info:
            return
        for k in ("S_HP", "S_HP_INIT", "S_CURRENT_HP", "S_HP_REGIST"):
            if k in info:
                info[k] = _number(info[k] + delta["S_HP"])
        for k in ("S_ATK", "S_DEF", "S_DEF_SHIELD"):
            if k in info:
                info[k] = _number((round(info[k] * n) + delta[k]) / n)

    @classmethod
    def _shift(cls, rec, shift, n):
        cls._shift_info((((rec.get("changed_player_info_without_nonbattle") or {}).get("status") or {}).get("info")),
                        shift, n)

    @staticmethod
    def _member_stats(st, slot) -> dict:
        info = st["chars"][slot - 1]["status"]["info"]
        return {"S_HP": info.get("S_HP", 0), "S_ATK": info.get("S_ATK", 0), "S_DEF": info.get("S_DEF", 0),
                "S_DEF_SHIELD": info.get("S_DEF_SHIELD", 0)}

    @classmethod
    def _totals(cls, st, wt, init, delta, n):
        from snapshots import _number
        aggregates = [st.get("player"), wt.get("char")]
        aggregates += [e.get("changed_player_info_without_nonbattle") for e in st.get("equipments") or [] if isinstance(e, dict)]
        aggregates += [e.get("changed_player_info_without_nonbattle") for e in (wt.get("relicMap") or {}).values() if isinstance(e, dict)]
        setting = TeamSwap._setting(wt)
        if setting and isinstance(setting.get("relic_map"), dict):
            aggregates += [e.get("changed_player_info_without_nonbattle") for e in setting["relic_map"].values()]
        for agg in aggregates:
            cls._shift_info(((agg or {}).get("status") or {}).get("info"), delta, n)
        for k in ("max_hp_init", "init_curhp"):
            if k in init:
                init[k] = _number(init[k] + delta["S_HP"])
        for block in wt.get("action_blocks") or []:
            for a in block.get("actions", []):
                if a.get("type") == "action_deck_setting":
                    for k in ("max_hp", "hp"):
                        if k in a:
                            a[k] = _number(a[k] + delta["S_HP"])


def _register(wt, dwt, stacks, conds, kmap, cmap):
    """Register copied triggers in timingMap and copied conditions in eventMaps, as the donor had them."""
    for t, ids in (dwt.get("timingMap") or {}).items():
        add = [kmap[x] for x in ids if x in stacks]
        if add:
            wt.setdefault("timingMap", {}).setdefault(t, []).extend(add)
    for group, events in (dwt.get("eventMaps") or {}).items():
        tgroup = wt.setdefault("eventMaps", {}).setdefault(group, {})
        for ev, val in events.items():
            if isinstance(val, list):
                add = [cmap[x] for x in val if x in conds]
                if add:
                    tgroup.setdefault(ev, []).extend(add)
            elif isinstance(val, dict):
                for sub, ids in val.items():
                    add = [cmap[x] for x in ids if x in conds]
                    if add:
                        tgroup.setdefault(ev, {}).setdefault(sub, []).extend(add)


def copy_effects(reply, donor, cs_keys, emap) -> list:
    """
    Copy status effects (donor csMap keys) into a snapshot with fresh ids: the effects, the effects
    their skills set up at battle start (skill_added), their skills, the triggers and conditions those
    own (registered in timingMap / eventMaps), and the opening actions that show them (action_cs_new,
    put in the block with the same state). emap maps donor unit ids to this snapshot's. Returns the
    new csMap keys.
    """
    _, wt, _ = _cache(reply)
    _, dwt, _ = _cache(donor)
    dcs, dsk = dwt.get("csMap") or {}, dwt.get("skillMap") or {}
    cs, skills = {int(k) for k in cs_keys}, set()
    changed = True
    while changed:
        changed = False
        for k, v in dsk.items():
            p = v.get("parent") or {}
            if int(k) not in skills and ((p.get("type") == "CS" and p.get("id") in cs)
                                          or (p.get("type") == "SKILL" and p.get("id") in skills)):
                skills.add(int(k))
                changed = True
        for k, v in dcs.items():
            if int(k) not in cs and v.get("skill_added") in skills:
                cs.add(int(k))
                changed = True
    stacks = {int(dsk[str(x)]["stack_trigger"]) for x in skills if dsk[str(x)].get("stack_trigger") is not None}
    stacks |= {int(k) for k, v in (dwt.get("stackParentMap") or {}).items()
               if any(e.get("from") == "SKILL" and e.get("parent_id") in skills for e in v)}
    conds = {int(k) for k, v in (dwt.get("condMap") or {}).items() if v.get("stack_id") in stacks}

    def counter(name, items):
        m = {}
        for x in sorted(items):
            m[x] = wt.get(name, 0)
            wt[name] = wt.get(name, 0) + 1
        return m
    smap, kmap, cmap, csmap = (counter("skill_id", skills), counter("stack_id", stacks),
                               counter("cond_id", conds), counter("cs_id", cs))
    R = Remap(emap, smap, kmap, cmap, csmap)
    for k in cs:
        wt.setdefault("csMap", {})[str(csmap[k])] = R.obj(dcs[str(k)])
    for k in skills:
        wt.setdefault("skillMap", {})[str(smap[k])] = R.obj(dsk[str(k)])
    for k in stacks:
        wt.setdefault("stackMap", {})[str(kmap[k])] = R.obj(dwt["stackMap"][str(k)])
        if str(k) in (dwt.get("stackParentMap") or {}):
            wt.setdefault("stackParentMap", {})[str(kmap[k])] = R.obj(dwt["stackParentMap"][str(k)])
    for k in conds:
        wt.setdefault("condMap", {})[str(cmap[k])] = R.obj(dwt["condMap"][str(k)])
    _register(wt, dwt, stacks, conds, kmap, cmap)
    cs_res = {dcs[str(k)]["res_id"] for k in cs}
    blocks = {b.get("state"): b for b in wt.get("action_blocks") or []}
    for dblock in dwt.get("action_blocks") or []:
        for a in dblock.get("actions", []):
            acs = a.get("action_cs") or {}
            if a.get("type") == "action_cs_new" and acs.get("cs_res_id") in cs_res and acs.get("id") in cs \
                    and dblock.get("state") in blocks:
                b = R.obj(a)
                b["action_cs"]["id"] = csmap[acs["id"]]
                for f in ("char_id", "caster_id", "target_id"):
                    b["action_cs"][f] = R.e(acs.get(f))
                wt["last_action_id"] = wt.get("last_action_id", 0) + 1
                b["id"] = wt["last_action_id"]
                blocks[dblock["state"]].setdefault("actions", []).append(b)
    return [str(csmap[k]) for k in sorted(cs)]


class Remap:
    """Rewrites ids in a record copied from another snapshot."""

    def __init__(self, emap, smap, kmap, cmap, csmap):
        self.emap, self.smap, self.kmap, self.cmap, self.csmap = emap, smap, kmap, cmap, csmap

    def e(self, x):
        return self.emap.get(x, x) if isinstance(x, int) and not isinstance(x, bool) else x

    def obj(self, o):
        o = copy.deepcopy(o)
        self._walk(o)
        return o

    def _walk(self, o):
        if isinstance(o, list):
            for x in o:
                self._walk(x)
            return
        if not isinstance(o, dict):
            return
        sm, km, cm, csm = self.smap, self.kmap, self.cmap, self.csmap
        for k, v in list(o.items()):
            if k in ENTITY_FIELDS or (k == "id" and "res_id" in o and "stack_id" not in o and "cs_id" not in o
                                      and "skill_id" not in o):
                o[k] = self.e(v)
            elif k == "parent" and isinstance(v, dict):
                table = {"CARD": None, "SKILL": sm, "CS": csm}.get(v.get("type"))
                v["id"] = self.e(v.get("id")) if table is None else table.get(v.get("id"), v.get("id"))
            elif k == "parent_id":
                o[k] = sm.get(v, v) if o.get("from") == "SKILL" else self.e(v)
            elif k in ("skill_id", "skill_added"):
                o[k] = sm.get(v, v)
            elif k in ("skill_eff_ids", "skillEffs") and isinstance(v, list):
                o[k] = [sm.get(x, x) for x in v]
            elif k == "passive" and isinstance(v, list) and v and all(isinstance(x, list) for x in v):
                o[k] = [[sm.get(x[0], x[0])] + x[1:] for x in v]
            elif k in ("stack_id", "stack_trigger") or re.fullmatch(r"stack_(value|count)\d+", k):
                o[k] = km.get(v, v)
            elif k == "id" and "stack_id" in o:   # a condition
                o[k] = cm.get(v, v)
            elif k == "cs_id":
                o[k] = csm.get(v, v)
            elif k in ("continueSkill", "cs_ids") and isinstance(v, list):
                o[k] = [csm.get(x, x) for x in v]
            elif k == "continueSkillChar" and isinstance(v, dict):
                o[k] = {str(self.e(int(kk))) if kk.isdigit() else kk: vv for kk, vv in v.items()}
            else:
                self._walk(v)
