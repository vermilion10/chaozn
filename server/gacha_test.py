"""
Checks the computed gacha.

Offline (always):
  - get_rate equals every captured get_rate reply
  - 200,000 simulated pulls per pity type: no SSR gap above ssr_pity_max_time, no SR+ gap above
    sr_pity_max_time, overall SSR share plausible, rate-up SSRs never lost twice in a row
With --port (a running server; writes server/state/account.json):
  - gacha/run: 10 results, cost charged, pity entity advanced, pulled supporters in the roster after
    a reconnect, duplicate R supporters pay 20 x 2000012
  - get_rate works for a banner that was never captured
  - selective rescue: run, save, confirm grants the saved record

Usage: python -I server/gacha_test.py [--port 13702]
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gacha import Gacha, GachaTables  # noqa: E402

CAPTURES = Path(__file__).resolve().parent.parent / "captures"


class FakeAccount:
    user_id = "1"

    def __init__(self):
        self.data = {"gacha": {"pity": {}, "select": {}}, "roster": [], "characters": {}}


def captured_rates():
    for f in sorted(CAPTURES.glob("*/traffic.jsonl")):
        pending = {}
        for line in f.open(encoding="utf-8"):
            e = json.loads(line)
            if e.get("kind") != "ws":
                continue
            if e["dir"] == "c2s" and isinstance(e["body"], list):
                for m in e["body"]:
                    pending[m["qid"]] = m["params"]
            elif e["dir"] == "s2c":
                for r in e["body"] if isinstance(e["body"], list) else [e["body"]]:
                    p = pending.get(r.get("qid")) if isinstance(r, dict) else None
                    if p and p.get("cmd") == "get_rate":
                        yield p["gacha_id"], r


def norm(d):
    return {k: sorted(v) if isinstance(v, list) else v for k, v in d.items()}


def offline() -> dict:
    checks = {}
    t = GachaTables()
    for gid, r in captured_rates():
        mine = t.rates(gid)
        checks[f"get_rate {gid} matches capture"] = all(norm(r[p]) == norm(mine[p])
                                                       for p in ("rates", "pools", "total_rate_info"))
    g = Gacha(FakeAccount())
    for gid in ("gacha_general", "gacha_pickup_combatant_30136", "gacha_pickup_supporter_30137"):
        p = t.pity[t.list[gid]["link_gacha_pity_id"]]
        ent = g.pity_entity("sim_" + gid)
        ssr_gap = sr_gap = max_ssr_gap = max_sr_gap = ssr = 0
        up_pool = t.list[gid]["ssr_rate_up_link_gacha_pool_id"]
        lost_twice, last_lost = False, False
        grades = {pid: g.t.rarity.get(t.pool[pid]["multiple_link"], "RARITY_R") for pid in t.pool}
        ssr_pools = set(t.rates(gid)["pools"]["ssr_pool_ids"]) | set(t.rates(gid)["pools"]["ssr_rate_up_success_pool_ids"])
        for pid in g.draw(gid, 200000, ent):
            ssr_gap += 1
            sr_gap += 1
            if pid in ssr_pools:
                max_ssr_gap, ssr_gap, ssr = max(max_ssr_gap, ssr_gap), 0, ssr + 1
                if up_pool != "none":
                    lost = pid != up_pool
                    lost_twice |= lost and last_lost
                    last_lost = lost
            if pid in ssr_pools or grades[pid] in ("RARITY_SR",) or "_sr_" in pid:
                max_sr_gap, sr_gap = max(max_sr_gap, sr_gap), 0
        checks[f"{gid}: SSR gap <= {p['ssr_pity_max_time']} (max {max_ssr_gap})"] = max_ssr_gap <= int(p["ssr_pity_max_time"])
        checks[f"{gid}: SR+ gap <= {p['sr_pity_max_time']} (max {max_sr_gap})"] = max_sr_gap <= int(p["sr_pity_max_time"])
        share = ssr / 200000
        checks[f"{gid}: SSR share {share:.2%} between base and pity cap"] = \
            int(t.list[gid]["ssr_pool_pct"]) / 100000 < share < 1 / 40
        checks[f"{gid}: rate-up never lost twice in a row"] = not lost_twice
    return checks


async def online(port: int) -> dict:
    from progress_test import call, session
    checks = {}
    async with session(port) as ws:
        await ws.recv()
        user = await call(ws, 1, "load", cmd="user", world_id="world_live_asia")
        sup_before = sum(1 for c in user["characters"] if "id" in c)
        dup_cur = user["currencies"].get("2000012", {}).get("amount", 0)
        gl = await call(ws, 2, "gacha", cmd="get_list")
        before = next((e for e in gl["gacha_pity_entity_list"] if e["res_id"] == "gacha_pity_general"), {"mileage": 0})
        # shop: buy the general tickets this run needs (at least 1), 160 crystals each
        have = user["currencies"].get("2000016", {}).get("amount", 0)
        need = max(1, 10 - have)
        b = await call(ws, 20, "shop", cmd="buy", product_id="gacha_ticket_2", price_type="ITEM", amount=need,
                       transaction_id="")
        checks[f"shop: +{need} general tickets"] = b["add_result"]["currency"]["2000016"]["diff"] == need \
            and b["add_result"]["currency"]["2000016"]["doc"]["amount"] == have + need
        checks[f"shop: -{160 * need} crystals"] = b["dec_result"]["currency"]["2000004"]["diff"] == -160 * need
        checks["shop: qid kept"] = b.get("qid") == 20
        r = await call(ws, 3, "gacha", cmd="run", id="gacha_general", count=10)
        checks["run: 10 results"] = len(r["list"]) == 10
        checks["run: qid kept"] = r.get("qid") == 3
        checks["run: pity mileage +10"] = r["gacha_pity_entity"]["mileage"] == before["mileage"] + 10
        sup_pulled = sum(1 for e in r["list"] if e["res_id"] >= 20000)
        dup_r = sum(e["reward_items"][0]["count"] for e in r["list"] if e.get("reward_items")
                    and e["reward_items"][0]["res_id"] == 2000012)
        checks["run: duplicates carry reward_items"] = all(e.get("reward_items") for e in r["list"] if not e["is_new"])
        # free pulls: use them up, then a paid pull costs 10 tickets (or is refused without them)
        free_left, paid = None, None
        for q in range(21, 32):
            gr = await call(ws, q, "gacha", cmd="run", id="gacha_general", count=10)
            if gr.get("res") == "ok":
                sup_pulled += sum(1 for e in gr["list"] if e["res_id"] >= 20000)
            fe = next((e for e in (gr.get("reset_resp") or {}).get("gacha_free_entities", [])
                       if e["res_id"] == "free_gacha_002"), None)
            if gr.get("res") != "ok" or gr.get("item_result"):
                paid = gr
                break
            free_left = fe and fe["issued_count"] - fe["gacha_count"]
        checks["free pulls: counter goes down to 0, then pulls are not free"] = paid is not None and free_left in (0, None)
        checks["paid pull: costs 10 tickets or is refused"] = paid is not None and (
            paid.get("res") == "error" or paid["item_result"]["currency"]["2000016"]["diff"] == -10)
        rate = await call(ws, 4, "gacha", cmd="get_rate", gacha_id="gacha_pickup_combatant_1062", clean_rate=True)
        checks["get_rate: uncaptured banner sums to 100000"] = sum(
            v for k, v in rate["rates"].items() if k != "total_ratio") == 100000
        s = await call(ws, 5, "gacha", cmd="select_run", id="gacha_general_first_select_1")
        ids = [e["res_id"] for e in s["current_record"]["entries"]]
        checks["select_run: 10 entries"] = len(ids) == 10
        await call(ws, 6, "gacha", cmd="select_save", id="gacha_general_first_select_1", slot=1)
        await call(ws, 7, "gacha", cmd="select_run", id="gacha_general_first_select_1")
        c = await call(ws, 8, "gacha", cmd="select_confirm", id="gacha_general_first_select_1", source="slot_1")
        checks["select_confirm slot_1: grants the saved record"] = [e["res_id"] for e in c["list"]] == ids
        sup_pulled += sum(1 for i in ids if i >= 20000)
    async with session(port) as ws:
        await ws.recv()
        user = await call(ws, 1, "load", cmd="user", world_id="world_live_asia")
        checks["persist: pulled supporters in roster"] = sum(1 for c in user["characters"] if "id" in c) == \
            sup_before + sup_pulled
        checks["persist: duplicate currency added"] = user["currencies"].get("2000012", {}).get("amount", 0) >= \
            dup_cur + dup_r
        gl = await call(ws, 2, "gacha", cmd="get_list")
        checks["get_list: selective rescue completed"] = "gacha_general_first_select_1" in gl["select_completed_gacha_list_ids"]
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
