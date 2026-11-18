"""
Checks the account state against a running server (default port 13702):
Simulation stamina cost, level-up EXP/material/gold, replayed costs accumulating,
and values surviving a reconnect.

Note: writes server/state/account.json; back it up first if it matters.
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from progress_test import call, session  # noqa: E402

STAMINA, GOLD, GEM_LIKE, EXP_ITEM, CHAR = 2000002, 2000001, 2000004, 3100002, 1056


def currency(lobby, res_id):
    return next(c["amount"] for c in lobby["currencies"] if c["res_id"] == res_id)


async def snapshot(ws, qid):
    user = await call(ws, qid, "load", cmd="user", world_id="world_live_asia")
    items = await call(ws, qid + 1, "item", cmd="get_item_list")
    return {
        "stamina": user["currencies"][str(STAMINA)]["amount"],
        "gold": user["currencies"][str(GOLD)]["amount"],
        "gem": user["currencies"][str(GEM_LIKE)]["amount"],
        "exp_item": next((i["amount"] for i in items["items"] if i["res_id"] == EXP_ITEM), 0),
        "char_exp": next(c["exp"] for c in user["characters"] if c["res_id"] == CHAR and "id" not in c),
    }


async def run(port):
    checks = {}
    async with session(port) as ws:
        await ws.recv()
        before = await snapshot(ws, 1)
        print("before:", before)

        r = await call(ws, 10, "simulation", cmd="enter_savedata_stage", res_id="growth_c_exp_1",
                       drop_count=3, savedata_team_idx=1, is_boss_mode=False)
        chg = r["dec_result"]["currency"][str(STAMINA)]
        checks["sim: stamina diff = -60"] = chg["diff"] == -60
        checks["sim: doc shows new stamina"] = chg["doc"]["amount"] == before["stamina"] - 60

        lobby = await call(ws, 11, "lobby", cmd="lobby_update", from_title=False)
        checks["lobby: stamina reduced"] = currency(lobby, STAMINA) == before["stamina"] - 60
        # that growth_c_exp_1 x3 entry is still open: its drops and clear reward
        d = await call(ws, 30, "spot_reward", cmd="get_drop_item")
        drops = d["drop_item_result"]
        checks["sim drops: 3 runs x 3 slots"] = len(drops) == 9 and {e["cur_drop_count"] for e in drops} == {1, 2, 3}
        checks["sim drops: amounts in table range"] = all(
            (e["id"] == 3100001 and 3 <= e["amount"] <= 4) or (e["id"] == 3100002 and 2 <= e["amount"] <= 3)
            or (e["id"] == GOLD and e["amount"] == 1000) for e in drops)
        c = await call(ws, 31, "stage", cmd="clear_stage", is_emergency_exit=False, is_accel_skip=False)
        got = c["return_info"]["result_reward_drop_item"]
        gold_after_clear = got["currency"][str(GOLD)]["doc"]["amount"]
        checks["sim clear: gold +3000"] = got["currency"][str(GOLD)]["diff"] == 3000 and gold_after_clear == before["gold"] + 3000
        exp_drop = got["items"][str(EXP_ITEM)]["diff"]
        before["gold"] += 3000
        before["exp_item"] += exp_drop

        g = await call(ws, 32, "simulation", cmd="enter_savedata_stage", res_id="growth_gold_1",
                       drop_count=2, savedata_team_idx=1, is_boss_mode=False)
        await call(ws, 33, "spot_reward", cmd="get_drop_item")
        c = await call(ws, 34, "stage", cmd="clear_stage", is_emergency_exit=False, is_accel_skip=False)
        checks["gold stage x2: +16000 gold only"] = c["return_info"]["result_reward_drop_item"] == {
            "currency": {str(GOLD): c["return_info"]["result_reward_drop_item"]["currency"][str(GOLD)]}} and \
            c["return_info"]["result_reward_drop_item"]["currency"][str(GOLD)]["diff"] == 16000
        before["gold"] += 16000
        before["stamina"] -= 40
        await call(ws, 35, "simulation", cmd="enter_savedata_stage", res_id="growth_gold_1",
                   drop_count=1, savedata_team_idx=1, is_boss_mode=False)
        c = await call(ws, 36, "stage", cmd="clear_stage", is_emergency_exit=True, is_accel_skip=False)
        checks["retreat: no reward"] = c["return_info"]["result_reward_drop_item"] == {}
        before["stamina"] -= 20

        r = await call(ws, 12, "character", cmd="level_up", char_id=CHAR,
                       use_item_info=[{"item_res_id": EXP_ITEM, "use_count": 1}], is_supporter=False)
        checks["level_up: character exp +500"] = r["character"]["exp"] == before["char_exp"] + 500
        checks["level_up: item -1"] = r["dec_result"]["items"][str(EXP_ITEM)]["doc"]["amount"] == before["exp_item"] - 1
        checks["level_up: gold -150"] = r["dec_result"]["currency"][str(GOLD)]["doc"]["amount"] == before["gold"] - 150
        checks["level_up: changes carry rarity"] = "rarity" in r["dec_result"]["items"][str(EXP_ITEM)]

        for q in (13, 14):   # replayed purchase: its recorded cost must apply twice
            r = await call(ws, q, "shop", cmd="buy", product_id="gacha_ticket_1", price_type="ITEM", amount=1,
                           transaction_id="")
        diff = r["dec_result"]["currency"][str(GEM_LIKE)]["diff"]
        checks["shop x2: cost accumulates"] = r["dec_result"]["currency"][str(GEM_LIKE)]["doc"]["amount"] == before["gem"] + 2 * diff

        # stamina refills
        lobby = await call(ws, 20, "lobby", cmd="lobby_update", from_title=False)
        st = next(c for c in lobby["currencies"] if c["res_id"] == STAMINA)
        r = await call(ws, 21, "item", cmd="recharge_item", recharge_id="recharge_2", count=1)
        checks["recharge_2: +60 stamina"] = r["item_result"]["currency"][str(STAMINA)]["doc"]["amount"] == st["amount"] + 60
        checks["recharge_2: costs 50 crystals"] = r["dec_result"]["currency"][str(GEM_LIKE)]["diff"] == -50
        checks["recharge_2: recharge_entity counts today's uses"] = r.get("recharge_entity", {}).get("count", 0) >= 1
        if st.get("over_amount", 0) >= 1:
            r = await call(ws, 22, "item", cmd="recharge_item", recharge_id="recharge_8", count=1)
            doc = r["item_result"]["currency"][str(STAMINA)]["doc"]
            checks["recharge_8: +1 stamina from overflow"] = (doc["amount"] == st["amount"] + 61
                                                             and doc["over_amount"] == st["over_amount"] - 1)
        expected_stamina = st["amount"] + 60 + (1 if st.get("over_amount", 0) >= 1 else 0)

    async with session(port) as ws:
        await ws.recv()
        after = await snapshot(ws, 1)
        print("after reconnect:", after)
        checks["persist: stamina"] = after["stamina"] == expected_stamina
        checks["persist: char exp"] = after["char_exp"] == before["char_exp"] + 500
        checks["persist: exp item"] = after["exp_item"] == before["exp_item"] - 1
        checks["persist: gold"] = after["gold"] == before["gold"] - 150
        checks["persist: crystals"] = after["gem"] == before["gem"] + 2 * diff - 50

    for name, ok in checks.items():
        print(("ok   " if ok else "FAIL ") + name)
    return all(checks.values())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=13702)
    ok = asyncio.run(run(ap.parse_args().port))
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
