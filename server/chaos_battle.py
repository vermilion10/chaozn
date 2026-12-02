import copy
import json
import random
from pathlib import Path

from team import Remap, STATE_FIELDS, _register

DB = Path(__file__).resolve().parent.parent / "data" / "db"


def _names(value) -> list:
    return [x.strip() for x in str(value or "").strip("[]").split(",") if x.strip()]


def _rows(pattern) -> dict:
    out = {}
    for f in sorted(DB.glob(pattern)):
        try:
            rows = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and r.get("id"):
                out.setdefault(r["id"], r)
    return out


def battle_res(card: dict) -> str:
    rs = (card.get("r_spark") or {}).get("res_id") if isinstance(card.get("r_spark"), dict) else None
    return f"{card['res_id']}_{rs.split('_')[0]}" if rs and rs.startswith("rsp") else card["res_id"]


def _cache(reply):
    c = ((reply.get("snapshot") or {}).get("cache") or {})
    return c.get("battle_stage_wt"), c.get("battle_wt"), c.get("battle_init_wt")


def closure(wt, cards=(), relics=()):
    cards, relics = set(cards), set(relics)
    rmap, cs_map, skills_map = wt.get("relicMap") or {}, wt.get("csMap") or {}, wt.get("skillMap") or {}
    cs = {c for r in relics for c in (rmap.get(str(r)) or {}).get("cs_ids") or []}
    cs |= {int(k) for k, v in cs_map.items() if v.get("caster_id") in cards | relics}
    skills = {int(k) for k, r in (wt.get("relicActionMap") or {}).items() if r in relics}
    changed = True
    while changed:
        changed = False
        for k, s in skills_map.items():
            p = s.get("parent") or {}
            own = (p.get("type") == "CARD" and p.get("id") in cards) or (p.get("type") == "CS" and p.get("id") in cs) \
                or (p.get("type") == "SKILL" and p.get("id") in skills)
            if int(k) not in skills and own:
                skills.add(int(k))
                changed = True
        for k, v in cs_map.items():
            if int(k) not in cs and v.get("skill_added") in skills:
                cs.add(int(k))
                changed = True
    stacks = {int(skills_map[str(s)]["stack_trigger"]) for s in skills
              if str(s) in skills_map and skills_map[str(s)].get("stack_trigger") is not None}
    stacks |= {int(k) for k, v in (wt.get("stackParentMap") or {}).items()
               if any(e.get("from") == "SKILL" and e.get("parent_id") in skills for e in v)}
    stacks |= {int(k) for k, r in (wt.get("relicStackMap") or {}).items() if r in relics}
    stacks = {x for x in stacks if str(x) in (wt.get("stackMap") or {})}
    conds = {int(k) for k, v in (wt.get("condMap") or {}).items() if v.get("stack_id") in stacks}
    return {"cs": cs, "skills": skills, "stacks": stacks, "conds": conds}


def _setting(wt):
    for block in wt.get("action_blocks") or []:
        for a in block.get("actions") or []:
            if a.get("type") == "action_deck_setting":
                return a
    return None


class RunBattle:
    def __init__(self, donors):
        self.relics, self.cards = {}, {}
        for d in donors:
            st, wt, _ = _cache(d)
            if not wt:
                continue
            for k, v in (wt.get("relicMap") or {}).items():
                self.relics.setdefault((v.get("res_id"), v.get("star_grade")), (d, int(k)))
                self.relics.setdefault((v.get("res_id"), None), (d, int(k)))
            for k, v in (wt.get("cardMap") or {}).items():
                self.cards.setdefault(v.get("res_id"), (d, int(k)))
        self.card_rows = _rows("card*card.json")
        self.skill_rows = _rows("card*skill_eff.json")
        self.talents = {}
        self.plain = {}
        base_keys = {"res_id", "caster_id", "skill_id", "parent", "action_char_id", "stat_source", "eff_value", "link_cs_ids"}
        for d in donors:
            _, wt, _ = _cache(d)
            for v in ((wt or {}).get("skillMap") or {}).values():
                row = self.skill_rows.get(v.get("res_id"))
                if row and (v.get("parent") or {}).get("type") == "CARD" and set(v) <= base_keys:
                    for f, x in row.items():
                        self.plain.setdefault(f, set()).add(str(x))
            for v in ((wt or {}).get("cardMap") or {}).values():
                names = [n for n in _names((self.card_rows.get(v.get("res_id")) or {}).get("talent")) if n != "TALENT_NONE"]
                if names and len(names) == len(v.get("talents") or []):
                    self.talents.update(zip(names, v["talents"]))

    def can_show(self, res) -> bool:
        if res in self.cards:
            return True
        row = self.card_rows.get(res) or {}
        skills = [self.skill_rows.get(x) for x in _names(row.get("link_skill_eff_id"))]
        talents = [n for n in _names(row.get("talent")) if n != "TALENT_NONE"]
        return bool(skills) and all(x and self._plain(x) for x in skills) and all(n in self.talents for n in talents)

    def _plain(self, row) -> bool:
        return all(str(x) in self.plain.get(f, ()) for f, x in row.items()
                   if f not in ("id", "eff_value", "link_cs_id") and row["id"] not in str(x))

    def _build_card(self, reply, base, res, char, nid):
        st, wt, _ = _cache(reply)
        row = self.card_rows.get(res)
        if not row:
            return None
        skills = [self.skill_rows.get(x) for x in _names(row.get("link_skill_eff_id"))]
        if not skills or not all(x and self._plain(x) for x in skills):
            return None
        talents = [n for n in _names(row.get("talent")) if n != "TALENT_NONE"]
        if any(n not in self.talents for n in talents):
            return None
        donor, did = base
        _, dwt, _ = _cache(donor)
        rec = copy.deepcopy(dwt["cardMap"][str(did)])
        ids = []
        for x in skills:
            sid = wt.get("skill_id", 0)
            wt["skill_id"] = sid + 1
            value = float(x.get("eff_value") or 0)
            skill = {"res_id": x["id"], "caster_id": char, "skill_id": sid, "parent": {"type": "CARD", "id": nid},
                     "action_char_id": char, "stat_source": char, "eff_value": int(value) if value.is_integer() else value}
            if _names(x.get("link_cs_id")):
                skill["link_cs_ids"] = _names(x.get("link_cs_id"))
            wt.setdefault("skillMap", {})[str(sid)] = skill
            ids.append(sid)
        rec.update(id=nid, res_id=res, char_id=char, caster_id=char, skill_eff_ids=ids,
                   cost=int(row.get("cost") or rec.get("cost") or 0), card_r_spark_changed=True)
        rec["cost_result"] = rec["cost"]
        rec.pop("r_spark_candis", None)
        if talents:
            rec["talents"] = [self.talents[n] for n in talents]
        else:
            rec.pop("talents", None)
        return rec

    def apply(self, reply, state) -> list:
        st, wt, init = _cache(reply)
        if not wt or not st:
            return []
        notes = []
        run_eq = state.get("chaos_equipments")
        if run_eq is not None:
            notes += self._equipment(reply, run_eq)
        own = state.get("chaos_own_cards") or {}
        if own:
            notes += self._cards(reply, own)
        setting = _setting(wt)
        if setting and isinstance(setting.get("relic_map"), dict):
            setting["relic_map"] = {k: {f: copy.deepcopy(x) for f, x in v.items() if f != "cs_ids"}
                                    for k, v in (wt.get("relicMap") or {}).items()}
        return notes

    def _ids(self, st, wt):
        used = {int(k) for k in (wt.get("cardMap") or {})} | {int(k) for k in (wt.get("relicMap") or {})}
        for group in (wt.get("chars"), wt.get("monsters"), wt.get("retired_monsters"), st.get("supporters"), [wt.get("char")]):
            for u in group or []:
                if isinstance(u, dict) and isinstance(u.get("id"), int):
                    used.add(u["id"])
        return used

    def _fresh(self, st, wt):
        used = self._ids(st, wt)
        n = max(used | {int(wt.get("last_unit_id") or 0), int(st.get("gen_id") or 0)}) + 1
        while n in used:
            n += 1
        return n

    def _remove(self, reply, cards=(), relics=()):
        st, wt, _ = _cache(reply)
        b = closure(wt, cards, relics)
        cs_res = {wt["csMap"][str(k)].get("res_id") for k in b["cs"] if str(k) in (wt.get("csMap") or {})}
        for table, keys in (("cardMap", cards), ("relicMap", relics), ("skillMap", b["skills"]), ("csMap", b["cs"]),
                            ("stackMap", b["stacks"]), ("stackParentMap", b["stacks"]), ("condMap", b["conds"]),
                            ("relicActionMap", b["skills"]), ("relicStackMap", b["stacks"])):
            for k in keys:
                (wt.get(table) or {}).pop(str(k), None)
        wt["userStackMap"] = {r: s for r, s in (wt.get("userStackMap") or {}).items() if s not in b["stacks"]}
        for t in list((wt.get("timingMap") or {}).keys()):
            wt["timingMap"][t] = [x for x in wt["timingMap"][t] if x not in b["stacks"]]
            if not wt["timingMap"][t]:
                del wt["timingMap"][t]
        for group in (wt.get("eventMaps") or {}).values():
            for ev in list(group.keys()):
                val = group[ev]
                if isinstance(val, list):
                    group[ev] = [x for x in val if x not in b["conds"]]
                    if not group[ev]:
                        del group[ev]
                elif isinstance(val, dict):
                    for sub in list(val.keys()):
                        val[sub] = [x for x in val[sub] if x not in b["conds"]]
                        if not val[sub]:
                            del val[sub]
                    if not val:
                        del group[ev]
        for block in wt.get("action_blocks") or []:
            block["actions"] = [a for a in block.get("actions") or []
                                if not ((a.get("action_cs") or {}).get("id") in b["cs"]
                                        and (a.get("action_cs") or {}).get("cs_res_id") in cs_res)]
        st["equipments"] = [e for e in st.get("equipments") or [] if e.get("id") not in set(relics)]

    def _copy(self, reply, donor, did, nid, target_char, kind):
        st, wt, _ = _cache(reply)
        dst, dwt, _ = _cache(donor)
        rec = (dwt["relicMap"] if kind == "relic" else dwt["cardMap"])[str(did)]
        b = closure(dwt, cards=[did] if kind == "card" else (), relics=[did] if kind == "relic" else ())
        emap = {did: nid, rec.get("char_id"): target_char}
        if isinstance(dwt.get("char"), dict) and isinstance(wt.get("char"), dict):
            emap[dwt["char"].get("id")] = wt["char"].get("id")

        def counter(name, items):
            m = {}
            for x in sorted(items):
                m[x] = wt.get(name, 0)
                wt[name] = wt.get(name, 0) + 1
            return m
        smap, kmap = counter("skill_id", b["skills"]), counter("stack_id", b["stacks"])
        cmap, csmap = counter("cond_id", b["conds"]), counter("cs_id", b["cs"])
        R = Remap(emap, smap, kmap, cmap, csmap)
        for k in b["skills"]:
            wt.setdefault("skillMap", {})[str(smap[k])] = R.obj(dwt["skillMap"][str(k)])
        for k in b["cs"]:
            wt.setdefault("csMap", {})[str(csmap[k])] = R.obj(dwt["csMap"][str(k)])
        for k in b["stacks"]:
            wt.setdefault("stackMap", {})[str(kmap[k])] = R.obj(dwt["stackMap"][str(k)])
            if str(k) in (dwt.get("stackParentMap") or {}):
                wt.setdefault("stackParentMap", {})[str(kmap[k])] = R.obj(dwt["stackParentMap"][str(k)])
        for k in b["conds"]:
            wt.setdefault("condMap", {})[str(cmap[k])] = R.obj(dwt["condMap"][str(k)])
        _register(wt, dwt, b["stacks"], b["conds"], kmap, cmap)
        for k, r in (dwt.get("relicActionMap") or {}).items():
            if r == did and int(k) in smap:
                wt.setdefault("relicActionMap", {})[str(smap[int(k)])] = nid
        for k, r in (dwt.get("relicStackMap") or {}).items():
            if r == did and int(k) in kmap:
                wt.setdefault("relicStackMap", {})[str(kmap[int(k)])] = nid
        blocks = {blk.get("state"): blk for blk in wt.get("action_blocks") or []}
        for dblock in dwt.get("action_blocks") or []:
            for a in dblock.get("actions") or []:
                acs = a.get("action_cs") or {}
                if a.get("type") == "action_cs_new" and acs.get("id") in b["cs"] and dblock.get("state") in blocks:
                    x = R.obj(a)
                    x["action_cs"]["id"] = csmap[acs["id"]]
                    wt["last_action_id"] = wt.get("last_action_id", 0) + 1
                    x["id"] = wt["last_action_id"]
                    blocks[dblock["state"]].setdefault("actions", []).append(x)
        out = R.obj(rec)
        out["id"], out["char_id"] = nid, target_char
        if "caster_id" in out:
            out["caster_id"] = target_char
        return out, R

    def _equipment(self, reply, run_eq) -> list:
        st, wt, _ = _cache(reply)
        notes = []
        want = {}
        for e in run_eq:
            if isinstance(e, dict) and e.get("res_id"):
                want[(e.get("char_id"), e.get("slot_type"))] = e
        have = {}
        for k, v in list((wt.get("relicMap") or {}).items()):
            w = want.get((v.get("char_id"), v.get("slot_type")))
            if w and w.get("res_id") == v.get("res_id") and (v.get("char_id"), v.get("slot_type")) not in have:
                have[(v.get("char_id"), v.get("slot_type"))] = int(k)
            else:
                self._remove(reply, relics=[int(k)])
        player = copy.deepcopy(st.get("player")) if isinstance(st.get("player"), dict) else None
        for slot, e in sorted(want.items(), key=lambda x: str(x[0])):
            if slot in have:
                continue
            nid = self._fresh(st, wt)
            donor = self.relics.get((e["res_id"], e.get("star_grade"))) or self.relics.get((e["res_id"], None))
            if donor:
                rec, _ = self._copy(reply, donor[0], donor[1], nid, e.get("char_id"), "relic")
            else:
                rec = {"id": nid, "char_id": e.get("char_id"), "res_id": e["res_id"], "active": True,
                       "star_grade": e.get("star_grade", 1), "slot_type": e.get("slot_type"), "cs_ids": []}
                notes.append(f"{e['res_id']}: no recorded battle has it, shown without its effect")
            rec["star_grade"] = e.get("star_grade", rec.get("star_grade"))
            if player is not None:
                rec["changed_player_info_without_nonbattle"] = copy.deepcopy(player)
            wt.setdefault("relicMap", {})[str(nid)] = rec
            st.setdefault("equipments", []).append({f: copy.deepcopy(x) for f, x in rec.items() if f != "cs_ids"})
            notes.append(f"{e['res_id']} on combatant {e.get('char_id')}")
        return notes

    def _cards(self, reply, own) -> list:
        st, wt, _ = _cache(reply)
        notes = []
        cmap = wt.setdefault("cardMap", {})
        di = wt.setdefault("deck_info", {})
        setting = _setting(wt)
        sdi = (setting or {}).get("deck_info") if setting else None
        rng = random.Random(len(cmap))
        for key in sorted(own, key=lambda x: int(x)):
            c = own[key]
            if not c.get("res_id"):
                continue
            res = battle_res(c)
            cid = int(c.get("id", key))
            cur = cmap.get(str(cid))
            if cur and cur.get("res_id") == res:
                continue
            donor = self.cards.get(res)
            base = self.cards.get(c["res_id"])
            if not donor and not base:
                notes.append(f"{res}: no recorded battle has it, not in this battle")
                continue
            state_fields = None
            if cur:
                state_fields = {f: cur[f] for f in STATE_FIELDS if f in cur}
                self._remove(reply, cards=[cid])
                st["all"] = [x for x in st.get("all") or [] if x.get("id") != cid]
                nid = cid
            else:
                nid = cid if cid not in self._ids(st, wt) else self._fresh(st, wt)
            built = None if donor else self._build_card(reply, base, res, c.get("char_id"), nid)
            if built:
                rec, R = built, Remap({base[1]: nid, base[0]["snapshot"]["cache"]["battle_wt"]["cardMap"][str(base[1])].get("char_id"): c.get("char_id")}, {}, {}, {}, {})
                donor = base
            else:
                if not donor:
                    donor = base
                    notes.append(f"{res}: built as {c['res_id']} (its upgrade has triggers or no table row)")
                rec, R = self._copy(reply, donor[0], donor[1], nid, c.get("char_id"), "card")
            for f in STATE_FIELDS:
                rec.pop(f, None)
            rec.update(state_fields if state_fields is not None else {"card_place": 1, "known": False, "available": False})
            if isinstance(c.get("r_spark"), dict):
                rec["r_spark"] = copy.deepcopy(c["r_spark"])
                if not c["r_spark"].get("res_id", "").startswith("rsp"):
                    notes.append(f"{res}: upgrade {c['r_spark'].get('res_id')} marked, its added effect not built")
            cmap[str(nid)] = rec
            dst, dwt, _ = _cache(donor[0])
            entry = next((R.obj(x) for x in dst.get("all") or [] if x.get("id") == donor[1]), None) \
                or {"id": nid, "res_id": rec["res_id"], "char_id": c.get("char_id")}
            entry.update(id=nid, char_id=c.get("char_id"))
            st["all"] = sorted((st.get("all") or []) + [entry], key=lambda x: x["id"])
            dset = _setting(dwt)
            if setting and isinstance(setting.get("card_map"), dict):
                src = ((dset or {}).get("card_map") or {}).get(str(donor[1]))
                if src:
                    setting["card_map"][str(nid)] = dict(R.obj(src), id=nid)
            if state_fields is None:
                for lists in (di, sdi):
                    if not isinstance(lists, dict):
                        continue
                    if nid not in lists.setdefault("all", []):
                        lists["all"].append(nid)
                    deck = lists.setdefault("deck", [])
                    if nid not in deck:
                        deck.insert(rng.randint(0, len(deck)), nid)
            notes.append(f"card {rec['res_id']} ({nid}) for combatant {c.get('char_id')}" + (" from the tables" if built else ""))
        return notes


def integrity(reply) -> list:
    st, wt, _ = _cache(reply)
    if not wt:
        return []
    out = []
    cards, relics = wt.get("cardMap") or {}, wt.get("relicMap") or {}
    skills, css = wt.get("skillMap") or {}, wt.get("csMap") or {}
    stacks, conds = wt.get("stackMap") or {}, wt.get("condMap") or {}
    for k, v in relics.items():
        out += [f"relic {k} effect {c} missing" for c in v.get("cs_ids") or [] if str(c) not in css]
    for k, v in cards.items():
        out += [f"card {k} skill {s} missing" for s in v.get("skill_eff_ids") or [] if str(s) not in skills]
    for k, v in skills.items():
        p = v.get("parent") or {}
        table = {"CARD": cards, "CS": css, "SKILL": skills}.get(p.get("type"))
        if table is not None and p.get("type") != "CARD" and str(p.get("id")) not in table:
            out.append(f"skill {k} parent {p.get('type')} {p.get('id')} missing")
        if v.get("stack_trigger") is not None and str(v["stack_trigger"]) not in stacks:
            out.append(f"skill {k} trigger {v['stack_trigger']} missing")
    for k, v in conds.items():
        if str(v.get("stack_id")) not in stacks:
            out.append(f"condition {k} trigger {v.get('stack_id')} missing")
    for t, ids in (wt.get("timingMap") or {}).items():
        out += [f"timing {t} trigger {x} missing" for x in ids if str(x) not in stacks]
    for group in (wt.get("eventMaps") or {}).values():
        for ev, val in group.items():
            ids = val if isinstance(val, list) else [x for sub in val.values() for x in sub] if isinstance(val, dict) else []
            out += [f"event {ev} condition {x} missing" for x in ids if str(x) not in conds]
    di = wt.get("deck_info") or {}
    for name in ("all", "deck", "hand", "discard", "exhaust"):
        out += [f"deck {name} card {c} missing" for c in di.get(name) or [] if str(c) not in cards]
    out += [f"stage card {x.get('id')} missing" for x in (st or {}).get("all") or [] if str(x.get("id")) not in cards]
    out += [f"stage equipment {e.get('id')} missing" for e in (st or {}).get("equipments") or [] if str(e.get("id")) not in relics]
    if set(cards) & set(relics):
        out.append(f"ids used by a card and an equipment: {sorted(set(cards) & set(relics))}")
    for name, table in (("skill_id", skills), ("stack_id", stacks), ("cond_id", conds), ("cs_id", css)):
        if table and int(wt.get(name) or 0) <= max(int(k) for k in table):
            out.append(f"{name} counter {wt.get(name)} not past {max(int(k) for k in table)}")
    return out
