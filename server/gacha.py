"""
Gacha computed from the tables (gacha_list, gacha_pool, gacha_pity, gacha_type, constant_meta).

Rates, per pull out of 100,000 (gacha/get_rate shows the same numbers):
  SSR    ssr_pool_pct; when the banner has an SSR rate-up pool, ssr_rate_up_pct (of 100,000) of it
         goes to the rate-up pool
  SR     sr_pool_pct + sr_combatant_pool_pct + sr_supporter_pool_pct; with SR rate-up pools,
         sr_rate_up_pct of it goes to them, the rest is split by the three pcts
  R      r_pool_pct
Pity (one counter set per gacha_pity row, shared by every banner that links it):
  pity_ssr_count  pulls since the last SSR. The ssr_pity_max_time-th pull is an SSR; past
                  ssr_pity_increase_prob_time each pull adds ssr_pity_increase_prob_pct to the SSR rate.
  pity_sr_count   pulls since the last SR or better. The sr_pity_max_time-th is at least SR.
  pity_*_cycle    1 after losing a rate-up 50/50: the next pull of that grade is the rate-up one.
  mileage         total pulls.
Free pulls (event_free_gacha): day_gacha_count (10) more are issued each server day, up to
issued_max_day x day_gacha_count in total; a 10-pull on a banner sharing the event's gacha_pity is
free while issued_count - gacha_count covers it. Counters travel in reset_resp.gacha_free_entities.
Server day: (unix time - 20 h) // 86400 - 19357 (matches every captured day_id).
Duplicates (constant_meta gacha_char_dup_*): R -> 20 x 2000012, SR -> 4 x 2000011, SSR -> 20 x 2000011.
A pulled supporter is always a new instance; a pulled combatant joins the roster once.
"""

import copy
import json
import random
import time
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "data" / "db"
GRADES = ("ssr", "sr", "r")


def _rows(name: str) -> list:
    data = json.loads((DB / name).read_text(encoding="utf-8"))
    return data if isinstance(data, list) else list(data.values())


def _ok(value) -> bool:
    return value not in (None, "", "none", "-1")


class GachaTables:
    def __init__(self):
        self.list = {r["id"]: r for r in _rows("gacha_list@gacha_list.json")}
        self.pity = {r["id"]: r for r in _rows("gacha_pity@gacha_pity.json")}
        self.type = {r["id"]: r for r in _rows("gacha_type@gacha_type.json")}
        self.pool = {r["id"]: r for r in _rows("gacha_pool@gacha_pool.json")}
        self.group = {}
        for r in self.pool.values():
            self.group.setdefault(r["group"], []).append(r["id"])
        self.const = {r["id"]: r["value"] for r in _rows("constant_metagame@constant_meta.json")}
        self.free = {r["id"]: r for r in _rows("event_free_gacha@event_free_gacha.json")}
        self.rarity = {}
        for name in ("char_base@char_base.json", "partner_base@char_base.json"):
            for r in _rows(name):
                self.rarity[str(r["id"])] = r.get("rarity", "RARITY_R")

    # ---- rates ---------------------------------------------------------------------------------
    def rates(self, gid: str) -> dict:
        """get_rate's {rates, pools, total_rate_info} for a banner."""
        g, p = self.list[gid], self.pity[self.list[gid]["link_gacha_pity_id"]]
        pct = lambda k: max(0, int(float(g.get(k) or 0)))
        grp = lambda k: list(self.group.get(g[k], [])) if _ok(g.get(k)) else []
        ssr_up = [g["ssr_rate_up_link_gacha_pool_id"]] if _ok(g.get("ssr_rate_up_link_gacha_pool_id")) else []
        sr_up = [g[f"sr_rate_up_{i}_link_gacha_pool_id"] for i in (1, 2, 3) if _ok(g.get(f"sr_rate_up_{i}_link_gacha_pool_id"))]
        ssr = pct("ssr_pool_pct")
        ssr_up_ratio = ssr * int(p["ssr_rate_up_pct"]) // 100000 if ssr_up and int(p["ssr_rate_up_pct"]) > 0 else 0
        parts = {"sr": pct("sr_pool_pct"), "sr_combatant": pct("sr_combatant_pool_pct"),
                 "sr_supporter": pct("sr_supporter_pool_pct")}
        sr_total = sum(parts.values())
        sr_up_ratio = sr_total * int(p["sr_rate_up_pct"]) // 100000 if sr_up and int(p["sr_rate_up_pct"]) > 0 else 0
        rest = sr_total - sr_up_ratio
        rates = {"total_ratio": 100000, "ssr_rate_up_success_ratio": ssr_up_ratio, "ssr_ratio": ssr - ssr_up_ratio,
                 "sr_rate_up_success_ratio": sr_up_ratio}
        for k, v in parts.items():
            rates[f"{k}_ratio"] = rest * v // sr_total if sr_total else 0
        rates["r_ratio"] = pct("r_pool_pct")
        # a 100% rate-up leaves no normal SSR pool
        ssr_normal = [] if ssr_up and ssr_up_ratio >= ssr else grp("ssr_pool_link_gacha_pool_group")
        pools = {"ssr_rate_up_success_pool_ids": ssr_up, "ssr_pool_ids": ssr_normal,
                 "sr_rate_up_success_pool_ids": sr_up, "sr_pool_ids": grp("sr_pool_link_gacha_pool_group"),
                 "sr_combatant_pool_ids": grp("sr_combatant_pool_link_gacha_pool_group"),
                 "sr_supporter_pool_ids": grp("sr_supporter_pool_link_gacha_pool_group"),
                 "r_pool_ids": grp("r_pool_link_gacha_pool_group")}
        info = {k: float(g[k]) for k in ("total_ssr_pool_pct", "total_ssr_rate_up_pool_pct", "total_sr_pool_pct",
                                         "total_sr_rate_up_pool_pct", "total_sr_combatant_pool_pct",
                                         "total_sr_supporter_pool_pct", "total_r_pool_pct")}
        return {"rates": rates, "pools": pools, "total_rate_info": info}


class Gacha:
    def __init__(self, account):
        self.t = GachaTables()
        self.account = account
        state = account.data.setdefault("gacha", {})
        state.setdefault("pity", {})
        state.setdefault("select", {})
        state.setdefault("free", {})

    # ---- free pulls ----------------------------------------------------------------------------
    @staticmethod
    def day_id(now=None) -> int:
        return (int(now or time.time()) - 72000) // 86400 - 19357

    def free_entities(self) -> list:
        """The account's free-pull counters, issuing today's pulls first."""
        today = self.day_id()
        out = []
        for res_id, ent in self.account.data["gacha"]["free"].items():
            rule = self.t.free.get(res_id)
            if rule and today > ent.get("last_issued_day_id", today):
                per_day = int(rule["day_gacha_count"])
                cap = int(rule["issued_max_day"]) * per_day
                days = today - ent["last_issued_day_id"]
                ent["issued_count"] = min(cap, ent["issued_count"] + days * per_day)
                ent["last_issued_day_id"] = today
                ent["version"] = ent.get("version", 0) + 1
            out.append(copy.deepcopy(ent))
        return out

    def _take_free(self, gid: str, count: int) -> bool:
        """Use free pulls for this run if the banner's pity group has an event with enough left."""
        self.free_entities()
        pity = self.t.list[gid]["link_gacha_pity_id"]
        for res_id, ent in self.account.data["gacha"]["free"].items():
            rule = self.t.free.get(res_id)
            if rule and rule["link_gacha_pity_id"] == pity and count == int(rule["day_gacha_count"])                     and ent["issued_count"] - ent["gacha_count"] >= count:
                ent["gacha_count"] += count
                ent["version"] = ent.get("version", 0) + 1
                return True
        return False

    # ---- state ---------------------------------------------------------------------------------
    def pity_entity(self, pity_id: str) -> dict:
        ents = self.account.data["gacha"]["pity"]
        if pity_id not in ents:
            now = int(time.time())
            ents[pity_id] = {"user_id": self.account.user_id, "res_id": pity_id, "rate_up_id": "",
                             "pity_ssr_count": 0, "pity_ssr_cycle": 0, "pity_sr_count": 0, "pity_sr_cycle": 0,
                             "gacha_count": 0, "mileage": 0, "mileage_reward_time": 0,
                             "createAt": str(now), "updateAt": str(now), "version": 0}
        return ents[pity_id]

    # ---- drawing -------------------------------------------------------------------------------
    def _grade(self, gid: str, ent: dict, rates: dict) -> str:
        """Roll one pull's grade category, applying the pity counters."""
        p = self.t.pity[self.t.list[gid]["link_gacha_pity_id"]]
        n_ssr, n_sr = ent["pity_ssr_count"] + 1, ent["pity_sr_count"] + 1
        ssr = rates["ssr_ratio"] + rates["ssr_rate_up_success_ratio"]
        soft = int(p["ssr_pity_increase_prob_time"])
        if 0 < soft < n_ssr:
            ssr += (n_ssr - soft) * int(p["ssr_pity_increase_prob_pct"])
        if int(p["ssr_pity_max_time"]) > 0 and n_ssr >= int(p["ssr_pity_max_time"]):
            ssr = 100000
        sr = sum(rates[f"{k}_ratio"] for k in ("sr_rate_up_success", "sr", "sr_combatant", "sr_supporter"))
        roll = random.randrange(100000)
        if roll < ssr:
            return "ssr"
        if roll < ssr + sr or (int(p["sr_pity_max_time"]) > 0 and n_sr >= int(p["sr_pity_max_time"])):
            return "sr"
        return "r"

    def _pick(self, grade: str, ent: dict, rates: dict, pools: dict) -> str:
        """Choose a pool id within a grade (rate-up 50/50 and its cycle guarantee)."""
        if grade == "r":
            return random.choice(pools["r_pool_ids"])
        if grade == "ssr":
            up, normal = pools["ssr_rate_up_success_pool_ids"], pools["ssr_pool_ids"]
            if ent.get("rate_up_id") and ent["rate_up_id"] in normal:   # chosen target (card factor)
                up = [ent["rate_up_id"]]
            if up and (ent["pity_ssr_cycle"] or not normal or
                       random.randrange(rates["ssr_ratio"] + rates["ssr_rate_up_success_ratio"] or 1)
                       < rates["ssr_rate_up_success_ratio"] or (ent.get("rate_up_id") and random.random() < 0.5)):
                ent["pity_ssr_cycle"] = 0
                return random.choice(up)
            if up:
                ent["pity_ssr_cycle"] = 1
            return random.choice(normal)
        up = pools["sr_rate_up_success_pool_ids"]
        weights = [("sr_pool_ids", rates["sr_ratio"]), ("sr_combatant_pool_ids", rates["sr_combatant_ratio"]),
                   ("sr_supporter_pool_ids", rates["sr_supporter_ratio"])]
        weights = [(k, w) for k, w in weights if w > 0 and pools[k]]
        if up and (ent["pity_sr_cycle"] or not weights or
                   random.randrange(rates["sr_rate_up_success_ratio"] + sum(w for _, w in weights))
                   < rates["sr_rate_up_success_ratio"]):
            ent["pity_sr_cycle"] = 0
            return random.choice(up)
        if up:
            ent["pity_sr_cycle"] = 1
        roll = random.randrange(sum(w for _, w in weights))
        for k, w in weights:
            if roll < w:
                return random.choice(pools[k])
            roll -= w
        return random.choice(pools[weights[-1][0]])

    def draw(self, gid: str, count: int, ent: dict) -> list:
        """Pool ids for `count` pulls, updating the pity entity."""
        info = self.t.rates(gid)
        out = []
        for _ in range(count):
            grade = self._grade(gid, ent, info["rates"])
            if grade == "ssr" and not (info["pools"]["ssr_pool_ids"] or info["pools"]["ssr_rate_up_success_pool_ids"]):
                grade = "sr"
            out.append(self._pick(grade, ent, info["rates"], info["pools"]))
            ent["pity_ssr_count"] = 0 if grade == "ssr" else ent["pity_ssr_count"] + 1
            ent["pity_sr_count"] = 0 if grade in ("ssr", "sr") else ent["pity_sr_count"] + 1
            ent["mileage"] += 1
        ent["updateAt"] = str(int(time.time()))
        ent["version"] = ent.get("version", 0) + 1
        return out

    # ---- granting ------------------------------------------------------------------------------
    def _grant(self, pool_ids: list) -> list:
        """Add pulled rewards to the account; returns gacha/run `list` entries."""
        acc = self.account
        roster = acc.data["roster"]
        owned_c = {c["res_id"] for c in roster if "id" not in c}
        owned_s = {c["res_id"] for c in roster if "id" in c}
        next_id = max([c["id"] for c in roster if "id" in c] + [2000000000]) + 1
        now = int(time.time())
        entries = []
        for i, pid in enumerate(pool_ids):
            pool = self.t.pool[pid]
            res_id = int(pool["multiple_link"])
            entry = {"index": i, "res_id": res_id, "is_new": 0, "is_prism": 0}
            rarity = self.t.rarity.get(str(res_id), "RARITY_R")
            grade = {"RARITY_SSR": "ssr", "RARITY_SR": "sr"}.get(rarity, "r")
            dup_item = None
            if pool["gacha_reward_type"] == "GACHA_REWARD_ITEM":
                ent = acc.entity("items", res_id)
                is_new = ent["amount"] == 0
                acc.change("items", res_id, 1)
                if not is_new:
                    dup_item = ("gacha_card_dup_ssr", "gacha_card_dup_ssr_count")
                entry["is_new"] = int(is_new)
            elif res_id >= 20000:   # supporter: always a new instance
                entry["is_new"] = int(res_id not in owned_s)
                sup = {"id": next_id, "user_id": acc.user_id, "res_id": res_id, "exp": 0, "ascend": 0,
                       "limit_break": 0, "partner_id": None, "lock": grade != "r", "version": 0}
                next_id += 1
                roster.append(sup)
                owned_s.add(res_id)
                entry["reward_character"] = {**sup, "user_id": int(acc.user_id or 0)}
                entry["reward_character"].pop("version")
                if not entry["is_new"]:
                    dup_item = (f"gacha_char_dup_{grade}", f"gacha_char_dup_{grade}_count")
            else:                   # combatant
                if res_id in owned_c:
                    comb = next(c for c in roster if c["res_id"] == res_id and "id" not in c)
                    comb["get_count"] = comb.get("get_count", 1) + 1
                    comb["gacha_count"] = comb.get("gacha_count", 0) + 1
                    dup_item = (f"gacha_char_dup_{grade}", f"gacha_char_dup_{grade}_count")
                else:
                    entry["is_new"] = 1
                    comb = self._new_combatant(res_id, now)
                    roster.append(comb)
                    owned_c.add(res_id)
                    acc.data["characters"].setdefault(str(res_id), {"exp": 0, "ascend": 0, "version": 0})
                    entry["reward_character"] = {k: v for k, v in comb.items() if k not in ("version", "omega_code_count")}
                    entry["reward_character"]["user_id"] = int(acc.user_id or 0)
            if dup_item:
                item, count = self.t.const.get(dup_item[0]), int(self.t.const.get(dup_item[1], 0))
                if item and count:
                    cat = acc._category_of(item)
                    ent = acc.entity(cat, item)
                    acc.change(cat, item, count)
                    entry["reward_items"] = [{"db_id": 0, "res_id": int(item), "count": count,
                                              "count_result": ent["amount"] + count,
                                              "total_amount": ent.get("total_amount", ent["amount"]) + count,
                                              "total_use_amount": ent.get("total_use_amount", 0)}]
            entries.append(entry)
        acc.save()
        return entries

    def _new_combatant(self, res_id: int, now: int) -> dict:
        return {"user_id": self.account.user_id, "res_id": res_id, "exp": 0, "ascend": 0, "limit_break": 0,
                "friendship_exp": 0, "friendship_reward_index": 0, "level_reward_index": 0, "partner_id": None,
                "card_animations": "[0,0,0,0,0]", "potential_node_ids": "[]", "psychosis_id": None,
                "psychosis_recover_price_id": None, "psychosis_day_id": 0, "psychosis_exp": 0,
                "psychosis_exp_today": 0, "createAt": now, "updateAt": now, "version": 0,
                "messenger_bookmark": 0, "get_count": 1, "gacha_count": 1, "limit_cube_count": 0,
                "shop_count": 0, "omega_code_count": 0, "recall_time": None, "synchro_time": None,
                "proficiency_exp": 0}

    # ---- commands ------------------------------------------------------------------------------
    def handle(self, key: str, params: dict, reply: dict) -> bool:
        """Fill a gacha reply. Returns False when the command is left to the replay."""
        gid = params.get("id") or params.get("gacha_id")
        if key == "gacha/get_rate":
            if gid not in self.t.list:
                return False
            reply.update(result=True, **self.t.rates(gid))
            return True
        if key == "gacha/get_list":
            reply["gacha_pity_entity_list"] = [copy.deepcopy(e) for e in self.account.data["gacha"]["pity"].values()]
            sel = self.account.data["gacha"]["select"]
            states = {s["gacha_list_id"]: s for s in reply.get("select_gacha_states", [])}
            for sid, st in sel.items():
                states[sid] = self._select_state(sid)
            reply["select_gacha_states"] = list(states.values())
            reply["select_completed_gacha_list_ids"] = [sid for sid, st in sel.items() if st.get("completed")]
            return True
        if gid not in self.t.list:
            return False
        g = self.t.list[gid]
        if key == "gacha/run":
            count = max(1, int(params.get("count") or 1))
            ent = self.pity_entity(g["link_gacha_pity_id"])
            cost_item = self.t.type.get(g["link_gacha_type_id"], {}).get("gacha_cost_link_item_id")
            cost = int(g["gacha_2_cost"]) if count == int(g.get("gacha_2_count") or 0) else int(g["gacha_1_cost"]) * count
            item_result = {}
            if _ok(cost_item) and cost > 0 and not self._take_free(gid, count):
                cat = self.account._category_of(cost_item)
                if self.account.entity(cat, cost_item)["amount"] < cost:
                    reply.clear()
                    reply.update(res="error", result=False, message="not enough tickets")
                    print(f"[gacha] refused {gid} x{count}: not enough {cost_item}")
                    return True
                item_result = {"currency" if cat == "currencies" else "items": {cost_item: {"doc": {}, "diff": -cost}}}
            entries = self._grant(self.draw(gid, count, ent))
            reply.clear()
            reply.update(res="ok", result=True, message="", item_result=item_result, list=entries,
                         gacha_pity_entity=copy.deepcopy(ent))
            return True
        if key == "gacha/pity_target":
            ent = self.pity_entity(g["link_gacha_pity_id"])
            ent["rate_up_id"] = params.get("pool_id") or ""
            self.account.save()
            reply.update(result=True, message="", id=ent["rate_up_id"], gacha_pity_entity=copy.deepcopy(ent))
            return True
        if key in ("gacha/select_run", "gacha/select_save", "gacha/select_confirm"):
            return self._select(key, gid, params, reply)
        return False

    # ---- selective rescue (gacha_general_first_select_*) ----------------------------------------
    def _select_state(self, sid: str) -> dict:
        st = self.account.data["gacha"]["select"].get(sid, {})
        return {"gacha_list_id": sid, "gacha_count": st.get("count", 0),
                "has_in_progress_record": bool(st.get("current")),
                "has_save_slot_1": bool(st.get("slot_1")), "has_save_slot_2": bool(st.get("slot_2"))}

    def _select(self, key, sid, params, reply) -> bool:
        st = self.account.data["gacha"]["select"].setdefault(sid, {"count": 0})
        g = self.t.list[sid]
        if key == "gacha/select_run":
            ent = self.pity_entity(g["link_gacha_pity_id"])
            ent["pity_ssr_count"] = 0      # one SSR within every 10-pull
            n = int(g.get("gacha_2_count") or 10)
            pools = self.draw(sid, n, ent)
            owned = {c["res_id"] for c in self.account.data["roster"]}
            entries, seen = [], set()
            for pid in pools:
                res_id = int(self.t.pool[pid]["multiple_link"])
                entries.append({"pool_id": pid, "res_id": res_id, "is_new": res_id not in owned and res_id not in seen,
                                "is_prism": False})
                seen.add(res_id)
            st["current"] = {"entries": entries}
            st["count"] += n
            ent["gacha_count"] = st["count"]
            self.account.save()
            reply.clear()
            reply.update(res="ok", gacha_count=st["count"], current_record=copy.deepcopy(st["current"]),
                         gacha_pity_entity=copy.deepcopy(ent), select_gacha_states=[self._select_state(sid)])
            return True
        if key == "gacha/select_save":
            slot = f"slot_{params.get('slot', 1)}"
            if st.get("current"):
                st[slot] = copy.deepcopy(st["current"])
            self.account.save()
            reply.update(changed_slot=copy.deepcopy(st.get(slot) or {"entries": []}))
            return True
        # select_confirm: grant the chosen record (current, or a saved slot)
        source = str(params.get("source") or "current")
        record = st.get(source) or st.get(f"slot_{source[-1]}" if source[-1:].isdigit() else source) or {}
        entries = self._grant([e["pool_id"] for e in record.get("entries", [])])
        st.update(completed=True, current=None)
        self.account.save()
        reply.clear()
        reply.update(res="ok", item_result={}, list=entries)
        return True
