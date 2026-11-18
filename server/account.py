"""
Account state for the CZN server: currencies (incl. stamina), items, character EXP, account
level/EXP and story-mission rewards.

The account is seeded from the newest captured login and saved to server/state/account.json.
Changes reach it in two ways:
  * computed handlers (Simulation stamina cost, character level-up) build their own change maps
  * every reply's {"currency"|"items": {id: {"doc", "diff"}}} change maps are applied by diff,
    and each doc is rewritten from the stored entity, so replayed rewards and costs accumulate
    on the account instead of repeating recorded totals.
"""

import copy
import json
import time
from pathlib import Path

from mail import Mailbox
from tasks import Tasks

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "db"
ACCOUNT_FILE = ROOT / "server" / "state" / "account.json"

STAMINA = 2000002
GOLD = 2000001
REFUND_ITEM = 3100001       # combatant_exp_common_item
SUPPORTER_REFUND_ITEM = 3100021   # supporter_exp_common_item
ACCOUNT_EXP_ITEM = "3900013"  # account_exp_item_id: a "fake item" whose diff is account EXP
# Change-map containers whose children are entity categories.
CATEGORY = {"currency": "currencies", "items": "items"}


def _rows(name: str) -> list:
    data = json.loads((DB / name).read_text(encoding="utf-8"))
    return data if isinstance(data, list) else list(data.values())


class Tables:
    """The few data tables the computed handlers need, loaded once."""

    def __init__(self):
        self.charge = {int(r["id"]): r for r in _rows("currency_charge@currency_charge.json")}
        self.recharge = {r["id"]: r for r in _rows("currency_item_recharge@currency_item_recharge.json")}
        self.simulation = {r["id"]: r for r in _rows("simulation_content_define@simulation_content_list.json")}
        exp_rows = sorted(_rows("char_growth@char_exp.json"), key=lambda r: int(r["level"]))
        # cumulative EXP needed to reach level L (level 1 = 0)
        self.level_exp = {1: 0}
        total = 0
        for r in exp_rows:
            total += int(r["combatant_rarity_ssr_require_exp"])
            self.level_exp[int(r["level"]) + 1] = total
        self.ascend_max = {int(r["ascend"]): int(r["max_level"]) for r in _rows("char_growth@char_ascend.json")}
        consts = {r["id"]: r["value"] for r in _rows("constant_metagame@constant_meta.json")}
        self.gold_per_exp = float(consts.get("char_exp_basic_currency_cost", 0.3))
        # EXP per level-up material, e.g. combatant_exp_rare_item 3100002 -> combatant_exp_rare_value 500
        self.exp_items = {int(consts[f"{who}_exp_{grade}_item"]): int(consts[f"{who}_exp_{grade}_value"])
                          for who in ("combatant", "supporter") for grade in ("common", "rare", "legend")}
        # account level: EXP needed to go from level L to L+1
        self.account_level = {int(r["id"]): int(r["require_exp"]) for r in _rows("account_level@account_level.json")}
        # story rewards: nw_story_reward_* (story nodes) and battle_reward_* (battle nodes) live in two tables
        self.story_reward = {}
        for name in ("story_map_reward@story_map_reward.json", "story_map_reward(chn)@story_map_reward.json"):
            self.story_reward.update({r["id"]: r for r in _rows(name)})
        self.story_node = {}
        for name in ("story_map(story)@story_map_node.json", "story_map(battle)@story_map_node.json"):
            self.story_node.update({r["id"]: r for r in _rows(name)})
        self.story_condition = {r["id"]: r for r in _rows("story_map_condition@story_map_condition.json")}
        self.chapter_achievement = {r["id"]: r for r in _rows("chapter_achievement@chapter_achievement.json")}
        # account level-up rewards: level -> [(item, count)] (guide_level_reward, ids level_reward_02..60)
        self.level_reward = {}
        for r in _rows("guide_level_reward@guide_level_reward.json"):
            self.level_reward[int(r["id"].rsplit("_", 1)[1])] = [
                (r[f"reward_{n}_link_item_id"], int(r[f"reward_{n}_count"])) for n in range(1, 7)
                if r.get(f"reward_{n}_link_item_id") not in (None, "-1", "none") and int(r[f"reward_{n}_count"]) > 0]
        self.drop_grade = _rows("drop_item_grade@drop_item_grade.json")
        self.drop_groups = {}
        for r in _rows("drop_item_list@drop_item_list.json"):
            self.drop_groups.setdefault(r["group"], []).append(r)
        self.rarity = {}
        for f in DB.glob("item*@item.json"):
            for r in _rows(f.name):
                if isinstance(r, dict) and "rarity" in r:
                    self.rarity[str(r["id"])] = r["rarity"]

    def simulation_drop_rules(self, stage_id: str) -> list:
        """drop_item_grade rows for a Simulation stage (content type + difficulty), in slot order."""
        stage = self.simulation.get(stage_id)
        if not stage:
            return []
        rows = [r for r in self.drop_grade
                if stage["content_type_new"] in r["contents_type_new"]
                and r["difficulty_level"] == stage["difficulty_level"]
                and r["drop_condition"] == "NONE" and r["special_drop_count"] == "NONE"]
        return sorted(rows, key=lambda r: r["drop_count"])

    def exp_cap(self, ascend: int) -> int:
        return self.level_exp.get(self.ascend_max.get(ascend, 10), 0)


class Account:
    def __init__(self, store):
        self.tables = Tables()
        # shop products as the server lists them (shop/get_list -> shop_res_data -> category -> product)
        self.products = {}
        for cat in ((store.by_key.get("shop/get_list") or {}).get("shop_res_data") or {}).values():
            if isinstance(cat, dict):
                self.products.update({k: v for k, v in cat.items() if isinstance(v, dict)})
        self.user_id = ""
        self.data = {"currencies": {}, "items": {}, "characters": {}}
        self._seed(store)
        if ACCOUNT_FILE.exists():
            saved = json.loads(ACCOUNT_FILE.read_text(encoding="utf-8"))
            if saved.get("seeded_from") == self.seeded_from:
                seed, self.data = self.data, saved["data"]
                for k in ("user", "story_missions", "roster", "gacha", "shop", "missions", "teams", "mails"):
                    self.data.setdefault(k, seed[k])
                self.data["user"].setdefault("reward_last_lv", seed["user"]["reward_last_lv"])
                self.data["gacha"].setdefault("free", seed["gacha"]["free"])
                m = self.data["missions"]
                if "points" not in m:   # older state: only the days/weeks a point reward was claimed
                    m["points"] = {"day_id": m.get("point_day") or 0, "day_point": 100 if m.get("point_day") else 0,
                                   "week_id": m.get("point_week") or 0, "week_point": 100 if m.get("point_week") else 0}
                m.pop("point_day", None)
                m.pop("point_week", None)
                for k in ("daily", "weekly", "login_day"):
                    m.setdefault(k, seed["missions"][k])
                # level-ups recorded after the newest login (EXP only grows)
                for res_id, upd in getattr(store, "char_updates", {}).items():
                    cur = self.data["characters"].setdefault(res_id, {"exp": 0, "ascend": 0, "version": 0})
                    if upd["exp"] > cur.get("exp", 0):
                        cur.update(upd)
                self._supporter_updates(store)
            else:
                print("[acc] newer login capture found; account re-seeded from it")
        self.tasks = Tasks(self)
        self.mail = Mailbox(self)

    # ---- seeding -------------------------------------------------------------------------
    def _seed(self, store):
        login = store.by_key.get("load/user") or {}
        self.user_id = str((login.get("user") or {}).get("id", ""))
        cur = {}
        for ent in (login.get("currencies") or {}).values():
            cur[str(ent["res_id"])] = ent
        for ent in (store.by_key.get("lobby/lobby_update") or {}).get("currencies", []):
            k = str(ent["res_id"])
            if k not in cur or ent.get("version", 0) >= cur[k].get("version", 0):
                cur[k] = ent
        items = {str(e["res_id"]): e for e in (store.by_key.get("item/get_item_list") or {}).get("items", [])}
        chars = {str(c["res_id"]): {"exp": c.get("exp", 0), "ascend": c.get("ascend", 0), "version": c.get("version", 0)}
                 for c in login.get("characters", []) if "id" not in c}
        user = login.get("user") or {}
        missions = (store.by_key.get("mission/get_list") or {}).get("story_node_missions", [])
        roster = copy.deepcopy(login.get("characters", []))
        for c in getattr(store, "pulled", []):   # characters pulled after that login
            if "id" in c and all(r.get("id") != c["id"] for r in roster):
                roster.append({**c, "user_id": str(c["user_id"]), "version": 0})
            elif "id" not in c and all(r["res_id"] != c["res_id"] or "id" in r for r in roster):
                roster.append({**c, "user_id": str(c["user_id"]), "version": 0})
                chars.setdefault(str(c["res_id"]), {"exp": 0, "ascend": 0, "version": 0})
        for res_id, upd in getattr(store, "char_updates", {}).items():   # level-ups after that login
            chars.setdefault(res_id, {"exp": 0, "ascend": 0, "version": 0}).update(upd)
        gseed = getattr(store, "gacha_seed", {"pity": {}, "select_done": []})
        free = {}
        for reply in store.by_key.values():   # newest free-pull counters seen in any reply
            for ent in (reply.get("reset_resp") or {}).get("gacha_free_entities") or []:
                if ent.get("version", 0) >= free.get(ent["res_id"], {}).get("version", -1):
                    free[ent["res_id"]] = copy.deepcopy(ent)
        gacha = {"pity": copy.deepcopy(gseed["pity"]), "free": free,
                 "select": {sid: {"count": 0, "completed": True} for sid in gseed["select_done"]}}
        self.data = {"currencies": copy.deepcopy(cur), "items": copy.deepcopy(items), "characters": chars,
                     "roster": roster, "gacha": gacha, "shop": {},
                     "missions": {"chapter": {e["res_id"]: e["complete_time"] for e in
                                              (store.by_key.get("mission/get_list") or {}).get("chapter_achieve", [])
                                              if e.get("complete_time")},
                                  **Tasks.seed(getattr(store, "task_seed", {}))},
                     "teams": copy.deepcopy(getattr(store, "team_seed", {"savedata": {}, "normal": {}})),
                     "user": {"lv": int(user.get("lv", 1)), "exp": int(user.get("exp", 0)),
                              "reward_last_lv": int(getattr(store, "reward_last_lv", None) or user.get("reward_last_lv") or 1)},
                     "mails": copy.deepcopy(getattr(store, "mail_seed", None) or []),
                     "story_missions": sorted({m["res_id"] for m in missions if m.get("score", 0) >= 1})}
        self._supporter_updates(store)
        # Identifies the login the seed came from; a newer login capture re-seeds the account.
        self.seeded_from = f"{self.user_id}:{(login.get('user') or {}).get('exp')}:{len(items)}:{sum(int(e['amount']) for e in items.values())}"

    def _supporter_updates(self, store):
        """Supporter level-ups recorded after the newest login (EXP only grows)."""
        roster = {c["id"]: c for c in self.data["roster"] if "id" in c}
        for sid, upd in getattr(store, "sup_updates", {}).items():
            sup = roster.get(sid)
            if sup and upd["exp"] > sup.get("exp", 0):
                sup.update(upd)

    def save(self):
        ACCOUNT_FILE.parent.mkdir(parents=True, exist_ok=True)
        ACCOUNT_FILE.write_text(json.dumps({"seeded_from": self.seeded_from, "data": self.data}, indent=1),
                                encoding="utf-8")

    # ---- entities ------------------------------------------------------------------------
    def _regen(self, ent: dict, now: int):
        """Stamina-style recharge from currency_charge (amount grows by add_value per charge_unit minutes)."""
        rule = self.tables.charge.get(int(ent["res_id"]))
        if not rule or rule.get("charge_type") != "CHARGE_MINUTE":
            return
        cap, step = int(rule["max"]), int(rule["charge_unit"]) * 60
        if ent["amount"] >= cap:
            self._regen_over(ent, rule, now)
            return
        if not ent.get("last_update"):
            return
        ticks = (now - int(ent["last_update"])) // step
        if ticks > 0:
            gained = min(cap - ent["amount"], ticks * int(rule["add_value"]))
            ent["amount"] += gained
            ent["total_amount"] = ent.get("total_amount", 0) + gained
            ent["last_update"] = now if ent["amount"] >= cap else int(ent["last_update"]) + ticks * step

    @staticmethod
    def _regen_over(ent: dict, rule: dict, now: int):
        """While the main amount is full, the overflow pool (over_amount) charges on its own timer."""
        if rule.get("over_charge_type") != "CHARGE_MINUTE":
            return
        cap, step = int(rule["over_max"]), int(rule["over_charge_unit"]) * 60
        last = int(ent.get("over_last_update") or 0)
        if not last or ent.get("over_amount", 0) >= cap:
            ent["over_last_update"] = now
            return
        ticks = (now - last) // step
        if ticks > 0:
            ent["over_amount"] = min(cap, ent.get("over_amount", 0) + ticks * int(rule["over_add_value"]))
            ent["over_last_update"] = last + ticks * step

    def entity(self, category: str, res_id) -> dict:
        key = str(res_id)
        store = self.data[category]
        if key not in store:
            if category == "currencies":
                store[key] = {"user_id": self.user_id, "res_id": int(res_id), "amount": 0, "total_amount": 0,
                              "total_use_amount": 0, "last_update": 0, "add_max": 0, "add_charge_value": 0,
                              "version": 0, "over_amount": 0, "over_last_update": 0}
            else:
                store[key] = {"user_id": self.user_id, "res_id": int(res_id), "amount": 0, "version": 0}
        ent = store[key]
        if category == "currencies":
            self._regen(ent, int(time.time()))
        return ent

    def change(self, category: str, res_id, diff: int) -> dict:
        ent = self.entity(category, res_id)
        rule = self.tables.charge.get(int(res_id)) if category == "currencies" else None
        was_full = rule is not None and ent["amount"] >= int(rule["max"])
        ent["amount"] += diff
        if category == "currencies":
            if diff > 0:
                ent["total_amount"] = ent.get("total_amount", 0) + diff
            else:
                ent["total_use_amount"] = ent.get("total_use_amount", 0) - diff
            if was_full and diff < 0:   # recharge starts counting when it drops below the cap
                ent["last_update"] = int(time.time())
        ent["version"] = ent.get("version", 0) + 1
        return copy.deepcopy(ent)

    # ---- reply processing ------------------------------------------------------------------
    def apply_changes(self, reply) -> int:
        """Apply every {currency|items: {id: {doc, diff}}} map in a reply. Returns the number applied."""
        applied = 0

        def walk(node):
            nonlocal applied
            if isinstance(node, dict):
                for k, v in node.items():
                    if k in CATEGORY and isinstance(v, dict) and v and all(
                            isinstance(x, dict) and "diff" in x and "doc" in x for x in v.values()):
                        for res_id, chg in v.items():
                            chg["doc"] = self.change(CATEGORY[k], res_id, int(chg["diff"]))
                            chg.setdefault("rarity", self.tables.rarity.get(str(res_id), "RARITY_COMMON"))
                            applied += 1
                    elif k == "fake_items" and isinstance(v, dict) and isinstance(v.get(ACCOUNT_EXP_ITEM), dict):
                        self.add_user_exp(int(v[ACCOUNT_EXP_ITEM].get("diff", 0)))
                        applied += 1
                    else:
                        walk(v)
            elif isinstance(node, list):
                for x in node:
                    walk(x)

        walk(reply)
        if applied:
            self.save()
        return applied

    def overlay(self, key: str, reply: dict):
        """Replace recorded currency/item/EXP values in login-style replies with the account's."""
        if isinstance(reply.get("currencies"), dict):
            for k in list(reply["currencies"]):
                reply["currencies"][k] = copy.deepcopy(self.entity("currencies", k))
            for k in self.data["currencies"]:
                reply["currencies"].setdefault(k, copy.deepcopy(self.entity("currencies", k)))
        elif isinstance(reply.get("currencies"), list):
            reply["currencies"] = [copy.deepcopy(self.entity("currencies", c["res_id"])) for c in reply["currencies"]]
        if key == "item/get_item_list" and isinstance(reply.get("items"), list):
            reply["items"] = [copy.deepcopy(e) for e in self.data["items"].values() if e["amount"] > 0]
        if isinstance(reply.get("characters"), list):
            self.overlay_characters(reply["characters"])
        if key == "load/user" and isinstance(reply.get("savedata_teams"), dict):
            reply["savedata_teams"] = copy.deepcopy(self.data["teams"]["savedata"])
        if key == "load/user" and isinstance(reply.get("teams"), list):
            reply["teams"] = [copy.deepcopy(t) for _, t in sorted(self.data["teams"]["normal"].items(),
                                                                  key=lambda kv: int(kv[0]))]
        if key == "load/user" and isinstance(reply.get("user"), dict):
            reply["user"]["lv"] = self.data["user"]["lv"]
            reply["user"]["exp"] = self.data["user"]["exp"]
            reply["user"]["reward_last_lv"] = self.data["user"]["reward_last_lv"]
        if key == "mission/get_list" and isinstance(reply.get("chapter_achieve"), list):
            claimed = self.data["missions"]["chapter"]
            listed = {e["res_id"] for e in reply["chapter_achieve"]}
            for e in reply["chapter_achieve"]:
                if e["res_id"] in claimed:
                    e.update(complete_time=claimed[e["res_id"]], version=max(1, e.get("version", 0)))
            reply["chapter_achieve"] += [{"user_id": self.user_id, "res_id": r, "score": 1, "complete_time": t,
                                          "version": 1} for r, t in claimed.items() if r not in listed]
        if key == "mission/get_list":
            reply["daily_achieve"] = self.tasks.entries("daily")
            reply["weekly_achieve"] = self.tasks.entries("weekly")
            if self.tasks.point_entity():
                reply["point_entity"] = self.tasks.point_entity()
            else:
                reply.pop("point_entity", None)
        if key == "mission/get_list" and isinstance(reply.get("story_node_missions"), list):
            reply["story_node_missions"] = [{"user_id": self.user_id, "res_id": m, "score": 1, "version": 0}
                                            for m in self.data["story_missions"]]

    def overlay_characters(self, characters: list):
        for ch in characters:
            st = self.data["characters"].get(str(ch.get("res_id")))
            if st and "id" not in ch:
                ch["exp"] = st["exp"]
                ch["version"] = max(ch.get("version", 0), st["version"])

    # ---- computed handlers ---------------------------------------------------------------
    def simulation_cost(self, params: dict, reply: dict):
        """Stamina for simulation/enter_savedata_stage: enter_stamina x drop_count."""
        stage = self.tables.simulation.get(params.get("res_id"))
        if not stage:
            return
        cost = int(stage["enter_stamina"]) * max(1, int(params.get("drop_count") or 1))
        reply["dec_result"] = {"currency": {str(STAMINA): {"doc": {}, "diff": -cost}}}

    # Drop slots whose chance is not in the tables (legend EXP materials never dropped in captures).
    UNKNOWN_CHANCE_ITEMS = {"3100003", "3100023"}

    def simulation_drops(self, stage_id: str, runs: int) -> list:
        """
        drop_item_result entries for a Simulation clear: every guaranteed slot once per run, amount
        rolled between drop_min_count and drop_max_count. Matches spot_reward/get_drop_item's shape.
        """
        import random
        entries = []
        for run in range(1, runs + 1):
            for rule in self.tables.simulation_drop_rules(stage_id):
                for item in self.tables.drop_groups.get(rule["link_drop_item_list_group"], []):
                    if item["link_item_id"] in self.UNKNOWN_CHANCE_ITEMS:
                        continue
                    amount = random.randint(int(rule["drop_min_count"]), int(rule["drop_max_count"]))
                    entries.append({
                        "id": int(item["link_item_id"]), "box_link_item_id": int(item["box_link_item_id"]),
                        "rarity": self.tables.rarity.get(item["link_item_id"], "RARITY_COMMON"),
                        "amount": amount, "visible_on": rule["visible_on"] == "YES",
                        "stack_inventory": item["stack_inventory"] == "YES",
                        "group": rule["link_drop_item_list_group"], "cur_drop_count": run,
                    })
        return entries

    def drops_as_changes(self, entries: list) -> dict:
        """Sum drop entries into a {currency|items: {id: {doc, diff}}} map (doc filled when applied)."""
        out = {}
        for e in entries:
            cat = "currency" if self._category_of(e["id"]) == "currencies" else "items"
            slot = out.setdefault(cat, {}).setdefault(str(e["id"]), {"doc": {}, "diff": 0})
            slot["diff"] += e["amount"]
        return out

    def _category_of(self, res_id) -> str:
        """20xxxxx and 21xxxxx ids are currencies (2000001 gold, 2100001 ...); everything else is an item."""
        return "currencies" if str(res_id)[:2] in ("20", "21") else "items"

    def recharge_item(self, params: dict, reply: dict) -> str:
        """
        item/recharge_item from currency_item_recharge, in the captured reply shape:
        gains in item_result, costs in dec_result ({} when free), plus recharge_entity for priced ones.
          - AETHER_CELL: move `count` from the stamina overflow pool (over_amount) into stamina
          - ITEM: pay need_<n>_count of need_link_item_id (n = today's use number) per recharge
        Returns an error string when the recharge is not allowed, else "".
        """
        rule = self.tables.recharge.get(params.get("recharge_id"))
        count = max(1, int(params.get("count") or 1))
        if not rule:
            return "unknown recharge"
        target = rule["recharge_link_item_id"]
        if rule.get("recharge_type") == "AETHER_CELL":
            ent = self.entity("currencies", target)
            if ent.get("over_amount", 0) < count:
                return "not enough overflow stamina"
            ent["over_amount"] -= count
            gain = count * int(rule["recharge_count"])
            reply["item_result"] = {"currency": {str(target): {"doc": {}, "diff": gain}}}
            reply["dec_result"] = {}
            return ""
        # ITEM: daily-scaled price
        uses = self.data.setdefault("recharge_uses", {})
        today = time.strftime("%Y-%m-%d", time.gmtime())
        rec = uses.get(rule["id"]) if uses.get(rule["id"], {}).get("day") == today else {"day": today, "count": 0}
        limit = int(rule.get("limit_count", -1))
        if limit > 0 and rec["count"] + count > limit:
            return "daily limit reached"
        need_item, price = rule["need_link_item_id"], 0
        for n in range(rec["count"] + 1, rec["count"] + count + 1):
            step = rule.get(f"need_{min(n, 8)}_count", "-1")
            price += int(step) if step not in ("-1", None) else int(rule["need_1_count"])
        pay = self.entity(self._category_of(need_item), need_item)
        if pay["amount"] < price:
            return "not enough currency"
        rec["count"] += count
        uses[rule["id"]] = rec
        pay_cat = "currency" if self._category_of(need_item) == "currencies" else "items"
        reply["dec_result"] = {pay_cat: {str(need_item): {"doc": {}, "diff": -price}}}
        tgt_cat = "currency" if self._category_of(target) == "currencies" else "items"
        reply["item_result"] = {tgt_cat: {str(target): {"doc": {}, "diff": count * int(rule["recharge_count"])}}}
        reply["recharge_entity"] = {"user_id": int(self.user_id or 0), "res_id": rule["id"],
                                    "reset_time": int(time.time()), "count": rec["count"]}
        return ""

    def level_up(self, params: dict, reply: dict, base_char: dict):
        """character/level_up for combatants: EXP from materials, capped by ascend; overflow refunded."""
        if params.get("is_supporter"):
            return self.supporter_level_up(params, reply)
        cid = str(params.get("char_id"))
        st = self.data["characters"].setdefault(cid, {"exp": 0, "ascend": 0, "version": 0})
        gain = 0
        for use in params.get("use_item_info") or []:
            item, count = int(use["item_res_id"]), int(use["use_count"])
            gain += self.tables.exp_items.get(item, 0) * count
        room = max(0, self.tables.exp_cap(st.get("ascend", 0)) - st["exp"])
        used = min(gain, room)
        refund = (gain - used) // self.tables.exp_items[REFUND_ITEM]
        gold = round(used * self.tables.gold_per_exp)

        dec = {"items": {str(u["item_res_id"]): {"doc": {}, "diff": -int(u["use_count"])}
                         for u in params.get("use_item_info") or []}}
        if gold:
            dec["currency"] = {str(GOLD): {"doc": {}, "diff": -gold}}
        reply["dec_result"] = dec
        if refund:
            reply["add_result"] = {"items": {str(REFUND_ITEM): {"doc": {}, "diff": refund}}}
        else:
            reply.pop("add_result", None)
        st["exp"] += used
        st["version"] += 1
        char = copy.deepcopy(base_char) if base_char else dict(reply.get("character") or {})
        char.update(res_id=int(cid), exp=st["exp"], version=st["version"])
        reply["character"] = char
        return True

    def supporter_level_up(self, params: dict, reply: dict) -> bool:
        """
        character/level_up with is_supporter: the supporter instance (char_id = its id) gains EXP from
        supporter materials up to its ascend's level cap on its rarity's curve; 0.3 gold per EXP used,
        overflow refunded as common supporter material.
        """
        sup = next((c for c in self.data["roster"] if c.get("id") == params.get("char_id")), None)
        if sup is None:
            return False
        self.supporter_level(sup)   # loads the curves
        curve = self._sup_curves[self._sup_rarity_key(sup)]
        cap = curve.get(self.tables.ascend_max.get(int(sup.get("ascend", 0)), 10), max(curve.values()))
        gain = sum(self.tables.exp_items.get(int(u["item_res_id"]), 0) * int(u["use_count"])
                   for u in params.get("use_item_info") or [])
        used = min(gain, max(0, cap - int(sup.get("exp", 0))))
        refund = (gain - used) // self.tables.exp_items[SUPPORTER_REFUND_ITEM]
        gold = round(used * self.tables.gold_per_exp)
        dec = {"items": {str(u["item_res_id"]): {"doc": {}, "diff": -int(u["use_count"])}
                         for u in params.get("use_item_info") or []}}
        if gold:
            dec["currency"] = {str(GOLD): {"doc": {}, "diff": -gold}}
        reply["dec_result"] = dec
        reply["add_result"] = {"items": {str(SUPPORTER_REFUND_ITEM): {"doc": {}, "diff": refund}}} if refund else {}
        sup["exp"] = int(sup.get("exp", 0)) + used
        sup["version"] = int(sup.get("version", 0)) + 1
        shape = reply.get("character") or {}
        reply["character"] = {k: copy.deepcopy(sup.get(k, shape.get(k))) for k in
                              ("id", "user_id", "res_id", "exp", "ascend", "limit_break", "partner_id", "lock", "version")}
        self.save()
        return True

    # ---- account level rewards ----------------------------------------------------------------
    def claim_level_rewards(self, params: dict, reply: dict) -> str:
        """
        account/get_account_reward: pay guide_level_reward for every level after reward_last_lv up to
        the current level, all at once (captured: id 2 at level 10 paid levels 2-10 and answered
        reward_get_list 10).
        """
        user = self.data["user"]
        first, lv = int(user.get("reward_last_lv") or 1) + 1, int(user["lv"])
        if lv < first:
            return "no level reward to claim"
        result = {}
        for level in range(first, lv + 1):
            for item, count in self.tables.level_reward.get(level, []):
                cat = "currency" if self._category_of(item) == "currencies" else "items"
                result.setdefault(cat, {}).setdefault(item, {"doc": {}, "diff": 0})["diff"] += count
        user["reward_last_lv"] = lv
        keep = {k: reply[k] for k in ("service_server_time", "reset_resp") if k in reply}
        qid = reply.get("qid")
        reply.clear()
        reply.update(res="ok", reward_get_list=lv, item_result=result, **keep, qid=qid)
        self.save()
        return ""

    # ---- teams -------------------------------------------------------------------------------
    def set_team(self, kind: str, params: dict, reply: dict):
        """lobby/team_savedata_update ("savedata") or team_character_update ("normal")."""
        idx = str(params.get("team_idx"))
        ids = list(params.get("character_id_list") or [])
        teams = self.data["teams"].setdefault(kind, {})
        old = teams.get(idx) or {}
        team = {"user_id": self.user_id, "index": int(idx)}
        for i in range(max(3, len(ids))):
            team[f"slot{i + 1}"] = ids[i] if i < len(ids) else -1
        team["version"] = old.get("version", -1) + 1
        teams[idx] = team
        reply["team"] = copy.deepcopy(team)
        self.save()

    def team(self, kind: str, idx):
        """Member res_ids of a team in slot order, or None (unknown team or an empty slot)."""
        t = self.data["teams"].get(kind, {}).get(str(idx))
        if not t:
            return None
        ids = [t[f"slot{i}"] for i in range(1, 10) if f"slot{i}" in t]
        return ids if ids and all(isinstance(x, int) and x > 0 for x in ids) else None

    # ---- account level ---------------------------------------------------------------------
    def add_user_exp(self, gain: int):
        """Add account EXP; user.exp is cumulative, the level follows account_level's require_exp."""
        if gain <= 0:
            return
        user = self.data["user"]
        user["exp"] += gain
        while self.tables.account_level.get(user["lv"] + 1) is not None \
                and user["exp"] >= self._level_start(user["lv"] + 1):
            user["lv"] += 1
        self.save()

    def _level_start(self, lv: int) -> int:
        """Cumulative EXP at which level `lv` begins."""
        return sum(self.tables.account_level[n] for n in range(1, lv))

    def exp_status(self) -> tuple:
        """(level, EXP within that level), the form replies use (user_lv / user_exp, result_user_*)."""
        user = self.data["user"]
        return user["lv"], user["exp"] - self._level_start(user["lv"])

    # ---- story rewards ---------------------------------------------------------------------
    def story_reward(self, node_id: str) -> dict:
        """First-clear reward of a story or battle node as a change map (account EXP as fake_items)."""
        node = self.tables.story_node.get(node_id) or {}
        row = self.tables.story_reward.get(node.get("link_story_map_reward_id"))
        out = {}
        if not row:
            return out
        for i in range(8):
            item, count = row.get(f"reward_{i}_link_item_id"), row.get(f"reward_{i}_count")
            if item in (None, "-1", "none") or count in (None, "-1"):
                continue
            if item == ACCOUNT_EXP_ITEM:
                out["fake_items"] = {item: {"doc": {"res_id": int(item), "amount": int(count)},
                                            "diff": int(count), "fake_option": [item]}}
                continue
            cat = "currency" if self._category_of(item) == "currencies" else "items"
            out.setdefault(cat, {})[item] = {"doc": {}, "diff": int(count)}
        return out

    def story_missions(self, node_id: str, turns: int) -> tuple:
        """
        Story-battle missions newly met by a clear in `turns` turns.
        Returns (change map of their rewards, mission_condition entries) and records them as done.
        """
        node = self.tables.story_node.get(node_id) or {}
        reward, conditions = {}, []
        for i in (1, 2, 3):
            cid = node.get(f"mission_{i}_link_story_map_condition_id")
            cond = self.tables.story_condition.get(cid)
            if not cond or cid in self.data["story_missions"]:
                continue
            kind = cond["condition_type"]
            if kind == "CLEAR_STORY_SAVEDATA_BATTLE__TURN_ID":
                limit = int(cond["opt_1"].strip("[]") or 0)
                if turns > limit:
                    continue
            elif kind != "CLEAR_STORY_SAVEDATA_BATTLE__ID":
                continue   # other mission kinds are not evaluated yet
            self.data["story_missions"].append(cid)
            conditions.append({"res_id": cid, "score": 1, "condition_type": kind})
            item, count = node.get(f"mission_{i}_link_item_id"), int(node.get(f"mission_{i}_item_count") or 0)
            if item not in (None, "-1") and count > 0:
                cat = "currency" if self._category_of(item) == "currencies" else "items"
                slot = reward.setdefault(cat, {}).setdefault(item, {"doc": {}, "diff": 0})
                slot["diff"] += count
        return reward, conditions

    # ---- shop ----------------------------------------------------------------------------------
    def shop_buy(self, params: dict, reply: dict):
        """
        shop/buy for products paid with an item or currency (price_type ITEM), from the captured
        shop list: pay price_count x amount of price_link_item_id, get product_count x amount of
        product_link_item_id. Returns None to leave the command to the replay (unknown product,
        cash purchase), "" when done, or an error string.
        """
        prod = self.products.get(params.get("product_id"))
        if not prod or prod.get("price_type") != "ITEM" or not prod.get("product_link_item_id"):
            return None
        amount = max(1, int(params.get("amount") or 1))
        rec = self.data["shop"].setdefault(prod["id"], {"count": 0, "total_count": 0, "version": -1,
                                                        "reset_time": int(time.time())})
        limit = int(prod.get("limit_count", -1))
        if limit > 0 and rec["count"] + amount > limit:
            return "purchase limit reached"
        price_item, price = str(prod["price_link_item_id"]), int(prod["price_count"]) * amount
        pay_cat = self._category_of(price_item)
        if self.entity(pay_cat, price_item)["amount"] < price:
            return "not enough currency"
        item, gain = str(prod["product_link_item_id"]), int(prod.get("product_count", 1)) * amount
        rec["count"] += amount
        rec["total_count"] += amount
        rec["version"] += 1
        qid = reply.get("qid")
        reply.clear()
        reply.update(res="ok", qid=qid,
                     dec_result={"currency" if pay_cat == "currencies" else "items": {price_item: {"doc": {}, "diff": -price}}},
                     add_result={"currency" if self._category_of(item) == "currencies" else "items": {item: {"doc": {}, "diff": gain}}},
                     shop_entity={"user_id": int(self.user_id or 0), "res_id": prod["id"], "count": rec["count"],
                                  "reset_time": rec["reset_time"], "expire_time": 0,
                                  "total_count": rec["total_count"], "version": rec["version"]})
        return ""

    # ---- guide rewards -------------------------------------------------------------------------
    @staticmethod
    def day_id(now=None) -> int:
        """Server day: turns at 20:00 UTC (matches every captured day_id)."""
        return (int(now or time.time()) - 72000) // 86400 - 19357

    def claim_chapter_achievements(self, params: dict, reply: dict) -> str:
        """guide_system/chapter_achievement_reward: pay each unclaimed achievement's row once."""
        claimed = self.data["missions"]["chapter"]
        ids = [i for i in params.get("achievement_ids") or [] if i in self.tables.chapter_achievement]
        new = [i for i in ids if i not in claimed]
        if not new:
            return "already claimed"
        now, result, entities = int(time.time()), {}, []
        for aid in new:
            row = self.tables.chapter_achievement[aid]
            for n in (1, 2):
                item, count = row.get(f"reward_{n}_link_item_id"), int(row.get(f"item_{n}_count") or 0)
                if item in (None, "-1", "none") or count <= 0:
                    continue
                if item == ACCOUNT_EXP_ITEM:
                    slot = result.setdefault("fake_items", {}).setdefault(
                        item, {"doc": {"res_id": int(item), "amount": 0}, "diff": 0, "fake_option": [item]})
                    slot["diff"] += count
                    slot["doc"]["amount"] = slot["diff"]
                    continue
                cat = "currency" if self._category_of(item) == "currencies" else "items"
                result.setdefault(cat, {}).setdefault(item, {"doc": {}, "diff": 0})["diff"] += count
            claimed[aid] = now
            entities.append({"user_id": self.user_id, "res_id": aid, "score": 1, "complete_time": now, "version": 1})
        qid = reply.get("qid")
        reply.clear()
        reply.update(res="ok", qid=qid, item_result=result, chapter_achievement_entities=entities)
        self.save()
        return ""

    def combatant_levels(self) -> dict:
        """{res_id: (level, ascend)} for every combatant, the level following from its EXP (char_exp)."""
        out = {}
        for res_id, st in self.data["characters"].items():
            ascend = int(st.get("ascend", 0))
            cap = self.tables.ascend_max.get(ascend, 10)
            level = max((lv for lv, need in self.tables.level_exp.items() if need <= st.get("exp", 0) and lv <= cap),
                        default=1)
            out[int(res_id)] = (level, ascend)
        return out

    def supporter_level(self, sup: dict) -> int:
        """A supporter instance's level from its EXP, on the char_exp curve for its rarity."""
        if not hasattr(self, "_sup_curves"):
            rows = sorted(_rows("char_growth@char_exp.json"), key=lambda r: int(r["level"]))
            self._sup_curves = {}
            for rarity in ("r", "sr", "ssr"):
                total, curve = 0, {1: 0}
                for r in rows:
                    total += int(r[f"supporter_rarity_{rarity}_require_exp"])
                    curve[int(r["level"]) + 1] = total
                self._sup_curves[rarity] = curve
            self._sup_rarity = {str(r["id"]): r.get("rarity", "RARITY_R") for r in _rows("partner_base@char_base.json")}
        rarity = self._sup_rarity_key(sup)
        exp = int(sup.get("exp", 0))
        return max(lv for lv, need in self._sup_curves[rarity].items() if need <= exp)

    def _sup_rarity_key(self, sup: dict) -> str:
        return {"RARITY_SSR": "ssr", "RARITY_SR": "sr"}.get(self._sup_rarity.get(str(sup.get("res_id"))), "r")
