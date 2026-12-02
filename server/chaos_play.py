import argparse
import contextlib
import io
import json
import random
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

CHAOS_ENTER = {"stage_component_res_id": 110000003, "is_psychosis_mode": False,
               "chaos_info": {"embody_info": {"embody_chaos_define_id": "embody_chaos_01",
                                              "embody_chaos_list_id": "embody_chaos_01_01"},
                              "chaos_id": "chaos_01", "is_psychosis_mode": False}}
BATTLE_SPOTS = {"SPOT_TYPE_BATTLE", "SPOT_TYPE_ELITE", "SPOT_TYPE_BOSS"}
PICKS = {"SELECT_CARD_GET_3", "SELECT_CARD_GET", "SELECT_CARD_COPY_3", "SELECT_CARD_R_SPARK",
         "SELECT_EQUIPMENT_GET", "COMBATANT_SPARK_SELECT"}


def make_server():
    import account
    import replay_server as rs
    tmp = Path(tempfile.mkdtemp(prefix="chaos_play_"))
    rs.STATE_FILE, rs.PARTNER_FILE, rs.LOG_DIR = tmp / "progress.json", tmp / "partners.json", tmp
    account.ACCOUNT_FILE = tmp / "account.json"
    with contextlib.redirect_stdout(io.StringIO()):
        store = rs.ReplayStore()
        store.load(rs.CAPTURES)
        server = rs.Server(store)
    return server


def actions(reply):
    res = reply.get("result") if isinstance(reply.get("result"), dict) else {}
    out = [a for a in (reply.get("actions") or []) + (res.get("actions") or []) if isinstance(a, dict)]
    return out


def credits_of(key, reply):
    if key == "chaos/enter_embody_chaos_stage":
        return (((reply.get("stage_info") or {}).get("ingame_currency") or {}).get("amount"))
    for d in (reply, reply.get("result")):
        if isinstance(d, dict) and isinstance(d.get("ingame_currency"), int):
            return d["ingame_currency"]
    return None


def hp_of(key, reply):
    from chaos import ChaosRun
    if key == "battle/battle_start":
        cache = (reply.get("snapshot") or {}).get("cache") or {}
        info = ((cache.get("battle_stage_wt") or {}).get("player") or {}).get("status", {}).get("info", {})
        return (cache.get("battle_init_wt") or {}).get("init_curhp"), info.get("S_HP")
    if key == "battle/battle_end":
        info = (((reply.get("battle_info") or {}).get("char") or {}).get("status") or {}).get("info") or {}
        return info.get("S_CURRENT_HP"), info.get("S_HP")
    if key == "safety_spot/select":
        a = next((a for a in actions(reply) if "hp" in a), None)
        if a:
            return a["hp"], a.get("max_hp")
    info = ChaosRun._player_info(reply)
    return info.get("S_CURRENT_HP"), info.get("S_HP")


def equipment_views(key, reply):
    views = []
    for d in (reply, reply.get("stage_info")):
        if isinstance(d, dict) and isinstance(d.get("equipments"), list):
            views.append(("equipments", d["equipments"]))
    if key == "battle/battle_start":
        cache = (reply.get("snapshot") or {}).get("cache") or {}
        views.append(("battle equipments", (cache.get("battle_stage_wt") or {}).get("equipments") or []))
        views.append(("battle relicMap", list(((cache.get("battle_wt") or {}).get("relicMap") or {}).values())))
    return [(name, {(e.get("char_id"), e.get("slot_type"), e.get("res_id")) for e in v if isinstance(e, dict)})
            for name, v in views]


def deck_views(key, reply):
    from collections import Counter
    views = []
    if isinstance(reply.get("cards"), list):
        views.append(("cards", Counter((c.get("res_id"), c.get("char_id")) for c in reply["cards"] if isinstance(c, dict))))
    if key == "battle/battle_start":
        w = ((reply.get("snapshot") or {}).get("cache") or {}).get("battle_wt") or {}
        cm = w.get("cardMap") or {}
        views.append(("battle cardMap", Counter((v.get("res_id"), v.get("char_id")) for v in cm.values())))
        views.append(("battle deck", Counter((cm[str(i)].get("res_id"), cm[str(i)].get("char_id"))
                                             for i in (w.get("deck_info") or {}).get("all") or [] if str(i) in cm)))
    return views


def missing_cards(own, seen, battle, rb=None):
    from collections import Counter
    from chaos_battle import battle_res

    def res(c):
        if not battle:
            return c["res_id"]
        r = battle_res(c)
        return r if rb is None or rb.can_show(r) else c["res_id"]
    want = Counter((res(c), c.get("char_id")) for c in own.values())
    return dict(want - seen)


class Player:
    def __init__(self, server, rng, trace=False):
        self.server, self.rng, self.trace = server, rng, trace
        self.state = server.play_state
        self.state["id"] = 1
        self.qid = 0

    def reset(self):
        self.step = 0
        self.problems = []
        self.battles = 0
        self.gaps = {"equipment": set(), "upgrades": set()}
        self.notes = []
        self.log = []
        self.hp = self.max = self.credits = None
        self.changes = {"hp": [], "max": [], "credits": []}
        self.equipment = {}
        self.eq_gains = 0
        self.own_cards = {}
        self.map = {}
        self.visited = []
        self.cur = None
        self.chars = [1, 2, 3]
        self.spot_info = ""

    def problem(self, key, text):
        self.problems.append(f"step {self.step} {self.spot_info} {key}: {text}")

    def send(self, group, cmd, **params):
        self.qid += 1
        self.step += 1
        key = f"{group}/{cmd}"
        msg = {"cmd": group, "qid": self.qid, "params": {"cmd": cmd, **params}}
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                reply = self.server.answer(msg, self.state)
        except Exception:
            self.problem(key, "server error\n" + traceback.format_exc(limit=4))
            return {}
        if "[srv] !" in out.getvalue():
            self.problem(key, "no recorded reply (bare ok)")
        if reply.get("res") not in (None, "ok"):
            self.problem(key, f"res = {reply.get('res')}")
        self.observe(key, params, reply)
        line = f"{self.step:4} {self.spot_info:<22} {key:<45} hp {self.hp}/{self.max} cr {self.credits} " + \
               json.dumps({k: v for k, v in params.items()}, ensure_ascii=False)[:80]
        self.log.append(line)
        if self.trace:
            print(line)
        return reply

    def track(self, name, key, value):
        old = getattr(self, name)
        if value is None or value == old:
            return
        ch = self.changes[name]
        if old is not None and len(ch) >= 2 and ch[-2][2] == value and self.step - ch[-1][0] <= 4:
            self.problem(key, f"{name} flickers {ch[-2][2]} -> {old} ({ch[-1][1]}) -> {value}")
        ch.append((self.step, key, value))
        setattr(self, name, value)

    def observe(self, key, params, reply):
        from chaos import ChaosRun
        hp, mx = hp_of(key, reply)
        for a in actions(reply):
            if a.get("type") in ("MAX_HP_UP", "DAMAGE", "HEAL") and "hp" in a:
                hp, mx = a["hp"], a.get("max_hp", mx)
            info = ((a.get("player") or {}).get("status") or {}).get("info") or {}
            if "S_CURRENT_HP" in info:
                hp, mx = info["S_CURRENT_HP"], info.get("S_HP", mx)
        if key == "battle/battle_start" and hp is not None and self.hp is not None and hp != self.hp:
            self.problem(key, f"battle starts at {hp}, run HP is {self.hp}")
        self.track("max", key, mx)
        self.track("hp", key, hp)
        if self.hp is not None and self.max is not None and not (0 <= self.hp <= self.max):
            self.problem(key, f"HP {self.hp} outside 0..{self.max}")
        self.track("credits", key, credits_of(key, reply))
        if self.credits is not None and self.credits < 0:
            self.problem(key, f"credits {self.credits} < 0")
        if key == "chaos/enter_embody_chaos_stage":
            si = reply.get("stage_info") or {}
            self.equipment = {(e.get("char_id"), e.get("slot_type")): e.get("res_id") for e in si.get("equipments") or []}
            self.chars = [c.get("id") for c in si.get("chars") or [] if isinstance(c, dict)] or self.chars
        for a in actions(reply):
            if a.get("type") == "EQUIPMENT_GET":
                for e in a.get("result_equipments") or []:
                    self.gain_equipment(key, e)
            for c in a.get("result_cards") or []:
                if isinstance(c, dict) and c.get("res_id"):
                    self.own_cards[str(c["id"])] = {**self.own_cards.get(str(c["id"]), {}), **c}
        if key == "spot_reward/select":
            e = (reply.get("reward") or {}).get("equipment")
            if isinstance(e, dict):
                if e.get("char_id") != params.get("char_index"):
                    self.problem(key, f"equipment went to {e.get('char_id')}, picked {params.get('char_index')}")
                self.gain_equipment(key, e)
        want = {(c, s, r) for (c, s), r in self.equipment.items()}
        if key == "battle/battle_start":
            from chaos_battle import integrity
            bad = [x for x in integrity(reply) if not (x.startswith("skill ") and " trigger " in x)]
            if bad:
                self.problem(key, f"battle data inconsistent: {bad[:5]}")
            from chaos_battle import battle_res
            self.battles += 1
            self.gaps["upgrades"] |= {battle_res(c) for c in self.own_cards.values()
                                      if not self.server.run_battle.can_show(battle_res(c))}
            rmap = (((reply.get("snapshot") or {}).get("cache") or {}).get("battle_wt") or {}).get("relicMap") or {}
            self.gaps["equipment"] |= {v.get("res_id") for v in rmap.values() if not v.get("cs_ids")}
        for name, seen in equipment_views(key, reply):
            if want - seen:
                self.problem(key, f"{name} lacks the run's {sorted(want - seen, key=str)}")
            extra = seen - want if name == "equipments" else set()
            if extra:
                self.problem(key, f"{name} shows equipment the run doesn't have {sorted(extra, key=str)}")
        for name, seen in deck_views(key, reply):
            lost = missing_cards(self.own_cards, seen, name.startswith("battle "), self.server.run_battle)
            if lost:
                self.problem(key, f"{name} lacks the run's cards {lost}")
        for node in ChaosRun._maps(reply):
            spots = {s.get("id"): s for s in node["spot_list"] if isinstance(s, dict)}
            if self.map and set(spots) != set(self.map):
                self.problem(key, "map differs from the run's map")
                continue
            for sid in self.visited:
                if sid in spots and not spots[sid].get("clear"):
                    self.problem(key, f"visited spot {sid} shows as not cleared")
            for sid, s in spots.items():
                if s.get("clear") and sid not in self.visited and sid != self.cur:
                    self.problem(key, f"spot {sid} shows as cleared but was never visited")

    def gain_equipment(self, key, e):
        if isinstance(e, dict) and e.get("res_id"):
            self.eq_gains += 1
            self.equipment[(e.get("char_id"), e.get("slot_type"))] = e["res_id"]

    def picks(self, reply, key):
        for _ in range(6):
            a = next((a for a in actions(reply) if not a.get("done") and a.get("type") in PICKS), None)
            if not a:
                return reply
            t = a["type"]
            if t == "SELECT_CARD_GET_3":
                reply = self.send("nonbattle", "select", select_ids=[],
                                  select_resids=[self.rng.choice(a.get("select_card_resids") or ["card_ne_00024"])])
            elif t == "SELECT_CARD_GET":
                reply = self.send("nonbattle", "select", select_ids=[self.rng.randrange(len(a.get("select_card_resids") or [0, 0, 0]))])
            elif t == "SELECT_CARD_COPY_3":
                reply = self.send("nonbattle", "select", select_ids=[self.rng.choice(a.get("select_cards") or [0])])
            elif t == "SELECT_CARD_R_SPARK":
                reply = self.send("nonbattle", "select", select_ids=[self.rng.randrange(len(a.get("r_spark_candis") or [0]))])
            elif t == "SELECT_EQUIPMENT_GET":
                char = self.rng.choice(self.chars)
                res = (a.get("select_equipment_resids") or [""])[0]
                reply = self.send("nonbattle", "select", select_ids=[], select_resids=[res], slot_id=char)
                got = [e for x in actions(reply) if x.get("type") == "EQUIPMENT_GET" for e in x.get("result_equipments") or []]
                if got and any(e.get("char_id") != char for e in got):
                    self.problem("nonbattle/select", f"equipment went to {[e.get('char_id') for e in got]}, picked {char}")
                if not got:
                    self.problem("nonbattle/select", f"picked equipment {res} for {char}, got nothing")
            elif t == "COMBATANT_SPARK_SELECT":
                chars = [c.get("id") if isinstance(c, dict) else c for c in a.get("chars") or []] or self.chars
                char = self.rng.choice(chars)
                reply = self.send("nonbattle", "select", slot_id=char)
                cards = [c for x in actions(reply) if x.get("type") == "COMBATANT_SPARK" for c in x.get("result_cards") or []]
                if not cards or any(c.get("char_id") != char for c in cards):
                    self.problem("nonbattle/select", f"Epiphany for {char} gave {[(c.get('res_id'), c.get('char_id')) for c in cards]}")
        self.problem(key, "selection never finishes")
        return reply

    def effects(self):
        return self.picks(self.send("stage", "get_nonebattle_effects"), "stage/get_nonebattle_effects")

    def enter(self):
        r = self.send("chaos", "enter_embody_chaos_stage", **CHAOS_ENTER)
        stage = (r.get("stage_info") or {}).get("stage") or {}
        self.map = {s["id"]: s for s in stage.get("spot_list") or [] if isinstance(s, dict) and "id" in s}
        self.cur = stage.get("playing_spot_id")
        self.spot_info = f"start {self.cur}"
        self.send("stage", "on_enter_stage")
        self.send("stage", "get_spot_info")
        self.send("encounter", "on_after_enter_before")
        self.send("encounter", "get_info")
        self.encounter(self.send("encounter", "get_options"))

    def fate(self):
        self.send("stage", "proc_potential_spark")
        r = self.send("stage", "proc_fate")
        found = sorted({s for s in json.dumps(r).replace('"', " ").split() if s.startswith("f_b_")})
        pick = self.rng.choice(found) if found else "f_b_012"
        self.picks(self.send("nonbattle", "select", select_resids=[pick]), "nonbattle/select")
        return self.send("encounter", "continue")

    def encounter(self, r, supply=False):
        before = (self.hp, self.max, self.credits, dict(self.equipment), self.eq_gains)
        chosen = []
        for _ in range(80):
            res = r.get("result") if isinstance(r.get("result"), dict) else {}
            step = res.get("step")
            acts = [a.get("type") for a in (res.get("info") or {}).get("actions") or [] if isinstance(a, dict)]
            if step == 1 and res.get("options"):
                opt = self.rng.choice(res["options"])
                chosen.append(opt)
                oid = opt.get("id")
                self.send("encounter", "roll_dice", info={"select_id": oid})
                if str(oid).startswith("i_"):
                    r = self.send("encounter", "play_interactor", info={"id": oid})
                else:
                    r = self.send("encounter", "select_option", info={"select_id": oid})
                r = self.picks(r, "encounter/select_option")
            elif step == 2 and "proc_fate" in acts:
                r = self.fate()
            elif step == 2 and "reward" in acts:
                self.picks(self.send("encounter", "play_reward"), "encounter/play_reward")
                r = self.send("encounter", "continue")
            elif step == 2 and "battle" in acts:
                self.send("encounter", "play_battle")
                self.send("battle", "battle_start")
                self.send("battle", "end_of_turn", turn=1, battle_hash=[1, 0, 0])
                self.send("battle", "next_encounter")
                r = self.send("encounter", "next_encounter")
                if (r.get("result") or {}).get("step") in (0, None):
                    r = self.send("encounter", "get_options")
            elif step == 2 and "encounter" in acts:
                self.send("encounter", "next_encounter")
                r = self.send("encounter", "get_options")
            elif step == 2:
                r = self.send("encounter", "continue")
            elif step == 0:
                r = self.send("encounter", "get_options")
            elif step == 3:
                self.send("encounter", "select_end")
                self.send("world", "get_floor_info")
                if supply:
                    self.send("encounter", "report_reward")
                    self.send("chaos_report_reward", "get_chaos_reward_info")
                    self.send("chaos_report_reward", "get_chaos_week_reward")
                break
            else:
                self.problem("encounter", f"unexpected step {step} {acts}")
                break
        else:
            self.problem("encounter", "encounter never ends")
        self.send("encounter", "exit_encounter")
        self.effects()
        self.check_options(chosen, before)

    def check_options(self, chosen, before):
        hp0, max0, cr0, eq0, gains0 = before
        rewards = [x for o in chosen for grp in o.get("succ_rewards") or [] for x in grp if isinstance(x, dict)]
        kinds = {x.get("type") for x in rewards}
        names = [o.get("id") for o in chosen]
        if any(o.get("fail_rewards") or o.get("target_dice_value") for o in chosen):
            self.notes.append(f"{self.spot_info} {names}: dice option, not checked")
            return
        credit = sum(int(x.get("value") or 0) for x in rewards if x.get("type") == "CREDIT_VALUE")
        sold = any(k in eq0 and eq0[k] != v for k, v in self.equipment.items())
        if kinds <= {"CREDIT_VALUE", "HP_PCT", "MAX_HP_PCT", "COMBATANT_SPARK_SELECT", "COMBATANT_SPARK_RANDOM",
                     "EQUIPMENT_RANDOM", "EQUIPMENT_PRE_RANDOM", "EQUIPMENT_ID", "STAGE_PARAMETER_ADD"} and cr0 is not None:
            want = cr0 + credit
            if (self.credits != want) if not sold else (self.credits < want):
                self.problem("encounter", f"{names}: credits {cr0} -> {self.credits}, options give {credit:+}")
        if kinds & {"HP_PCT"} and not kinds & {"MAX_HP_PCT", "EQUIPMENT_RANDOM", "EQUIPMENT_PRE_RANDOM", "EQUIPMENT_ID"} \
                and hp0 is not None and self.max == max0:
            pct = sum(int(x.get("value") or 0) for x in rewards if x.get("type") == "HP_PCT")
            want = max(0, min(max0, hp0 + int(max0 * pct / 100)))
            if abs(self.hp - want) > 1:
                self.problem("encounter", f"{names}: HP {hp0} -> {self.hp}, {pct:+}% of {max0} gives {want}")
        if kinds & {"EQUIPMENT_RANDOM", "EQUIPMENT_PRE_RANDOM", "EQUIPMENT_ID"} and self.eq_gains == gains0:
            self.problem("encounter", f"{names}: an equipment option gave no equipment")

    def battle(self, boss):
        self.send("battle", "battle_start")
        self.send("battle", "end_of_turn", turn=1, battle_hash=[1, 0, 0])
        self.send("battle", "battle_end", game_result="BATTLE_RESULT_TYPE_REWARD", finished_condition="default2")
        self.send("spot_reward", "get_drop_item")
        self.send("world", "get_floor_info")
        r = self.send("spot_reward", "get")
        self.effects()
        for entry in (r.get("reward_info") or {}).get("info") or []:
            i = entry.get("index")
            kinds = [x.get("type") for x in entry.get("reward") or []]
            cr0 = self.credits
            if "INGAME_CURRENCY" in kinds:
                self.send("spot_reward", "get_ingame_currency", index=i)
                value = sum(int(x.get("value") or 0) for x in entry["reward"] if x.get("type") == "INGAME_CURRENCY")
                if cr0 is not None and self.credits != cr0 + value:
                    self.problem("spot_reward/get_ingame_currency", f"credits {cr0} -> {self.credits}, reward is {value}")
            elif "RESOLVE_SPARKS" in kinds:
                self.picks(self.send("spot_reward", "resolve_sparks", index=i), "spot_reward/resolve_sparks")
            elif "card_copy" in kinds:
                self.picks(self.send("spot_reward", "get_card_copy", index=i), "spot_reward/get_card_copy")
            elif "EQUIPMENT" in kinds:
                if self.rng.random() < 0.7:
                    self.send("spot_reward", "select", index=i, slot_index=self.rng.randrange(len(kinds)),
                              change_relic_resid="", char_index=self.rng.choice(self.chars))
                else:
                    self.send("spot_reward", "discard", index=i)
                    value = int(entry.get("discard_currency") or 0)
                    if cr0 is not None and self.credits != cr0 + value:
                        self.problem("spot_reward/discard", f"credits {cr0} -> {self.credits}, discard gives {value}")
            else:
                self.notes.append(f"{self.spot_info}: reward {kinds} skipped")
                continue
            self.effects()
        if boss:
            self.send("chaos_report_reward", "battle_report_reward")
            self.send("chaos_report_reward", "get_chaos_reward_info")
            self.send("chaos_report_reward", "get_chaos_week_reward")
            self.send("stage", "clear_stage")
        else:
            self.send("battle", "reward_complete")
            self.effects()

    def rest(self):
        self.send("safety_spot", "enter")
        hp0, max0 = self.hp, self.max
        if self.rng.random() < 0.5:
            self.send("safety_spot", "select", ability_type=0, ability_id="safety_ability_rest", force=False)
            want = min(max0, hp0 + max0 * 20 // 100)
            if self.hp != want:
                self.problem("safety_spot/select", f"rest: HP {hp0} -> {self.hp}, 20% of {max0} gives {want}")
        else:
            r = self.send("safety_spot", "select", ability_type=1, ability_id="safety_ability_training", force=False)
            self.picks(r, "safety_spot/select")
        self.effects()
        self.send("safety_spot", "exit")
        self.send("world", "get_floor_info")

    def play(self):
        self.reset()
        self.enter()
        path = []
        for _ in range(40):
            if self.cur is not None and self.cur not in self.visited:
                self.visited.append(self.cur)
            nxt = [n for n in (self.map.get(self.cur) or {}).get("next_spot_id") or [] if n in self.map]
            if not nxt:
                break
            sid = self.rng.choice(nxt)
            kind = self.map[sid].get("type")
            path.append(f"{sid}:{kind.replace('SPOT_TYPE_', '').lower()}")
            self.cur = sid
            self.spot_info = f"spot {sid} {kind.replace('SPOT_TYPE_', '').lower()}"
            r = self.send("stage", "enter_spot", info={"spot_id": sid})
            self.picks(r, "stage/enter_spot")
            if kind in BATTLE_SPOTS:
                self.battle(kind == "SPOT_TYPE_BOSS")
                if kind == "SPOT_TYPE_BOSS":
                    break
            elif kind == "SPOT_TYPE_SAFETY":
                self.rest()
            else:
                self.encounter(self.send("encounter", "get_options"), supply=kind == "SPOT_TYPE_SUPPLY")
        else:
            self.problem("map", "run never reaches the boss")
        if not path or "boss" not in path[-1]:
            self.problem("map", f"run ended at {path[-1:]} without the boss")
        return path


def main():
    ap = argparse.ArgumentParser(description="Play whole Chaos runs against the server and check every reply.")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--trace", action="store_true", help="print every request with HP and credits")
    ap.add_argument("--log", help="write each run's request log to this folder")
    args = ap.parse_args()
    server = make_server()
    total = 0
    for n in range(args.runs):
        seed = args.seed + n
        player = Player(server, random.Random(seed), args.trace)
        path = player.play()
        total += len(player.problems)
        print(f"run {n + 1} (seed {seed}): {len(player.log)} requests, HP {player.hp}/{player.max}, "
              f"credits {player.credits}, {len(player.equipment)} equipment, {len(player.own_cards)} gained cards")
        print("  path: " + " ".join(path))
        for p in player.problems:
            print("  FAIL " + p)
        if player.gaps["upgrades"]:
            print(f"  known: upgraded cards shown as before the upgrade (not buildable): {sorted(player.gaps['upgrades'])}")
        if player.gaps["equipment"]:
            print(f"  known: equipment in battle without its effect (no recorded battle has it): {sorted(player.gaps['equipment'])}")
        for x in player.notes:
            print("  note " + x)
        if args.log:
            Path(args.log).mkdir(parents=True, exist_ok=True)
            (Path(args.log) / f"run-{seed}.txt").write_text("\n".join(player.log + [""] + player.problems), encoding="utf-8")
    print(f"{args.runs} runs, {total} problems")
    return 1 if total else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
