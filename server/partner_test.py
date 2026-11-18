"""
Checks supporter assignment against a running server (default port 13702):
equip, move the same supporter to another combatant, and see the links at login.

Note: writes server/state/partners.json; back it up first if it matters.
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from progress_test import call, session  # noqa: E402

SUPPORTER = 2976006339   # a 20026 supporter instance from the captured roster


def link_of(chars, res_id=None, sid=None):
    for c in chars:
        if (sid is not None and c.get("id") == sid) or (res_id is not None and c.get("res_id") == res_id and "id" not in c):
            return c.get("partner_id"), c.get("version")
    return "absent", None


async def run(port):
    checks = {}
    async with session(port) as ws:
        await ws.recv()
        r1 = (await call(ws, 1, "character", cmd="set_partner", a_combatant_res_id=1056, b_supporter_id=None,
                         a_prime_combatant_res_id=None, b_prime_supporter_id=SUPPORTER))["characters"]
        checks["equip: supporter -> 1056"] = link_of(r1, sid=SUPPORTER)[0] == 1056
        checks["equip: 1056 -> supporter"] = link_of(r1, res_id=1056)[0] == SUPPORTER
        v1 = link_of(r1, sid=SUPPORTER)[1]
        r2 = (await call(ws, 2, "character", cmd="set_partner", a_combatant_res_id=1050, b_supporter_id=None,
                         a_prime_combatant_res_id=None, b_prime_supporter_id=SUPPORTER))["characters"]
        checks["move: supporter -> 1050"] = link_of(r2, sid=SUPPORTER)[0] == 1050
        checks["move: 1050 -> supporter"] = link_of(r2, res_id=1050)[0] == SUPPORTER
        checks["move: 1056 unlinked"] = link_of(r2, res_id=1056)[0] is None
        checks["move: version increased"] = (link_of(r2, sid=SUPPORTER)[1] or 0) > (v1 or 0)
        r3 = await call(ws, 3, "character", cmd="level_up", char_id=1050,
                        use_item_info=[{"item_res_id": 3100002, "use_count": 1}], is_supporter=False)
        checks["level_up returns 1050 with link"] = (r3["character"].get("res_id") == 1050
                                                    and r3["character"].get("partner_id") == SUPPORTER)
    async with session(port) as ws:
        await ws.recv()
        chars = (await call(ws, 1, "load", cmd="user", world_id="world_live_asia"))["characters"]
        checks["login: 1050 linked"] = link_of(chars, res_id=1050)[0] == SUPPORTER
        checks["login: supporter linked"] = link_of(chars, sid=SUPPORTER)[0] == 1050
        checks["login: 1056 free"] = link_of(chars, res_id=1056)[0] is None
        # 1009's link as the captures leave it (newest login, then any later set_partner)
        from replay_server import CAPTURES, ReplayStore
        store = ReplayStore()
        store.load(CAPTURES)
        checks["login: captured 1009 link kept"] = link_of(chars, res_id=1009)[0] == store.partner_seed.get("1009")
        # remove_partner (the game's "remove" button): both sides unlinked, kept at the next login
        r4 = await call(ws, 2, "character", cmd="remove_partner", combatant_res_id=1050, supporter_id=SUPPORTER)
        checks["remove: reply ok with both entities"] = r4.get("res") == "ok" and             link_of(r4["characters"], res_id=1050)[0] is None and link_of(r4["characters"], sid=SUPPORTER)[0] is None
    async with session(port) as ws:
        await ws.recv()
        chars = (await call(ws, 1, "load", cmd="user", world_id="world_live_asia"))["characters"]
        checks["remove: login shows 1050 without a supporter"] = link_of(chars, res_id=1050)[0] is None
    for name, ok in checks.items():
        print(("ok   " if ok else "FAIL ") + name)
    return all(checks.values())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=13702)
    ok = asyncio.run(run(ap.parse_args().port))
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
