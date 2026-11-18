"""
Checks the mailbox, account level rewards and supporter level-up.

Offline (always):
  - guide_level_reward for levels 2-10 equals the recorded get_account_reward (id 2, reward_get_list 10)
  - the seeds: the last mail list with the deletes and claims after it, reward_last_lv after the
    recorded claim, supporter EXP after the recorded level-ups
  - a coupon mail: listed, mail_exist true, received once (500 crystals), then mail_exist false;
    bookmark, read and delete
With --port (a running server; writes server/state/account.json):
  - get_mail_list / get_mail_exist from the account; a received mail pays nothing again
  - get_account_reward pays the levels not claimed yet, then is refused
  - a supporter level-up adds 500 EXP for one rare supporter material and costs 150 gold

Usage: python -I server/mail_test.py [--port 13702]
"""

import argparse
import asyncio
import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import mail  # noqa: E402

NOW = 1794981930


class FakeAccount:
    def __init__(self, mails):
        self.data = {"mails": mails}

    @staticmethod
    def _category_of(res_id):
        return "currencies" if str(res_id)[:2] in ("20", "21") else "items"

    def save(self):
        pass


def recorded(store, key):
    """(params, reply) of every captured exchange of `key`, in capture order."""
    return [(json.loads(sig), reply) for (k, sig), reply in store.exact.items() if k == key]


def offline() -> dict:
    checks = {}
    from account import Tables
    from replay_server import CAPTURES, ReplayStore
    t = Tables()
    want = collections.Counter()
    for level in range(2, 11):
        for item, count in t.level_reward[level]:
            want[item] += count
    store = ReplayStore()
    store.load(CAPTURES)
    claims = recorded(store, "account/get_account_reward")
    got = {i: v["diff"] for cat in claims[0][1]["item_result"].values() for i, v in cat.items()} if claims else {}
    checks["level rewards 2-10 equal the recorded claim"] = bool(got) and got == dict(want)
    checks["level reward currencies 2100001/2100002 count as currencies"] = \
        "2100001" in claims[0][1]["item_result"]["currency"] and FakeAccount._category_of(2100001) == "currencies"

    seed = {m["id"]: m for m in store.mail_seed or []}
    checks["mail seed: deleted mail gone"] = "543185154" not in seed and "543185155" in seed
    checks["mail seed: claimed coupons received"] = all(seed.get(i, {}).get("status") == mail.RECEIVED
                                                       for i in ("543611258", "543611546", "543611509", "543611471"))
    checks["reward_last_lv seed is 10"] = store.reward_last_lv == 10
    # recorded level-ups of 2978261321 / 2978264028 to 500 EXP: after the newest login, or already in it
    login_sups = {c["id"]: c for c in store.by_key["load/user"]["characters"] if "id" in c}
    checks["supporter level-ups seeded (500 EXP)"] = all(
        max(store.sup_updates.get(i, {}).get("exp", 0), login_sups.get(i, {}).get("exp", 0)) >= 500
        for i in (2978261321, 2978264028))

    coupon = {"id": "9", "res_id": "mail_coupon_reward", "items": {"2000004": 500}, "duration": 2592000,
              "status": 0, "bookmark": 0, "createAt": NOW - 10, "updateAt": NOW - 10, "receivedAt": 0}
    old = {**coupon, "id": "8", "status": 2, "createAt": NOW - 999, "items": {"3100022": 1}}
    acc = FakeAccount([old, coupon])
    box = mail.Mailbox(acc)
    r = {"qid": 1}
    box.handle("mail/get_mail_list", {}, r)
    checks["list: newest first"] = [m["id"] for m in r["mails"]] == ["9", "8"]
    r = {"qid": 2}
    box.handle("mail/get_mail_exist", {}, r)
    checks["exist: true with an unclaimed coupon"] = r["mail_exist"] is True
    r = {"qid": 3}
    box.handle("mail/receive_mails", {"mail_ids": [9, 8]}, r)
    checks["receive: 500 crystals, only the unclaimed mail"] = r["item_result"] == \
        {"currency": {"2000004": {"doc": {}, "diff": 500}}} and r["received_mail_ids"] == ["9"]
    r = {"qid": 4}
    box.handle("mail/receive_mails", {"mail_ids": [9]}, r)
    checks["receive again: nothing"] = r["item_result"] == {} and r["received_mail_ids"] == []
    r = {"qid": 5}
    box.handle("mail/get_mail_exist", {}, r)
    checks["exist: false after receiving"] = r["mail_exist"] is False
    box.handle("mail/bookmark_mail", {"mail_id": 8, "bookmark": 1}, {"qid": 6})
    checks["bookmark"] = acc.data["mails"][0]["bookmark"] == 1
    r = {"qid": 7}
    box.handle("mail/delete_mails", {"mail_ids": [8]}, r)
    checks["delete"] = r["deleted_mail_ids"] == ["8"] and [m["id"] for m in acc.data["mails"]] == ["9"]
    return checks


async def online(port: int) -> dict:
    from progress_test import call, session
    checks = {}
    async with session(port) as ws:
        await ws.recv()
        u = await call(ws, 1, "load", cmd="user", world_id="world_live_asia")
        user = u["user"]
        sups = {c["id"]: c for c in u["characters"] if "id" in c}
        gold0 = int(u["currencies"]["2000001"]["amount"])
        ml = await call(ws, 2, "mail", cmd="get_mail_list")
        ex = await call(ws, 3, "mail", cmd="get_mail_exist")
        checks["mail list: listed, exist matches"] = isinstance(ml.get("mails"), list) and ex["mail_exist"] == any(
            m["status"] != 2 and m.get("items") for m in ml["mails"])
        done = [int(m["id"]) for m in ml["mails"] if m["status"] == 2]
        if done:
            r = await call(ws, 4, "mail", cmd="receive_mails", mail_ids=done[:1])
            checks["received mail pays nothing again"] = r.get("item_result") == {} and r["received_mail_ids"] == []
        r1 = await call(ws, 5, "account", cmd="get_account_reward", id=user["reward_last_lv"] + 1)
        r2 = await call(ws, 6, "account", cmd="get_account_reward", id=user["reward_last_lv"] + 1)
        if user["lv"] > user["reward_last_lv"]:
            checks[f"level rewards {user['reward_last_lv'] + 1}-{user['lv']} paid"] = r1.get("res") == "ok" \
                and r1["reward_get_list"] == user["lv"] and r1["item_result"]
        checks["level rewards: then refused"] = r2.get("res") == "error"
        u2 = await call(ws, 7, "load", cmd="user", world_id="world_live_asia")
        checks["login: reward_last_lv is the level"] = u2["user"]["reward_last_lv"] == user["lv"]
        sid = 2978261321 if 2978261321 in sups else next(iter(sups))
        gold1 = int(u2["currencies"]["2000001"]["amount"])
        r = await call(ws, 8, "character", cmd="level_up", char_id=sid, is_supporter=True,
                       use_item_info=[{"item_res_id": 3100022, "use_count": 1}])
        checks["supporter level-up: +500 EXP"] = r["character"]["id"] == sid and \
            r["character"]["exp"] == sups[sid]["exp"] + 500
        checks["supporter level-up: -150 gold"] = r["dec_result"]["currency"]["2000001"]["doc"]["amount"] == gold1 - 150
        u3 = await call(ws, 9, "load", cmd="user", world_id="world_live_asia")
        sup3 = next(c for c in u3["characters"] if c.get("id") == sid)
        checks["login: supporter EXP kept"] = sup3["exp"] == sups[sid]["exp"] + 500
        checks["gold went up by the level rewards first"] = gold1 >= gold0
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
