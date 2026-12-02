"""
CZN replay server.

Answers the game client with responses recorded in captures/*/traffic.jsonl.
It speaks the real transport (TLS WebSocket on :13701, path /api/, subprotocol game-v1), so the
unmodified client can connect to it through a hosts-file redirect.

Matching, per command:
  1. exact   - same cmd/sub-cmd and same params (volatile fields ignored), plus the current
               stage node for battle and stage-result commands
  2. key     - same cmd/sub-cmd, any params (the most recently captured reply)
  3. missing - a bare {"res": "ok"}; logged so the gap is easy to spot
Within each tier the most recent capture wins.

    python server/replay_server.py [--port 13701] [--host 127.0.0.1]
"""

import argparse
import asyncio
import copy
import datetime
import json
import ssl
import sys
import time
from pathlib import Path

from websockets.asyncio.server import serve

sys.path.insert(0, str(Path(__file__).resolve().parent))
from account import Account  # noqa: E402
from snapshots import PlayerStats, SnapshotBuilder, SupporterSwap  # noqa: E402
from team import TeamSwap  # noqa: E402
import mail  # noqa: E402
from chaos import ChaosRun  # noqa: E402
from chaos_battle import RunBattle  # noqa: E402
from gacha import Gacha  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CAPTURES = ROOT / "captures"
CERT_DIR = ROOT / "server" / "certs"
LOG_DIR = ROOT / "server" / "logs"
STATE_FILE = ROOT / "server" / "state" / "progress.json"
PARTNER_FILE = ROOT / "server" / "state" / "partners.json"
MITM_CA = Path.home() / ".mitmproxy" / "mitmproxy-ca.pem"

GAME_HOSTS = [
    "live-czn-gamelksj2nmf.game.playstove.com",   # Asia
    "live-g-czn-gamemjc2n1x.game.playstove.com",  # Global
]
SUBPROTOCOL = "game-v1"

# Request fields that change on every send and say nothing about which reply fits.
VOLATILE_PARAMS = {"battle_hash", "user_access_token", "cookie", "transaction_id"}
# Commands whose params do not say which stage/spot they belong to; the current battle context
# (stage + map spot) is added to their key so each battle gets its own snapshot and rewards.
STAGE_CONTEXT = {
    "battle/battle_start", "battle/battle_end", "battle/reward_complete",
    "stage/clear_stage", "stage/on_enter_stage", "stage/get_spot_info", "world/confirm_stage_result",
    "spot_reward/get_drop_item", "spot_reward/get", "spot_reward/get_ingame_currency",
    "encounter/get_info", "encounter/get_options", "encounter/play_reward", "encounter/continue",
    "encounter/select_end", "encounter/exit_encounter", "encounter/report_reward",
    "stage/get_nonebattle_effects", "world/get_floor_info", "safety_spot/enter", "safety_spot/exit",
}
STAGE_ENTER = "story_stage/enter_story_simulation_stage"


def update_context(key: str, params: dict, ctx: dict):
    """
    Track where the client is. ctx["node"] is the story node (used for story progress);
    ctx["stage"] names any entered stage (story, chaos, simulation); ctx["spot"] is the map spot.
    """
    if key == STAGE_ENTER:
        ctx.update(node=params.get("story_map_node_id"), stage="story:" + str(params.get("story_map_node_id")), spot=None)
    elif key == "chaos/enter_embody_chaos_stage":
        info = (params.get("chaos_info") or {}).get("embody_info") or {}
        ctx.update(node=None, stage=f"chaos:{params.get('stage_component_res_id')}:{info.get('embody_chaos_list_id')}", spot=None)
    elif key == "simulation/enter_savedata_stage":
        ctx.update(node=None, stage="sim:" + str(params.get("res_id")), spot=None)
    elif key == "stage/enter_spot":
        ctx["spot"] = (params.get("info") or {}).get("spot_id")


def command_key(msg: dict) -> str:
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    sub = params.get("cmd")
    return f"{msg.get('cmd')}/{sub}" if sub else str(msg.get("cmd"))


def stage_mode(sig: str):
    """'story', 'chaos' or 'sim' for a stage-context signature, else None."""
    stage = json.loads(sig).get("@stage")
    return stage.split(":", 1)[0] if isinstance(stage, str) else None


def shape(sig: str) -> str:
    """The names of a request's own parameters: a card pick and an equipment pick differ here."""
    return ",".join(sorted(k for k in json.loads(sig) if not k.startswith("@")))


def plain(sig: str) -> str:
    """A signature without the stage context: the request's own parameters only."""
    return json.dumps({k: v for k, v in json.loads(sig).items() if not k.startswith("@")}, sort_keys=True,
                      ensure_ascii=False)


def signature(key: str, msg: dict, ctx: dict) -> str:
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    sig = {k: v for k, v in params.items() if k not in VOLATILE_PARAMS}
    if key in STAGE_CONTEXT:
        sig["@stage"], sig["@spot"] = ctx.get("stage"), ctx.get("spot")
        sig["@node"] = ctx.get("node")
    return json.dumps(sig, sort_keys=True, ensure_ascii=False)


def progress_events(key: str, params: dict, reply: dict, node):
    """(category, ids) that a command marks as done. Used for seeding and at runtime."""
    if key == "story_system/complete_episode":
        yield "episodes", [params.get("res_id")]
    elif key == "stage/clear_stage" and not params.get("is_emergency_exit"):
        yield "episodes", [node]
    elif key == "outgame_tutorial/set_outgame_tutorial_complete":
        yield "tutorials", [params.get("res_id")] + list(reply.get("complete_tutorial_ids", []))
    elif key == "unlock/show_unlock_popup":
        yield "unlocks", list(params.get("show_unlock_id_list") or [])


class ReplayStore:
    """Request -> reply pairs indexed from capture files."""

    def __init__(self):
        self.exact = {}     # (key, signature) -> reply
        self.by_key = {}    # key -> reply
        self.by_mode = {}   # (key, stage mode) -> reply, e.g. ("stage/clear_stage", "sim")
        # same, but also matching the request's own params (e.g. a clear vs a retreat)
        self.by_mode_params = {}   # (key, stage mode, plain params) -> reply
        self.by_mode_shape = {}    # (key, stage mode, param names) -> reply, e.g. an equipment pick (slot_id)
        self.by_key_shape = {}     # (key, param names) -> reply
        self.by_key_params = {}    # (key, plain params) -> reply
        # recorded Chaos runs (enter to clear_stage): a run in play follows the recording it entered with
        self.run_exact = {}        # (run, key, signature) -> replies in recorded order (an encounter repeats requests)
        self.run_spot_exact = {}   # (run, map spot, key, signature) -> the same, recorded at that spot
        self.run_spots = {}        # run -> {spot id: (type, floor)} of the spots the recording entered
        self.enter_run = {}        # id(enter reply) -> run
        self.last_run_hit = False  # the last lookup came from the followed recorded run
        self.session = None
        self.seed = {"episodes": [], "tutorials": [], "unlocks": []}
        self.partner_seed = {}
        # gacha seed: characters pulled after the newest login, pity entities, finished selective rescues
        self.pulled = []
        self.char_updates = {}   # combatant res_id -> {exp, ascend} from level-ups after the newest login
        self.gacha_seed = {"pity": {}, "select_done": []}
        # daily / weekly tasks: the last mission/get_list, then every later update in the captures
        self.task_seed = {"daily": {}, "weekly": {}, "points": None}
        # teams: the newest login's lists, then every team update after it
        self.team_seed = {"savedata": {}, "normal": {}}
        # mailbox: the last mail/get_mail_list, then every later delete / receive / read / bookmark
        self.mail_seed = None
        # account level rewards: the newest login's reward_last_lv, then later get_account_reward claims
        self.reward_last_lv = None
        self.sup_updates = {}    # supporter instance id -> {exp, ascend} from level-ups after the newest login
        self.files = 0
        self.pairs = 0

    def load(self, capture_dir: Path):
        for path in sorted(capture_dir.glob("*/traffic.jsonl")):
            self._load_file(path)
            self.files += 1

    def _load_file(self, path: Path):
        pending = {}   # (flow, qid) -> (key, signature, chaos run)
        ctx = {}       # battle context (shared by reconnects)
        run, runs = None, 0   # the Chaos run being recorded (any connection: the client reconnects mid-run)
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                ev = json.loads(line)
                if ev.get("kind") != "ws" or ev.get("body") is None:
                    continue
                flow, body = ev["flow"], ev["body"]
                items = body if isinstance(body, list) else [body]
                if ev["dir"] == "c2s":
                    for msg in items:
                        if not isinstance(msg, dict) or "qid" not in msg:
                            continue
                        key = command_key(msg)
                        fctx = ctx   # one game client: a reconnect continues where the last connection was
                        update_context(key, msg.get("params") or {}, fctx)
                        if key == "chaos/enter_embody_chaos_stage":
                            runs += 1
                            run = f"{path.parent.name}#{runs}"
                        pending[(flow, msg["qid"])] = (key, signature(key, msg, fctx), run, fctx.get("spot"))
                else:
                    for reply in items:
                        if not isinstance(reply, dict):
                            continue
                        if reply.get("res") == "session":
                            self.session = reply
                            continue
                        req = pending.pop((flow, reply.get("qid")), None)
                        if req is None:
                            continue
                        req, rrun, rspot = req[:2], req[2], req[3]
                        if rrun:
                            self.run_exact.setdefault((rrun, req[0], req[1]), []).append(reply)
                            self.run_spot_exact.setdefault((rrun, rspot, req[0], req[1]), []).append(reply)
                            if req[0] == "chaos/enter_embody_chaos_stage":
                                self.enter_run[id(reply)] = rrun
                            si = reply.get("spot_info")
                            if req[0] == "stage/enter_spot" and isinstance(si, dict) and "spot_id" in si:
                                self.run_spots.setdefault(rrun, {})[si["spot_id"]] = (si.get("spot_type"), si.get("floor"))
                            if req[0] == "stage/clear_stage" and rrun == run:
                                run = None
                        self.exact[req] = reply
                        self.by_key[req[0]] = reply
                        self.by_key_params[(req[0], plain(req[1]))] = reply
                        self.by_key_shape[(req[0], shape(req[1]))] = reply
                        mode = stage_mode(req[1])
                        if mode:
                            self.by_mode[(req[0], mode)] = reply
                            self.by_mode_params[(req[0], mode, plain(req[1]))] = reply
                            self.by_mode_shape[(req[0], mode, shape(req[1]))] = reply
                        self.pairs += 1
                        self._note_progress(req, reply)

    def _note_tasks(self, key, reply):
        ts = self.task_seed
        fields = ("score", "issued_time", "complete_time", "version")
        if key == "mission/get_list":
            ts["daily"] = {e["res_id"]: {k: e[k] for k in fields if k in e} for e in reply.get("daily_achieve") or []}
            ts["weekly"] = {e["res_id"]: {k: e[k] for k in fields if k in e} for e in reply.get("weekly_achieve") or []}
            ts["points"] = reply.get("point_entity")
        elif key == "guide_system/weekly_achievement_reward" and isinstance(reply.get("weekly_achieve"), list):
            ts["weekly"] = {e["res_id"]: {k: e[k] for k in fields if k in e} for e in reply["weekly_achieve"]}
        if isinstance(reply.get("point_entity"), dict):
            ts["points"] = reply["point_entity"]
        cond = (reply.get("mission_condition") or {}).get("condition") or {}
        for kind, field in (("daily", "daily_achievement"), ("weekly", "weekly_achievement")):
            for e in cond.get(field) or []:
                ent = ts[kind].setdefault(e["res_id"], {"version": -1})
                ent.update({k: e[k] for k in ("score", "issued_time", "complete_time") if k in e})
                ent["version"] = ent.get("version", 0) + 1

    def _note_progress(self, req, reply):
        """Seed state: the latest login lists, plus everything completed after them in the captures."""
        key, sig = req
        params = json.loads(sig)
        self._note_tasks(key, reply)
        if key == "mail/get_mail_list" and isinstance(reply.get("mails"), list):
            self.mail_seed = copy.deepcopy(reply["mails"])
        elif key.startswith("mail/") and self.mail_seed is not None and reply.get("res") == "ok":
            mail.apply(self.mail_seed, key, params, int(reply.get("service_server_time") or 0))
        if key == "load/user" and isinstance(reply.get("user"), dict):
            self.reward_last_lv = reply["user"].get("reward_last_lv")
            self.sup_updates = {}
        elif key == "account/get_account_reward" and reply.get("reward_get_list"):
            self.reward_last_lv = reply["reward_get_list"]
        elif key == "character/level_up" and params.get("is_supporter") and isinstance(reply.get("character"), dict):
            ch = reply["character"]
            self.sup_updates[ch.get("id")] = {"exp": ch.get("exp", 0), "ascend": ch.get("ascend", 0)}
        if key == "load/user":
            self.team_seed = {"savedata": {str(k): v for k, v in (reply.get("savedata_teams") or {}).items()},
                              "normal": {str(t["index"]): t for t in reply.get("teams") or []}}
        elif key in ("lobby/team_savedata_update", "lobby/team_character_update") and isinstance(reply.get("team"), dict):
            kind = "savedata" if key.endswith("savedata_update") else "normal"
            self.team_seed[kind][str(reply["team"]["index"])] = reply["team"]
        seed = self.seed
        if key == "story_system/get_completed_episode_ids":
            seed["episodes"] = list(reply.get("ids", []))
        elif key == "outgame_tutorial/get_outgame_tutorial_ids":
            seed["tutorials"] = list(reply.get("outgame_tutorial_ids", []))
        elif key == "unlock/get_unlock_list":
            seed["unlocks"] = list(reply.get("unlocks", {}))
        elif key == "character/set_partner":
            Partners.apply(self.partner_seed, params)
        elif key == "character/remove_partner":
            Partners.apply(self.partner_seed, Partners.removal(params))
        elif key == "load/user" and isinstance(reply.get("characters"), list):
            # A login carries the account's real links; it replaces whatever was seeded before it.
            self.partner_seed = {str(c["res_id"]): c["partner_id"] for c in reply["characters"]
                                 if "id" not in c and c.get("partner_id")}
            self.pulled = []
            self.char_updates = {}
        elif key == "character/level_up" and isinstance(reply.get("character"), dict) and                 not params.get("is_supporter"):
            ch = reply["character"]
            self.char_updates[str(ch.get("res_id"))] = {"exp": ch.get("exp", 0), "ascend": ch.get("ascend", 0)}
        elif key == "gacha/get_list":
            self.gacha_seed["pity"] = {e["res_id"]: e for e in reply.get("gacha_pity_entity_list", [])}
            self.gacha_seed["select_done"] = list(reply.get("select_completed_gacha_list_ids", []))
        elif key in ("gacha/run", "gacha/select_confirm"):
            self.pulled += [e["reward_character"] for e in reply.get("list", []) if e.get("reward_character")]
            if reply.get("gacha_pity_entity"):
                self.gacha_seed["pity"][reply["gacha_pity_entity"]["res_id"]] = reply["gacha_pity_entity"]
            if key == "gacha/select_confirm" and params.get("id") not in self.gacha_seed["select_done"]:
                self.gacha_seed["select_done"].append(params.get("id"))
        else:
            for category, ids in progress_events(key, params, reply, params.get("@node")):
                for i in ids:
                    if i and i not in seed[category]:
                        seed[category].append(i)

    def battle_starts(self) -> list:
        seen, out = set(), []
        lists = [[r] for (k, _), r in self.exact.items() if k == "battle/battle_start"]
        lists += [rs for (_, k, _), rs in self.run_exact.items() if k == "battle/battle_start"]
        for rs in lists:
            for r in rs:
                if id(r) not in seen and isinstance(r.get("snapshot"), dict):
                    seen.add(id(r))
                    out.append(r)
        return out

    def lookup(self, key: str, sig: str, run=None, seen=None, spot=None):
        self.last_run_hit = bool(run and (run, spot, key, sig) in self.run_spot_exact)
        if run and (run, key, sig) in self.run_exact:   # the recorded run this Chaos run follows
            replies = self.run_spot_exact.get((run, spot, key, sig)) or self.run_exact[(run, key, sig)][:1]
            n = 0
            if seen is not None:   # the same request again at the same spot: the next recorded reply
                n = seen.get(key + sig, 0)
                seen[key + sig] = n + 1
            return "exact", replies[min(n, len(replies) - 1)]
        if (key, sig) in self.exact:
            return "exact", self.exact[(key, sig)]
        mode, own = stage_mode(sig), plain(sig)
        if mode and (key, mode, own) in self.by_mode_params:   # same kind of stage, same params
            return "mode", self.by_mode_params[(key, mode, own)]
        if mode and (key, mode, shape(sig)) in self.by_mode_shape:   # same kind of request (same param names)
            return "mode", self.by_mode_shape[(key, mode, shape(sig))]
        if mode and (key, mode) in self.by_mode:   # same kind of stage: story / chaos / sim
            return "mode", self.by_mode[(key, mode)]
        if (key, own) in self.by_key_params:
            return "key", self.by_key_params[(key, own)]
        if (key, shape(sig)) in self.by_key_shape:   # same kind of request (same param names)
            return "key", self.by_key_shape[(key, shape(sig))]
        if key in self.by_key:
            return "key", self.by_key[key]
        return "missing", {"res": "ok"}


def ensure_cert() -> ssl.SSLContext:
    """Server certificate for the game hosts, signed by the (already trusted) mitmproxy CA."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    cert_path, key_path = CERT_DIR / "game.crt", CERT_DIR / "game.key"
    if not cert_path.exists():
        if not MITM_CA.exists():
            sys.exit(f"mitmproxy CA not found at {MITM_CA}. Run capture/start-capture.ps1 once first.")
        pem = MITM_CA.read_bytes()
        ca_key = serialization.load_pem_private_key(pem, password=None)
        ca_cert = x509.load_pem_x509_certificate(pem)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, GAME_HOSTS[0])]))
            .issuer_name(ca_cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(h) for h in GAME_HOSTS]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=True, content_commitment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_cert.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        CERT_DIR.mkdir(parents=True, exist_ok=True)
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + ca_cert.public_bytes(serialization.Encoding.PEM))
        print(f"[srv] issued certificate {cert_path}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    return ctx


class Progress:
    """
    Progress that survives restarts, one id list per category:
      episodes  - completed story/battle nodes (story_system/get_completed_episode_ids)
      tutorials - completed outgame tutorials (outgame_tutorial/get_outgame_tutorial_ids)
      unlocks   - unlock popups already shown (unlock/get_unlock_list)
    Seeded from the captures; delete server/state/progress.json to reset.
    """

    def __init__(self, seed: dict):
        self.lists = {k: list(v) for k, v in seed.items()}
        if STATE_FILE.exists():
            saved = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if "completed_episode_ids" in saved:  # older single-list format
                saved = {"episodes": saved["completed_episode_ids"]}
            # Merge: captures reflect the real account, the saved file adds what was done in replay.
            for k, v in saved.items():
                merged = list(v) + [i for i in self.lists.get(k, []) if i not in v]
                self.lists[k] = merged

    def __getitem__(self, category):
        return self.lists[category]

    def add(self, category, ids):
        new = [i for i in dict.fromkeys(ids) if i and i not in self.lists[category]]
        if not new:
            return
        self.lists[category] += new
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(self.lists, indent=1), encoding="utf-8")
        print(f"[srv] progress: {category} += {', '.join(new)}")


class Partners:
    """
    Supporter assignments: combatant res_id -> supporter instance id. Both sides carry the link
    (combatant.partner_id = supporter id, supporter.partner_id = combatant res_id).
    Seeded from set_partner calls in the captures, then saved to server/state/partners.json.
    """

    def __init__(self, seed: dict):
        self.seed = {str(k): v for k, v in seed.items()}
        self.links = dict(self.seed)
        self.versions = {}   # "c:<res_id>" / "s:<id>" -> entity version, so updates always move forward
        if PARTNER_FILE.exists():
            saved = json.loads(PARTNER_FILE.read_text(encoding="utf-8"))
            self.versions = saved.get("versions", {})
            # Newer captures (a login or a set_partner on the live game) replace the saved links.
            if saved.get("seed") == self.seed:
                self.links = saved.get("links", self.links)
            else:
                print(f"[srv] partners: captures changed, links reseeded: {self.links}")
                self.save()

    @staticmethod
    def entity_key(ch: dict) -> str:
        return f"s:{ch['id']}" if "id" in ch and ch.get("res_id", 0) >= 20000 else f"c:{ch.get('res_id')}"

    @staticmethod
    def removal(params: dict) -> dict:
        """remove_partner {combatant_res_id, supporter_id} as set_partner params with no supporter."""
        return {"a_combatant_res_id": params.get("combatant_res_id"), "b_supporter_id": None,
                "b_prime_supporter_id": None}

    @staticmethod
    def apply(links: dict, params: dict):
        """Update links for one set_partner request; returns the touched combatant/supporter keys."""
        combatant = str(params.get("a_combatant_res_id"))
        supporter = params.get("b_prime_supporter_id") or params.get("b_supporter_id")
        touched = {("c", combatant)}
        old = links.pop(combatant, None)
        if old:
            touched.add(("s", old))
        if supporter:
            for other, sid in list(links.items()):
                if sid == supporter:  # a supporter can only back one combatant
                    del links[other]
                    touched.add(("c", other))
            links[combatant] = supporter
            touched.add(("s", supporter))
        return touched

    def save(self):
        PARTNER_FILE.parent.mkdir(parents=True, exist_ok=True)
        PARTNER_FILE.write_text(json.dumps({"seed": self.seed, "links": self.links, "versions": self.versions}, indent=1), encoding="utf-8")

    def overlay(self, characters: list):
        """Set partner_id (and the tracked version) on every combatant and supporter entity."""
        by_supporter = {sid: int(cid) for cid, sid in self.links.items()}
        for ch in characters:
            ch["version"] = max(ch.get("version", 0), self.versions.get(self.entity_key(ch), 0))
            if "id" in ch and ch.get("res_id", 0) >= 20000:   # supporter instance
                ch["partner_id"] = by_supporter.get(ch["id"])
            else:
                ch["partner_id"] = self.links.get(str(ch.get("res_id")))


class Server:
    def __init__(self, store: ReplayStore):
        self.store = store
        self.progress = Progress(store.seed)
        self.partners = Partners(store.partner_seed)
        self.account = Account(store)
        self.snapshots = SnapshotBuilder()
        self.team_swap = TeamSwap([c["reply"] for c in self.snapshots.captured])
        self.player_stats = PlayerStats()
        self.supporter_swap = SupporterSwap([c["reply"] for c in self.snapshots.captured])
        self.gacha = Gacha(self.account)
        self.chaos = ChaosRun()
        self.run_battle = RunBattle(store.battle_starts())
        self.quick_battles = False   # --quick-battles: Chaos enemies at 1 HP
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.log = open(LOG_DIR / f"server-{time.strftime('%Y%m%d-%H%M%S')}.jsonl", "a", encoding="utf-8")
        self.conn_id = 0
        self.play_state = {"node": None}   # shared by every connection (one player)

    def _log(self, **event):
        self.log.write(json.dumps({"t": round(time.time(), 3), **event}, ensure_ascii=False) + "\n")
        self.log.flush()

    def answer(self, msg: dict, state: dict) -> dict:
        key = command_key(msg)
        asked = msg.get("params") or {}
        run = state.get("chaos_run") if str(state.get("stage") or "").startswith("chaos:") else None
        if key == "chaos/enter_embody_chaos_stage":
            run = None   # a new run: the newest recorded entry decides which recording it follows
        if key == "stage/enter_spot" and run:
            # a spot the followed recording never entered is played as a recorded spot of the same type
            real = (msg["params"].get("info") or {}).get("spot_id")
            alias = self.chaos.spot_alias(real, state, self.store.run_spots.get(run) or {})
            msg = dict(msg, params=dict(msg["params"], info=dict(msg["params"].get("info") or {}, spot_id=alias)))
        update_context(key, msg.get("params") or {}, state)
        if key == "chaos/enter_embody_chaos_stage" or key == "stage/enter_spot":
            state["run_seen"] = {}   # replies repeated at a spot are served in recorded order, per spot visit
        tier, stored = self.store.lookup(key, signature(key, msg, state), run, state.setdefault("run_seen", {}),
                                         state.get("spot"))
        state["from_run"] = self.store.last_run_hit   # recorded in the followed run, at this spot
        if key == "chaos/enter_embody_chaos_stage":
            state["chaos_run"] = self.store.enter_run.get(id(stored))
        reply = copy.deepcopy(stored)
        reply["qid"] = msg.get("qid")
        self.apply_state(key, msg.get("params") or {}, reply, state, tier)
        now = time.time()
        if "service_server_time" in reply:
            reply["service_server_time"] = int(now)
        if "server_time" in reply:  # float in load/user, int in lobby_update
            reply["server_time"] = round(now, 3) if isinstance(reply["server_time"], float) else int(now)
        mark = {"exact": " ", "mode": "=", "key": "~", "missing": "!"}[tier]
        print(f"[srv] {mark} {key:<52} qid={msg.get('qid')}" + ("  (no capture: bare ok)" if tier == "missing" else ""))
        self._log(conn=state["id"], qid=msg.get("qid"), key=key, tier=tier,
                  params={k: v for k, v in asked.items() if k not in VOLATILE_PARAMS})
        return reply

    def apply_state(self, key: str, params: dict, reply: dict, state: dict, tier: str):
        """
        Overlay tracked progress on a replayed reply. When the reply was borrowed from a different
        request (tier != exact), ids that echo the request are rewritten to the requested ones,
        otherwise the client sees another item's id and repeats the step.
        """
        borrowed = tier != "exact"
        exp_before = self.account.data["user"]["exp"]
        story_result = None   # story_reward_result whose exp_result is filled in at the end
        tasks = self.account.tasks
        # Daily/weekly task updates in a replayed reply carry recorded scores: drop them, count the
        # ones this server does not compute as +1, and report the account's own updates instead.
        task_cond = {}
        recorded = (reply.get("mission_condition") or {}).get("condition")
        if isinstance(recorded, dict):
            task_cond = tasks.replayed(recorded)
            recorded.pop("daily_achievement", None)
            recorded.pop("weekly_achievement", None)

        def add_tasks(cond):
            for k, v in cond.items():
                task_cond.setdefault(k, []).extend(v)
        if key in (STAGE_ENTER, "simulation/enter_savedata_stage", "chaos/enter_embody_chaos_stage", "stage/clear_stage"):
            # a battle prepared for a story or Simulation stage belongs to that stage only
            state["prepared_battle"] = None
        if key in (STAGE_ENTER, "simulation/enter_savedata_stage", "chaos/enter_embody_chaos_stage"):
            state["snapshot_waves"] = None
        if key == STAGE_ENTER:
            state["turns"] = 0
            state["story_sim"] = params.get("story_map_simulation_id")
            state["team_idx"] = params.get("team_idx")
        elif key == "simulation/enter_savedata_stage":
            state["team_idx"] = params.get("savedata_team_idx")
        elif key == "battle/end_of_turn":
            state["turns"] = max(state.get("turns", 0), int(params.get("turn") or 0))
        elif key == "battle/ep_skill":
            state["ep_skills"] = state.get("ep_skills", 0) + 1
        elif key == "battle/battle_end" and params.get("game_result") == "BATTLE_RESULT_TYPE_REWARD":
            waves = self.stage_waves(state)
            if waves:
                add_tasks(tasks.event("KILL_FACTION__ID_SPOT", add=tasks.t.enemies(waves)))
            if state.get("ep_skills"):
                add_tasks(tasks.event("EGO_BREAK", add=state["ep_skills"]))
            state["ep_skills"] = 0
        elif key == "battle/battle_start":
            state["ep_skills"] = 0
            prepared = state.get("prepared_battle")
            if prepared is not None and str(state.get("stage") or "").startswith(("story:", "sim:")):
                # made when the stage was entered (its team is in that reply)
                qid = reply.get("qid")
                reply.clear()
                reply.update(copy.deepcopy(prepared), qid=qid)
            else:
                self.make_battle(reply, state, borrowed)
        if key == "story_system/get_completed_episode_ids":
            reply["ids"] = list(self.progress["episodes"])
        elif key == "outgame_tutorial/get_outgame_tutorial_ids":
            reply["outgame_tutorial_ids"] = list(self.progress["tutorials"])
        elif key == "unlock/get_unlock_list":
            unlocks = reply.setdefault("unlocks", {})
            template = next(iter(unlocks.values()), {"user_id": "", "version": 0})
            for res_id in self.progress["unlocks"]:
                unlocks.setdefault(res_id, {**template, "res_id": res_id, "show_unlock_ui": True, "version": 0})
        elif key == "story_system/start_episode":
            reply["res_id"] = params.get("res_id")
        elif key == "story_system/complete_episode" and isinstance(reply.get("result"), dict):
            node = params.get("res_id")
            first = node not in self.progress["episodes"] and not params.get("replay")
            story_result = {"reward": self.account.story_reward(node) if first else {}, "exp_result": {}}
            reply["result"].update(res_id=node, story_reward_result=story_result, is_clear=True)
        elif key == "outgame_tutorial/set_outgame_tutorial_complete" and borrowed:
            reply["complete_tutorial_ids"] = [params.get("res_id")]
        elif key == "unlock/show_unlock_popup" and borrowed:
            reply["unlock_list"] = list(params.get("show_unlock_id_list") or [])
        elif key == "load/user" and isinstance(reply.get("characters"), list):
            reply["characters"] = copy.deepcopy(self.account.data["roster"])
            self.partners.overlay(reply["characters"])
            add_tasks(tasks.login())
        elif key == "character/set_partner":
            reply["characters"] = self.set_partner(params)
        elif key == "character/remove_partner":
            # never captured: answered like set_partner (the unlinked combatant and supporter, partner_id null)
            reply["res"] = "ok"
            reply["characters"] = self.set_partner(Partners.removal(params))
            reply.setdefault("service_server_time", int(time.time()))
        elif key == "character/level_up" and isinstance(reply.get("character"), dict):
            roster = self.account.data["roster"]
            base = next((c for c in roster if c.get("res_id") == params.get("char_id") and "id" not in c), None)
            self.account.level_up(params, reply, base)
            self.partners.overlay([reply["character"]])
        elif key == "simulation/enter_savedata_stage":
            self.stage_entered(params, reply, state)
            self.prepare_battle(reply, state)
            self.account.simulation_cost(params, reply)
            runs = max(1, int(params.get("drop_count") or 1))
            stage = self.account.tables.simulation.get(params.get("res_id")) or {}
            state["sim_exp"] = int(stage.get("exp") or 0) * runs   # account EXP for clearing it
            state["sim_stamina"] = int(stage.get("enter_stamina") or 0) * runs
            # Rewards are rolled now and paid out by get_drop_item / clear_stage of this stage.
            state["sim_drops"] = self.account.simulation_drops(params.get("res_id"),
                                                               max(1, int(params.get("drop_count") or 1)))
        elif key == "spot_reward/get_drop_item" and str(state.get("stage", "")).startswith("sim:"):
            reply["drop_item_result"] = copy.deepcopy(state.get("sim_drops") or [])
        elif key == "stage/clear_stage" and str(state.get("stage", "")).startswith("sim:"):
            info = reply.setdefault("return_info", {})
            drops = [] if params.get("is_emergency_exit") else (state.get("sim_drops") or [])
            info["result_reward_drop_item"] = self.account.drops_as_changes(drops)
            state["sim_drops"] = []
            if not params.get("is_emergency_exit"):
                self.account.add_user_exp(state.get("sim_exp", 0))
                if state.get("sim_stamina"):
                    add_tasks(tasks.event("USE_STAMINA", add=state["sim_stamina"]))
                add_tasks(tasks.event("CLEAR_SIMULATION__ID", target=str(state["stage"])[4:]))
            state["sim_exp"] = 0
            state["sim_stamina"] = 0
        elif key == "stage/clear_stage" and str(state.get("stage", "")).startswith("story:"):
            info = reply.setdefault("return_info", {})
            node = state.get("node")
            if params.get("is_emergency_exit"):
                info["episode_stage_result"] = {"res_id": node, "is_clear": False}
                info["reward_story_mission"] = {}
                conditions = []
            else:
                first = node not in self.progress["episodes"]
                story_result = {"reward": self.account.story_reward(node) if first else {}, "exp_result": {}}
                info["episode_stage_result"] = {"res_id": node, "story_reward_result": story_result,
                                                "is_clear": True, "account_title_level": 0}
                # turns used = last finished turn + 1
                info["reward_story_mission"], conditions = self.account.story_missions(node, state.get("turns", 0) + 1)
            cond = reply.setdefault("mission_condition", {}).setdefault("condition", {})
            if conditions:
                cond["story_map_condition"] = conditions
            else:
                cond.pop("story_map_condition", None)
        elif key.startswith("gacha/"):
            qid = reply.get("qid")
            if self.gacha.handle(key, params, reply):
                reply["qid"] = qid   # handlers rebuild the reply
        elif key in ("guide_system/chapter_achievement_reward", "guide_system/point_reward",
                     "guide_system/weekly_point_reward", "guide_system/weekly_achievement_reward"):
            if key == "guide_system/chapter_achievement_reward":
                error = self.account.claim_chapter_achievements(params, reply)
            elif key == "guide_system/point_reward":
                error = tasks.claim_daily_points(reply)
            elif key == "guide_system/weekly_point_reward":
                error = tasks.claim_weekly_points(reply)
            else:
                error = tasks.claim_weekly_tasks(reply)
            if error:
                print(f"[srv] reward refused: {error}")
                qid = reply.get("qid")
                reply.clear()
                reply.update(res="error", qid=qid, message=error)   # error reply format not captured yet
        elif key.startswith("mail/"):
            self.account.mail.handle(key, params, reply)
        elif key == "account/get_account_reward":
            error = self.account.claim_level_rewards(params, reply)
            if error:
                print(f"[srv] reward refused: {error}")
                qid = reply.get("qid")
                reply.clear()
                reply.update(res="error", qid=qid, message=error)   # error reply format not captured yet
        elif key == STAGE_ENTER:
            self.stage_entered(params, reply, state)
            self.prepare_battle(reply, state)
        elif key == "shop/buy":
            error = self.account.shop_buy(params, reply)
            if error:
                print(f"[srv] purchase refused: {error}")
                qid = reply.get("qid")
                reply.clear()
                reply.update(res="error", qid=qid, message=error)   # error reply format not captured yet
        elif key in ("lobby/team_savedata_update", "lobby/team_character_update"):
            self.account.set_team("savedata" if key.endswith("savedata_update") else "normal", params, reply)
        elif key == "lobby/check_time":
            reply["time"] = int(time.time())
        elif key == "item/recharge_item":
            qid = reply.get("qid")
            reply.clear()
            reply.update(res="ok", qid=qid)
            error = self.account.recharge_item(params, reply)
            if error:
                print(f"[srv] recharge refused: {error}")
                reply["res"] = "error"   # error reply format not captured yet
                reply["message"] = error
        if task_cond and reply.get("res") != "error":
            cond = reply.setdefault("mission_condition", {}).setdefault("condition", {})
            for k, v in task_cond.items():
                cond.setdefault(k, []).extend(v)
        if key == "chaos/enter_embody_chaos_stage" and isinstance(reply.get("stage_info"), dict):
            state["chaos_team"] = [c["res_id"] for c in reply["stage_info"].get("chars") or [] if isinstance(c, dict)]
        if str(state.get("stage") or "").startswith("chaos:") and reply.get("res") != "error":
            self.chaos.apply(key, params, reply, state, exact=tier == "exact",
                             same_run=key in STAGE_CONTEXT)   # the run's HP pool
            if key == "battle/battle_start":
                for note in self.run_battle.apply(reply, state):
                    print(f"[srv] chaos battle: {note}")
            if key == "battle/battle_start" and self.quick_battles:
                ChaosRun.quick_battle(reply)
        for category, ids in progress_events(key, params, reply, state.get("node")):
            self.progress.add(category, ids)
        # Free-pull counters ride along in reset_resp; show the account's, never the recorded ones.
        if isinstance((reply.get("reset_resp") or {}).get("gacha_free_entities"), list):
            reply["reset_resp"]["gacha_free_entities"] = self.gacha.free_entities()
        # Account: apply every change map, then show stored values in login-style lists.
        self.account.apply_changes(reply)
        if key in ("load/user", "lobby/lobby_update", "item/get_item_list", "character/set_partner",
                   "mission/get_list"):
            self.account.overlay(key, reply)
        # Account EXP gained by this command (story rewards, Simulation, Chaos item_result).
        gained = self.account.data["user"]["exp"] - exp_before
        lv, lv_exp = self.account.exp_status()
        if story_result is not None:
            story_result["exp_result"] = {"user_lv": lv, "user_exp": lv_exp, "gain_exp": gained}
        if key == "stage/clear_stage" and isinstance(reply.get("return_info"), dict):
            info = reply["return_info"]
            # the client picks its "next stage" from stage_id; a borrowed reply names another stage
            stage = str(state.get("stage") or "")
            desc = self.snapshots.describe("story", state.get("story_sim")) if stage.startswith("story:") else                 self.snapshots.describe("sim", stage[4:]) if stage.startswith("sim:") else None
            if desc:
                info["stage_id"] = desc["stage_id"]
                if "stage_id" in reply:
                    reply["stage_id"] = desc["stage_id"]
                # outcome fields from this battle, never from the borrowed one
                waves = state.get("snapshot_waves") or len(desc["waves"])
                retreat = bool(params.get("is_emergency_exit"))
                info.update(result="FAIL" if retreat else "CLEAR", state="finish", total_floor=waves,
                            curr_floor=0 if retreat else waves)
            if not str(state.get("stage", "")).startswith("chaos:"):   # Chaos reports its EXP in chaos_result
                info["gain_user_exp"] = gained
            info["result_user_lv"], info["result_user_exp"] = lv, lv_exp
            self.account.save()

    def stage_waves(self, state: dict) -> list:
        """Battle ids of the waves of the story or Simulation stage being played."""
        stage = str(state.get("stage") or "")
        desc = self.snapshots.describe("story", state.get("story_sim")) if stage.startswith("story:") else \
            self.snapshots.describe("sim", stage[4:]) if stage.startswith("sim:") else None
        return desc["waves"] if desc else []

    def wanted_supporters(self) -> dict:
        """
        {combatant res_id: (supporter res_id, level, passive level)} from the account's supporter links;
        None for an owned combatant without a supporter.
        """
        roster = {c["id"]: c for c in self.account.data["roster"] if "id" in c}
        out = {int(c["res_id"]): None for c in self.account.data["roster"] if "id" not in c}
        for combatant, sid in self.partners.links.items():
            sup = roster.get(sid)
            if sup:
                out[int(combatant)] = (sup["res_id"], self.account.supporter_level(sup), int(sup.get("limit_break", 0)) + 1)
        return out

    def stage_entered(self, params: dict, reply: dict, state: dict):
        """
        Name the entered stage in the enter reply. The client takes "the stage I'm in" from it, e.g. for
        the result screen's next-stage button, so a reply borrowed from another stage misleads it.
        """
        stage = str(state.get("stage") or "")
        desc = self.snapshots.describe("story", state.get("story_sim")) if stage.startswith("story:") else             self.snapshots.describe("sim", stage[4:]) if stage.startswith("sim:") else None
        if not desc:
            return
        stat = {"info": dict(desc["stat"]), "stress_get_pct": 0}
        if isinstance(reply.get("stage_info"), dict):
            si = reply["stage_info"]
            si["res_id"] = desc["stage_id"]
            si["total_floor"] = len(desc["waves"])
            if "monsterStat" in si:
                si["monsterStat"] = stat
            if "stage_level" in si:
                si["stage_level"] = desc["stat_id"]   # e.g. "stat_7"
        psi = reply.get("playing_stage_info")
        if isinstance(psi, dict):
            psi["stage_id"] = desc["stage_id"]
            psi["wave_info"] = [0, len(desc["waves"])]
            if stage.startswith("story:"):
                psi["story_simulation_info"] = {"story_map_node_id": params.get("story_map_node_id"),
                                                "story_map_simulation_id": params.get("story_map_simulation_id")}
        if desc["bg"].startswith("g_") and "first_battle_bg" in reply:   # Simulation rows name no background
            reply["first_battle_bg"] = "b_" + desc["bg"][2:]

    def make_battle(self, reply: dict, state: dict, borrowed: bool):
        """The battle_start snapshot for the entered stage: built if borrowed, then the account's team,
        levels and supporters."""
        if borrowed:
            self.build_snapshot(reply, state)
        stage = str(state.get("stage") or "")
        if not stage.startswith(("story:", "sim:", "chaos:")):
            return
        # a Chaos run keeps the team it was entered with (its enter reply); story and Simulation use
        # the save-data team they were entered with
        team = state.get("chaos_team") if stage.startswith("chaos:") else             self.account.team("savedata", state.get("team_idx"))
        if team:
            for note in self.team_swap.apply(reply, team):
                print(f"[srv] snapshot: team {note}")
        changed = self.player_stats.apply(reply, self.account.combatant_levels())
        if changed:
            print(f"[srv] snapshot: levels of {changed} set from the account")
        for note in self.supporter_swap.apply(reply, self.wanted_supporters()):
            print(f"[srv] snapshot: {note}")

    # stage_info fields that mirror battle_stage_wt (team members, deck, equipment, supporters, totals)
    ENTER_MIRROR = {"chars": "chars", "enter_chars": "chars", "deck": "all", "equipments": "equipments",
                    "player": "player", "supporters": "supporters", "enter_supporters": "supporters"}

    def prepare_battle(self, reply: dict, state: dict):
        """
        Make the battle when the stage is entered: the client places the team from the enter reply's
        stage_info, so it must show the same members as the snapshot battle_start will send.
        """
        msg = {"cmd": "battle", "qid": 0, "params": {"cmd": "battle_start"}}
        key = "battle/battle_start"
        tier, battle = self.store.lookup(key, signature(key, msg, state))
        if tier == "missing":
            return
        battle = copy.deepcopy(battle)
        self.make_battle(battle, state, tier != "exact")
        state["prepared_battle"] = battle
        st = ((battle.get("snapshot") or {}).get("cache") or {}).get("battle_stage_wt") or {}
        info = reply.get("stage_info")
        if isinstance(info, dict):
            for field, src in self.ENTER_MIRROR.items():
                if field in info and src in st:
                    info[field] = copy.deepcopy(st[src])

    def build_snapshot(self, reply: dict, state: dict):
        """No captured snapshot for this stage: build one from the stage tables (story and Simulation)."""
        stage = str(state.get("stage") or "")
        if stage.startswith("story:"):
            built, how = self.snapshots.build("story", state.get("story_sim"), state.get("node"))
        elif stage.startswith("sim:"):
            built, how = self.snapshots.build("sim", stage[4:])
        else:
            return
        if built:
            state["snapshot_waves"] = len(built["snapshot"]["cache"]["battle_wt"]["battle_step_mode"]["battle_ids"])
            qid = reply.get("qid")
            reply.clear()
            reply.update(built, qid=qid)
        print(f"[srv] snapshot for {stage}: {how if built else 'kept borrowed reply (' + how + ')'}")
        self._log(conn=state["id"], event="snapshot", stage=stage, how=how if built else "borrowed: " + how)

    def set_partner(self, params: dict) -> list:
        """Apply a supporter change and return every entity whose link changed, as the real server does."""
        touched = Partners.apply(self.partners.links, params)
        roster = copy.deepcopy(self.account.data["roster"])
        self.partners.overlay(roster)
        changed = []
        for ch in roster:
            is_supporter = "id" in ch and ch.get("res_id", 0) >= 20000
            if (("s", ch["id"]) if is_supporter else ("c", str(ch.get("res_id")))) in touched:
                ch["version"] = ch.get("version", 0) + 1
                self.partners.versions[Partners.entity_key(ch)] = ch["version"]
                if is_supporter:  # supporters are sent in their short form
                    ch = {k: ch[k] for k in ("id", "user_id", "res_id", "exp", "ascend", "limit_break",
                                             "partner_id", "lock", "version") if k in ch}
                changed.append(ch)
        changed.sort(key=lambda c: 0 if "id" in c else 1)  # supporter first, like the real reply
        self.partners.save()
        print(f"[srv] partners: {self.partners.links}")
        return changed

    async def handler(self, ws):
        self.conn_id += 1
        # Where the player is (stage, map spot, battle in progress) belongs to the account, not the
        # connection: the client reconnects by itself mid-battle and carries on where it was.
        state = self.play_state
        state["id"] = self.conn_id
        path = ws.request.path
        print(f"[srv] connection #{state['id']} path={path} subprotocol={ws.subprotocol}")
        self._log(conn=state["id"], event="open", path=path, headers=dict(ws.request.headers.raw_items()))
        if self.store.session:
            await ws.send(json.dumps(self.store.session, ensure_ascii=False))
        try:
            async for frame in ws:
                text = frame.decode("utf-8") if isinstance(frame, bytes) else frame
                try:
                    batch = json.loads(text)
                except ValueError:
                    print(f"[srv] non-JSON frame ({len(text)} chars) ignored")
                    self._log(conn=state["id"], event="bad_frame", size=len(text))
                    continue
                items = batch if isinstance(batch, list) else [batch]
                replies = [self.answer(m, state) for m in items if isinstance(m, dict)]
                out = replies[0] if len(replies) == 1 else replies
                await ws.send(json.dumps(out, ensure_ascii=False))
        finally:
            print(f"[srv] connection #{state['id']} closed (code {ws.close_code})")
            self._log(conn=state["id"], event="close", code=ws.close_code)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=13701)
    ap.add_argument("--quick-battles", action="store_true",
                    help="Chaos enemies start at 1 HP, later ones at 1%% stats (run HP still changes as recorded)")
    args = ap.parse_args()

    store = ReplayStore()
    store.load(CAPTURES)
    print(f"[srv] loaded {store.pairs} replies from {store.files} capture(s): "
          f"{len(store.by_key)} commands, {len(store.exact)} exact variants")
    if not store.session:
        print("[srv] warning: no 'session' greeting found in captures")

    server = Server(store)
    server.quick_battles = args.quick_battles
    if args.quick_battles:
        print("[srv] quick battles: Chaos enemies start at 1 HP; later enemies at 1% stats")
    source = STATE_FILE if STATE_FILE.exists() else "captures"
    eps = server.progress["episodes"]
    print(f"[srv] progress (from {source}): {len(eps)} episodes, last {eps[-1] if eps else '-'}; "
          f"{len(server.progress['tutorials'])} tutorials; {len(server.progress['unlocks'])} unlocks")
    acc = server.account
    print(f"[srv] account: stamina {acc.entity('currencies', 2000002)['amount']}, "
          f"gold {acc.entity('currencies', 2000001)['amount']}, {len(acc.data['items'])} item types, "
          f"{len(acc.data['characters'])} combatants")

    def select_subprotocol(conn, offered):
        return SUBPROTOCOL if SUBPROTOCOL in offered else None

    async with serve(server.handler, args.host, args.port, ssl=ensure_cert(),
                     select_subprotocol=select_subprotocol, compression=None,
                     max_size=None, ping_interval=None):
        print(f"[srv] listening on wss://{args.host}:{args.port}/api/  (Ctrl+C to stop)")
        await asyncio.Future()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
