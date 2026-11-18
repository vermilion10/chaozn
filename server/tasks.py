"""
Daily and weekly guide tasks (daily_achievement / weekly_achievement) and their point rewards.

State lives in account.data["missions"]:
  daily / weekly  res_id -> {score, issued_time, version[, complete_time]}
  points          {day_id, day_point, week_id, week_point}: points already cashed in
  login_day       last server day a login was counted

An entry belongs to the day (daily) or week (weekly) of its issued_time; progress on a later
day or week starts it again from 0, as the live server does. Scores only grow while a task is
unfinished: the event that completes it can overshoot `count`, later events are not counted.

Claims:
  guide_system/point_reward             points of finished daily tasks (max 100) -> guide_daily rows
  guide_system/weekly_achievement_reward marks finished weekly tasks complete (complete_time)
  guide_system/weekly_point_reward      points of completed weekly tasks (max 1000) -> guide_weekly rows
"""

import copy
import glob
import json
import time
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "data" / "db"
ACCOUNT_EXP_ITEM = "3900013"

# condition types computed here; others advance by 1 whenever a replayed reply reports them
COMPUTED = {"DAILY_LOGIN", "LOGIN_DAY_STACK", "USE_STAMINA", "KILL_FACTION__ID_SPOT", "EGO_BREAK",
            "GUIDE_DAILY_POINT_STACK", "CLEAR_SIMULATION__ID"}
DAY_POINT_MAX, WEEK_POINT_MAX = 100, 1000


def _rows(name):
    return json.loads((DB / name).read_text(encoding="utf-8"))


def _list(v) -> list:
    v = (v or "").strip()
    return [x.strip() for x in v.strip("[]").split(",") if x.strip()] if v.startswith("[") else [v]


def day_of(t=None) -> int:
    """Server day: turns at 20:00 UTC."""
    return (int(t or time.time()) - 72000) // 86400 - 19357


def week_of(day: int) -> int:
    """Captured: day 1416 is in week 203; weeks start on day 1415."""
    return (day - 1415) // 7 + 203


class TaskTables:
    def __init__(self):
        self.rows = {"daily": {r["id"]: r for r in _rows("daily_achievement@daily_achievement.json")},
                     "weekly": {r["id"]: r for r in _rows("guide_weekly@weekly_achievement.json")}}
        self.point_rewards = {"daily": sorted(_rows("guide_daily@guide_daily.json"), key=lambda r: int(r["point_count"])),
                              "weekly": sorted(_rows("guide_weekly@guide_weekly.json"), key=lambda r: int(r["point_count"]))}
        self.battles = {}
        for n in glob.glob(str(DB / "battle*@battle.json")):
            for r in json.loads(Path(n).read_text(encoding="utf-8")):
                self.battles[r["id"]] = r

    def enemies(self, battle_ids) -> int:
        """Enemy slots (monsters and summons) over a stage's waves."""
        return sum(1 for b in battle_ids for i in range(5)
                   if self.battles.get(b, {}).get(f"slot{i}_type", "none") not in ("none", None))


class Tasks:
    _tables = None

    def __init__(self, account):
        if Tasks._tables is None:
            Tasks._tables = TaskTables()
        self.t = Tasks._tables
        self.account = account

    @staticmethod
    def seed(task_seed: dict) -> dict:
        """missions[...] fields from the captures (the last mission/get_list plus later updates)."""
        daily = copy.deepcopy(task_seed.get("daily") or {})
        weekly = copy.deepcopy(task_seed.get("weekly") or {})
        pe = task_seed.get("points") or {}
        login = daily.get("daily_achieve_001", {}).get("issued_time")
        return {"daily": daily, "weekly": weekly,
                "points": {k: pe.get(k, 0) for k in ("day_id", "day_point", "week_id", "week_point")},
                "login_day": day_of(login) if login else 0}

    @property
    def m(self):
        return self.account.data["missions"]

    # ---- periods -----------------------------------------------------------------------------
    @staticmethod
    def _current(kind: str, ent: dict, now: int) -> bool:
        day = day_of(ent.get("issued_time") or 0)
        return day == day_of(now) if kind == "daily" else week_of(day) == week_of(day_of(now))

    def entries(self, kind: str, now=None) -> list:
        """This period's entries, in mission/get_list form."""
        now = int(now or time.time())
        out = []
        for res_id, ent in sorted(self.m[kind].items()):
            if self._current(kind, ent, now):
                e = {"user_id": self.account.user_id, "res_id": res_id, "score": ent["score"],
                     "issued_time": ent["issued_time"]}
                if kind == "weekly":
                    e["complete_time"] = ent.get("complete_time", 0)
                e["version"] = ent.get("version", 0)
                out.append(e)
        return out

    # ---- progress ----------------------------------------------------------------------------
    def _advance(self, kind: str, res_id: str, add: int = 0, set_to=None, now=None):
        """Raise one task; returns its mission_condition entry, or None when nothing changed."""
        row = self.t.rows[kind].get(res_id)
        if not row:
            return None
        now = int(now or time.time())
        ent = self.m[kind].get(res_id)
        if not ent or not self._current(kind, ent, now):
            ent = {"score": 0, "issued_time": now, "version": (ent or {}).get("version", -1) + 1}
            if kind == "weekly":
                ent["complete_time"] = 0
            self.m[kind][res_id] = ent
        if ent["score"] >= int(row["count"]):
            return None
        new = set_to if set_to is not None else ent["score"] + add
        if new <= ent["score"]:
            return None
        ent["score"] = new
        ent["version"] = ent.get("version", 0) + 1
        out = {"res_id": res_id, "score": new, "issued_time": ent["issued_time"]}
        if kind == "weekly":
            out["complete_time"] = ent.get("complete_time", 0)
        out["condition_type"] = row["condition_type"]
        return out

    def event(self, ctype: str, add: int = 1, set_to=None, target=None, now=None) -> dict:
        """
        Advance every task of a condition type; `target` (a stage or content id) must be in the
        task's id list when it has one. Returns {daily_achievement: [...], weekly_achievement: [...]}.
        """
        out = {}
        for kind, field in (("daily", "daily_achievement"), ("weekly", "weekly_achievement")):
            for res_id, row in self.t.rows[kind].items():
                if row["condition_type"] != ctype:
                    continue
                ids = _list(row.get("opt_1_multiple_link"))
                if target is not None and ids and ctype != "KILL_FACTION__ID_SPOT" and target not in ids:
                    continue
                e = self._advance(kind, res_id, add, set_to, now)
                if e:
                    out.setdefault(field, []).append(e)
        if out:
            self.account.save()
        return out

    def replayed(self, condition: dict) -> dict:
        """Tasks reported by a replayed reply whose condition type is not computed here: +1 each."""
        out = {}
        for kind, field in (("daily", "daily_achievement"), ("weekly", "weekly_achievement")):
            for e in condition.get(field) or []:
                row = self.t.rows[kind].get(e.get("res_id"))
                if row and row["condition_type"] not in COMPUTED:
                    got = self._advance(kind, e["res_id"], 1)
                    if got:
                        out.setdefault(field, []).append(got)
        if out:
            self.account.save()
        return out

    def login(self, now=None) -> dict:
        now = int(now or time.time())
        out = self.event("DAILY_LOGIN", set_to=1, now=now)
        if self.m.get("login_day") != day_of(now):
            self.m["login_day"] = day_of(now)
            for k, v in self.event("LOGIN_DAY_STACK", add=1, now=now).items():
                out.setdefault(k, []).extend(v)
            self.account.save()
        return out

    # ---- claims ------------------------------------------------------------------------------
    def _earned(self, kind: str, now: int) -> int:
        total = 0
        for res_id, ent in self.m[kind].items():
            row = self.t.rows[kind].get(res_id)
            if not row or not self._current(kind, ent, now):
                continue
            done = ent.get("complete_time") if kind == "weekly" else ent["score"] >= int(row["count"])
            if done:
                total += int(row["point_count"])
        return min(total, DAY_POINT_MAX if kind == "daily" else WEEK_POINT_MAX)

    def _claimed(self, kind: str, now: int) -> int:
        p = self.m["points"]
        if kind == "daily":
            return p.get("day_point", 0) if p.get("day_id") == day_of(now) else 0
        return p.get("week_point", 0) if p.get("week_id") == week_of(day_of(now)) else 0

    def _rewards(self, kind: str, low: int, high: int) -> dict:
        """Change map of the point-reward rows with low < point_count <= high."""
        out = {}
        for row in self.t.point_rewards[kind]:
            if not low < int(row["point_count"]) <= high:
                continue
            for n in (1, 2):
                item, count = row.get(f"reward_{n}_link_item_id"), int(row.get(f"item_{n}_count") or 0)
                if item in (None, "-1", "none") or count <= 0:
                    continue
                if item == ACCOUNT_EXP_ITEM:
                    slot = out.setdefault("fake_items", {}).setdefault(
                        item, {"doc": {"res_id": int(item), "amount": 0}, "diff": 0, "fake_option": [item]})
                    slot["diff"] += count
                    slot["doc"]["amount"] = slot["diff"]
                    continue
                cat = "currency" if str(item).startswith("2000") else "items"
                out.setdefault(cat, {}).setdefault(str(item), {"doc": {}, "diff": 0})["diff"] += count
        return out

    def point_entity(self):
        """The cashed-in points record (absent before the first claim)."""
        p = self.m["points"]
        if not p.get("day_id") and not p.get("week_id"):
            return None
        return {"user_id": int(self.account.user_id or 0), "day_id": p.get("day_id", 0),
                "week_id": p.get("week_id", 0), "day_point": p.get("day_point", 0), "week_point": p.get("week_point", 0)}

    def _cash_in(self, kind: str, reply: dict, now: int) -> str:
        earned, claimed = self._earned(kind, now), self._claimed(kind, now)
        if earned <= claimed:
            return "no points to claim"
        p, today = self.m["points"], day_of(now)
        week_point = self._claimed("weekly", now)
        day_point = self._claimed("daily", now)
        if kind == "daily":
            day_point = earned
        else:
            week_point = earned
        p.update(day_id=today, day_point=day_point, week_id=week_of(today), week_point=week_point)
        qid = reply.get("qid")
        reply.clear()
        reply.update(res="ok", qid=qid, point_entity=self.point_entity(),
                     item_result=self._rewards(kind, claimed, earned))
        if kind == "daily":
            cond = self.event("GUIDE_DAILY_POINT_STACK", add=earned - claimed, now=now)
            if cond:
                reply["mission_condition"] = {"condition": cond}
        self.account.save()
        return ""

    def claim_daily_points(self, reply: dict, now=None) -> str:
        return self._cash_in("daily", reply, int(now or time.time()))

    def claim_weekly_points(self, reply: dict, now=None) -> str:
        return self._cash_in("weekly", reply, int(now or time.time()))

    def claim_weekly_tasks(self, reply: dict, now=None) -> str:
        now = int(now or time.time())
        new = 0
        for res_id, ent in self.m["weekly"].items():
            row = self.t.rows["weekly"].get(res_id)
            if row and self._current("weekly", ent, now) and not ent.get("complete_time") \
                    and ent["score"] >= int(row["count"]):
                ent["complete_time"] = now
                ent["version"] = ent.get("version", 0) + 1
                new += 1
        if not new:
            return "no finished weekly tasks"
        qid = reply.get("qid")
        reply.clear()
        reply.update(res="ok", qid=qid, weekly_achieve=self.entries("weekly", now))
        self.account.save()
        return ""
