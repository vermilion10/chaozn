# Private server research

Tools for studying the game's PC client (STOVE build) as groundwork for a private server: extracting the client's data tables and recording its network traffic.

## Layout

| Path | Contents |
| --- | --- |
| `data/db/` | Client data tables as JSON (1,798 files). Rows live in the `name@name.json` files; the plain `name.json` files are usually empty. |
| `data/text/en/` | English text table. |
| `capture/` | Traffic recorder: mitmproxy addon plus start/stop scripts. |
| `captures/` | One folder per capture session, each with a `traffic.jsonl`. |
| `tools/ripper-cli/` | Build of the asset ripper's headless CLI (no GUI dependencies). |
| `vendor/` | Upstream sources: ChaosZeroNightmare-AssetRipper, hub-czn-updated, UncleDecodeCZN, ARM astc-encoder. |
| `.venv/` | Python environment with mitmproxy and zstandard. |

## Known facts

- Engine: Smilegate's in-house "yuna" engine (same family as Epic Seven), not Unreal.
- Install: `E:\chaos-zero\Games\ChaosZeroNightmare`. Assets are `bin\appdata\cznlive\gameres\manifest.ssra` plus `.ssrc` chunks. Build 166, client 1.0.85302.
- The game process runs as `ssr-stove-shield.exe` (STOVE protection wrapper). Work at the network level; do not patch or debug the executable.
- Game servers, TCP port 13701, TLS:
  - Global: `live-g-czn-gamemjc2n1x.game.playstove.com`
  - Asia: `live-czn-gamelksj2nmf.game.playstove.com` (the account used here is on Asia)
- Patch CDN: `czn-live-down.game.playstove.com/patch/<client version>/...`
- Protocol (from hub-czn): HTTP POST for commands plus WebSocket for pushes; JSON, often zstd-compressed with a shared dictionary (`capture/zstd_dictionary.bin`). Messages carry `cmd`, `params`, `qid`; replies carry `res` and the same `qid`. Each connection starts with `helo`.
- `.db` tables are encrypted with a 256-byte rolling XOR key (see `vendor/ripper/parsers/DBParser.cpp`).

## Extracting data again (after a game update)

```powershell
cd E:\czn-ps-works\data
..\tools\ripper-cli\build\Release\ChaosZeroNightmareRipper-CLI.exe -p "E:\chaos-zero\Games\ChaosZeroNightmare\bin\appdata\cznlive\gameres\manifest.ssra" -o E:\czn-ps-works\data -f db -f text/en -f enact
```

`enact` holds the encounter scripts; the server uses them to play Chaos encounter choices that no capture recorded. Other useful folders: `face/character`, `tp_skill`, `card_illustration`, `item/relics`. Check `czn_ripper.log` for per-file errors.

To list every file in the pack:

```powershell
tools\ripper-cli\build\Release\czn-list.exe "E:\chaos-zero\Games\ChaosZeroNightmare\bin\appdata\cznlive\gameres\manifest.ssra" > data\pack_files.tsv
```

## Coverage report

```powershell
.venv\Scripts\python.exe -I tools\coverage.py
```

This writes `docs/COVERAGE.md`. It lists every command captured so far, how many times and with how many distinct parameter sets, and how the replay server answered it in `server/logs` (exact, borrowed or missing).

## Recording traffic

Requires an **Administrator** PowerShell, because the script edits the hosts file.

1. Close the game (STOVE can stay open).
2. Start the capture:
   ```powershell
   cd E:\czn-ps-works\capture
   .\start-capture.ps1 -Region asia
   ```
   On first run, Windows asks whether to trust the mitmproxy certificate; accept it.
3. Launch the game from STOVE and play the session you want recorded. Each request and frame is printed to the console.
4. Press **Ctrl+C** in the capture window. The hosts redirect is removed automatically.
5. When finished with capturing for a while, remove the certificate too:
   ```powershell
   .\stop-capture.ps1
   ```
   `stop-capture.ps1` also cleans up the hosts file if a capture was interrupted.

If the game cannot connect after a capture, run `stop-capture.ps1`.

### Output format

`captures/<timestamp>-<region>/traffic.jsonl`, one event per line:

| `kind` | Fields |
| --- | --- |
| `http` | `method`, `url`, `req_headers`, `req_body`, `status`, `res_headers`, `res_body` |
| `ws_open` / `ws_close` | `url`, headers / close `code`, `reason` |
| `ws` | `dir` (`c2s` or `s2c`), `encoding`, `size`, `body` |
| `error` | `url`, `error` |

Bodies are parsed JSON where possible, otherwise text, otherwise base64 (`encoding: binary`).

Captures contain session tokens from the account used. Keep them private.

## Replay server

`server/replay_server.py` stands in for the game server. It answers the unmodified client with replies recorded in `captures/`.

**Transport:** TLS WebSocket on `127.0.0.1:13701`, path `/api/`, subprotocol `game-v1`. The certificate is issued for both game hosts and signed by the mitmproxy CA.

**How it picks a reply, per command:**

| Mark | Tier | Rule |
| --- | --- | --- |
| (space) | exact | Same command and params, plus the current stage node for battle and result commands. |
| `~` | key | Same command, different params. Uses the most recently captured reply. |
| `!` | missing | No capture for this command. Returns a bare `{"res": "ok"}`. |

It also sends the captured `session` greeting on connect and refreshes `service_server_time` and `server_time`. Every request is logged to `server/logs/server-<time>.jsonl`.

**Running it** (Administrator PowerShell, game closed, no capture running):

```powershell
cd E:\czn-ps-works\server
.\start-server.ps1
```

Then start the game from STOVE. Ctrl+C stops the server and removes the hosts redirect.

To get through Chaos runs faster, start the server with `-QuickBattles`. Chaos enemies then start at 1 HP, and enemies that appear later have 1% of their stats, so one hit ends each fight. The run's HP still changes as in the recorded battle. Leave it off when testing how battles play.

```powershell
.\start-server.ps1 -QuickBattles
```

`server/chaos_play.py` plays whole Chaos runs against the server without the game. It enters a run, takes random paths, choices, rewards and picks, and checks every reply: HP and max HP stay consistent and within range, credits change by the amounts of the rewards and options, picked equipment and cards go to the picked combatant and stay in the run, and the map shows the cleared spots. Each run takes about two seconds and writes nothing to `server/state`.

```powershell
.venv\Scripts\python.exe -I server\chaos_play.py --runs 20
```

`--seed` picks other runs, `--trace` prints every request with HP and credits, and `--log <folder>` saves each run's requests. Inside battles it also checks that the run's equipment and gained cards are there and that the battle data is consistent. `known:` lines name what a battle can't fully show yet (see below).

Chaos battles carry the run's own equipment and cards. Each item is copied, with its effects, from a recorded battle that has it. An upgraded card that no battle recorded is built from the card tables when its skills use only settings seen in recorded battles. Equipment that no recorded battle has appears in battle without its special effect, and other upgraded cards appear as they were before the upgrade.

**Testing without the game** (no admin needed):

```powershell
.venv\Scripts\python.exe -I server\replay_server.py --port 13702
.venv\Scripts\python.exe -I server\selftest.py --port 13702
```

The self-test connects the way the client does (verified TLS, game hostname, `game-v1`), sends every client frame from a capture, and checks the greeting, qids and batch shapes.

**Progress** is the one kind of state the server keeps. It tracks three lists, each saved to `server/state/progress.json`:

| List | Login command it overrides | Added to by |
| --- | --- | --- |
| Completed episodes | `story_system/get_completed_episode_ids` | `complete_episode`, and `clear_stage` unless it's a retreat |
| Completed tutorials | `outgame_tutorial/get_outgame_tutorial_ids` | `set_outgame_tutorial_complete` |
| Shown unlock popups | `unlock/get_unlock_list` | `show_unlock_popup` |

- **Seed:** each list starts from the newest capture, plus whatever was completed later in the captures.
- **Echoing ids:** when a reply is borrowed from a different request, the server rewrites the ids that echo the request (episode, tutorial, unlock) to the ones the client asked for. Without this the client repeats the step.
- **Reset:** delete `server/state/progress.json`.

`server/progress_test.py` checks all of this against a running server, but it writes test ids into the state file.

**Supporter links** are stored separately, in `server/state/partners.json` (combatant `res_id` to supporter instance `id`, plus a version counter per entity):

- **Seed:** the links in the latest captured login, plus the `set_partner` calls captured after it. When the captures give a different seed (a new login or a new `set_partner` capture), the saved links are replaced by it.
- **`set_partner`:** the server builds the reply itself. It returns every combatant and supporter whose link changed, with the link set on both sides.
- **`remove_partner {combatant_res_id, supporter_id}`** (the Remove button): unlinks both and answers in the `set_partner` shape, since no removal has been captured.
- **`load/user` and `level_up`:** the server applies the stored links. A borrowed `level_up` reply is rewritten to the character that was requested.

`server/partner_test.py` checks this (it writes `partners.json`).

**Account state** (`server/account.py`, saved to `server/state/account.json`): currencies including stamina, items, combatant EXP, account level and EXP, earned story missions, the character roster, and gacha state (pity, selective rescue).

- **Seed:** the newest captured login (`load/user`, `lobby_update`, `item/get_item_list`, `mission/get_list`). A newer login capture re-seeds the account automatically.
- **Change maps:** every reply's `{currency | items: {id: {doc, diff}}}` map is applied by `diff`, and its `doc` is rewritten from the account. Replayed rewards and costs therefore add up instead of repeating recorded totals.
- **Login lists:** `load/user`, `lobby_update` and `item/get_item_list` show the account's values.

Some rules are computed from `data/db` rather than replayed:

| Rule | Source |
| --- | --- |
| Stamina regenerates +1 every 6 minutes up to 240 | `currency_charge` |
| Simulation costs `enter_stamina` × `drop_count` | `simulation_content_list` |
| Overflow stamina pool (`over_amount`) charges +1 every 18 minutes while stamina is full | `currency_charge` |
| `item/recharge_item`: `AETHER_CELL` moves overflow stamina into stamina; `ITEM` recharges cost the n-th daily price (`need_<n>_count`), within `limit_count` per day. Reply in the captured shape (`item_result`, `dec_result`, `recharge_entity`). | `currency_item_recharge` |
| Simulation rewards: per run, every slot of the stage's content type + difficulty, amount rolled in `drop_min_count`..`drop_max_count`. Sent as `drop_item_result` in `spot_reward/get_drop_item` and summed into `return_info.result_reward_drop_item` in `clear_stage`. A retreat gives nothing. Legend EXP slots (3100003, 3100023) are skipped: their drop chance isn't in the tables. | `drop_item_grade`, `drop_item_list` |
| Combatant level-up: EXP per material (100 / 500 / 2000), level cap from `char_ascend` and the cumulative `char_exp` curve, gold = 0.3 × EXP gained, EXP past the cap refunded as 3100001 | `constant_meta` (`combatant_exp_*`), `char_exp`, `char_ascend` |
| Supporter level-up (`is_supporter`, `char_id` = the supporter's instance id): EXP per material 3100021 / 3100022 / 3100023 (100 / 500 / 2000), level cap from `char_ascend` on the supporter's rarity curve, gold = 0.3 × EXP gained, EXP past the cap refunded as 3100021. The new EXP is kept on the roster, shown at login and used for the supporter's level in battle. | `constant_meta` (`supporter_exp_*`), `char_exp` (`supporter_rarity_*`), `char_ascend` |
| Account level rewards: `account/get_account_reward` pays every level after `reward_last_lv` up to the current level at once and answers `reward_get_list` = the level; `load/user` shows `reward_last_lv`. A second claim at the same level is refused. Claiming levels 2–10 this way equals the recorded claim item for item. | `guide_level_reward` |
| Story rewards: the first `complete_episode` of a story node, and the first clear of a story battle node, pay the node's reward row. Later clears and retreats pay nothing. | `story_map_node` → `story_map_reward` |
| Story battle missions: clear the node, clear within 15 turns, clear within 12 turns; 5 crystals each, paid once. Turns are counted from `battle/end_of_turn`. Earned missions are listed in `mission/get_list`. | `story_map_node`, `story_map_condition` |
| Account EXP: reward item 3900013 is account EXP (story rewards, Chaos `item_result`); a Simulation clear gives the stage's `exp` × runs. The level follows `require_exp` per level. Replies show it as `exp_result`, `gain_user_exp`, `result_user_lv` / `result_user_exp` (EXP within the level); `load/user` shows the level and cumulative EXP. | `account_level`, `simulation_content_list` |

`server/account_test.py`, `server/story_test.py` and `server/guide_test.py` check this against a running server (they write `account.json` and `progress.json`). The account, story, guide and gacha tests spend the account's currencies, so run them against a freshly seeded state (move `server/state` aside first and restore it afterwards), with `account_test.py` first.

**Battle snapshots** (`server/snapshots.py`): when a story or Simulation stage has no captured `battle_start`, the server builds one from the stage tables. Only the first wave's monsters are part of a snapshot; the client spawns every later wave itself from the snapshot's wave list.

| Case | Snapshot |
| --- | --- |
| Captured for this stage | Replayed as captured. |
| A captured snapshot of the same mode opens with this stage's first wave | Reused, with the stage's monster level, level stats, wave list and stage info, and each monster's stats recomputed. |
| Otherwise | The newest captured snapshot of the same mode becomes an **opening wave** whose monsters have 1 HP. After it, the stage's own waves follow, spawned by the client. Expect one extra, trivial wave at the start. |

Stage data comes from `story_map_simulation` / `simulation_content_list` → `wave_mode_stage_component` (waves, powersteps) and `tier_monster_stat` → `mon_stat` (monster level and stats). Monster HP is `round(mon_stat HP × hp_revise(ps) / hp_revise(default_powerstep) × ps_offset × (hp_pct_min + hp_pct_max) / 200)`, using `powerstep_define` and the `monster` row; this matches every captured story and Simulation monster. Setting the environment variable `CZN_OPENING=dead` starts the opening wave already defeated instead.

**Borrowed replies** prefer a recording whose request had the same parameters. For example, a clear borrows from a clear, never from a retreat. A story or Simulation clear also gets its outcome (`result` CLEAR or FAIL, `curr_floor`, `total_floor`) from the actual battle.

**Shop purchases** paid with an item or currency (`price_type: ITEM`) are computed from the product list in the captured `shop/get_list` (`shop_res_data`). The account pays `price_count` × amount of `price_link_item_id` and gets `product_count` × amount of `product_link_item_id`, within `limit_count`. The reply has the captured shape (`dec_result`, `add_result`, `shop_entity`). Cash products are still replayed.

**Entered stage.** The enter replies (`enter_story_simulation_stage`, `enter_savedata_stage`) and the clear reply are rewritten to name the stage actually entered. That covers `stage_info.res_id`, `stage_level`, `monsterStat`, `total_floor`, and `playing_stage_info.stage_id`, `story_simulation_info` and `wave_info`, plus `first_battle_bg` and the clear's `stage_id`. The client takes "the current stage" from these, for example for the result screen's next-stage button, so a reply borrowed from another stage would send the player there.

**Guide rewards:**

| Command | Rule |
| --- | --- |
| `guide_system/chapter_achievement_reward {achievement_ids}` | Pays each unclaimed id's `chapter_achievement` row (`reward_N_link_item_id` × `item_N_count`; 3900013 is account EXP) and returns `chapter_achievement_entities` with `complete_time`. A claimed id is refused. `mission/get_list` lists claimed ids with their `complete_time`. |
| `guide_system/point_reward` | Cashes in the points (`point_count`) of today's finished daily tasks, up to 100, and pays every `guide_daily` row passed since the last claim. The gained points count towards `weekly_achieve_005`. Refused when no new points were earned. |
| `guide_system/weekly_achievement_reward` | Marks this week's finished weekly tasks complete (`complete_time`) and returns `weekly_achieve`. |
| `guide_system/weekly_point_reward` | Cashes in the points of this week's completed weekly tasks, up to 1000, and pays the `guide_weekly` rows passed since the last claim. |

**Daily and weekly tasks** (`daily_achievement`, `guide_weekly@weekly_achievement`) keep their scores on the account. A task belongs to the server day (turning at 20:00 UTC) or week (starting on day 1415, a Monday) of its `issued_time`; progress on a later day or week starts it again. The event that finishes a task can take its score past `count`; later events are not counted. Updates are reported in the reply's `mission_condition` (`daily_achievement`, `weekly_achievement`), and `mission/get_list` lists this period's tasks plus `point_entity` (the points already cashed in, absent before the first claim). Seeded from the last captured `mission/get_list` and every update after it.

| Condition | Counted when |
| --- | --- |
| `DAILY_LOGIN`, `LOGIN_DAY_STACK` | `load/user`; the day count rises once per server day. |
| `USE_STAMINA` | A Simulation clear: `enter_stamina` × runs. |
| `KILL_FACTION__ID_SPOT` | A won battle (`battle_end` with `BATTLE_RESULT_TYPE_REWARD`): every enemy slot of the stage's waves, summons included. This matches every recorded kill count; enemies are not tracked one by one. |
| `EGO_BREAK` | A won battle: the number of `ep_skill` commands in it. An approximation; the live server's rule is not known. |
| `CLEAR_SIMULATION__ID` | A clear of a listed boss Simulation stage. |
| `GUIDE_DAILY_POINT_STACK` | `point_reward`: the points gained. |
| Others (`VISIT`, `CAFE_DRINK`, `POLICY__GRADE`, `CLEAR_INGAME_CONTENTS__ID`, `CHAOS_ASSAULT_CLEAR`) | +1 whenever a replayed reply reports them. |

`server/tasks_test.py` checks the kill counts, the seed and the recorded claims offline; with `--port` it also checks a server (it writes `account.json`).

**Mailbox** (`server/mail.py`) is kept on the account, seeded from the last captured `mail/get_mail_list` and every delete, claim, read and bookmark after it.

| Command | Rule |
| --- | --- |
| `mail/get_mail_list` | The account's mails, newest first. A mail disappears `duration` seconds after `createAt`. |
| `mail/get_mail_exist` | True while a mail with items is not claimed. |
| `mail/receive_mails {mail_ids}` | Pays the items of each unclaimed mail (`item_result`), sets `status` 2 and `receivedAt`, and returns `received_mail_ids`. A claimed mail pays nothing again. |
| `mail/read_mails`, `mail/bookmark_mail`, `mail/delete_mails` | Set `status` 1, set `bookmark`, remove the mails (`deleted_mail_ids`). |

Mail status: 0 new, 1 read, 2 claimed. New mails (coupons, events) come only from captures: coupons are redeemed on the STOVE website and arrive as `mail_coupon_reward` mails, so redeem a code while recording to bring its mail into a capture.

`server/mail_test.py` checks the level rewards against the recorded claim, the mailbox and supporter seeds, and the mailbox rules offline; with `--port` it also checks mails, level rewards and a supporter level-up on a server (it writes `account.json`).

**Gacha** (`server/gacha.py`) is computed from `gacha_list`, `gacha_pool`, `gacha_pity`, `gacha_type` and `constant_meta`. Pulled characters join the account's roster, which `load/user` now shows.

| Part | Rule |
| --- | --- |
| Rates | Per 100,000: SSR `ssr_pool_pct` (the rate-up pool gets `ssr_rate_up_pct` of it), SR `sr_pool_pct` + `sr_combatant_pool_pct` + `sr_supporter_pool_pct` (rate-up pools get `sr_rate_up_pct`), R `r_pool_pct`. `gacha/get_rate` serves the same numbers for any banner; they equal all 9 captured rate pages. |
| Pity | One counter set per `gacha_pity` row, shared by every banner linked to it. SSR is guaranteed on pull `ssr_pity_max_time` (70 or 80), and the SSR rate rises by `ssr_pity_increase_prob_pct` per pull past `ssr_pity_increase_prob_time`. SR or better is guaranteed every `sr_pity_max_time` (10) pulls. Losing a rate-up 50/50 makes the next pull of that grade the rate-up one. |
| Results | A supporter is always a new instance. A combatant joins the roster once; later copies raise its `get_count`. Duplicates pay `gacha_char_dup_*`: R 20 × 2000012, SR 4 × 2000011, SSR 20 × 2000011. |
| Cost | `gacha_type.gacha_cost_link_item_id` × the pull's cost. A pull the account can't afford is refused. |
| Free pulls | `event_free_gacha`: `day_gacha_count` (10) are issued per server day, up to `issued_max_day` days' worth. A 10-pull on a banner in the event's pity group is free while pulls are left. The counters (`gacha_free_entities`) are kept per account and shown in every reply's `reset_resp`. The server day turns at 20:00 UTC. |
| Selective rescue | `select_run` rolls a 10-pull with one SSR guaranteed and grants nothing; `select_save` keeps it in slot 1 or 2; `select_confirm` grants the current record or a saved slot and closes the banner. |
| Card factor | `pity_target` picks the rate-up target among the SSR items. |

`server/gacha_test.py` checks rates against the captures and simulates 200,000 pulls per banner type to check the pity limits. With `--port` it also checks pulls, roster, duplicates and selective rescue on a server (it writes `account.json`).

**Team levels in battle.** Every story and Simulation snapshot, recorded or built, gets the team's current levels from the account, so levelling a combatant on this server makes it stronger in the next battle:

- **Base stats:** `char_combatant` `s_atk`/`s_def`/`s_hp`, plus the `combatant_level` increments for levels 2..L and the `combatant_ascend` increments. This is exact for every recorded character.
- **Level:** follows from the character's EXP on the `char_exp` curve.
- **Team totals:** the team's HP is the sum of its members' HP, and its ATK/DEF the average. These are moved by the same difference in every copy the snapshot keeps: the player, `battle_wt.char`, each equipment and relic's "without this item" copy, and `max_hp_init` / `init_curhp`.

Patching the recorded Lv 1 snapshot for a Lv 4 level-up reproduces the recorded Lv 4 snapshot exactly, value types included. Whole numbers must stay integers (`53`, not `53.0`); the client shows a black screen on a snapshot with `53.0`. The account seed also applies combatant level-ups recorded after the newest login. **Supporters in battle.** Every team member gets the supporter it has on the account (`SupporterSwap` in `server/snapshots.py`): a different supporter is swapped in, a member recorded without one gets one, a member with none on the account loses the recorded one, and a supporter that levelled up gets its new stats.

What a supporter brings into the battle state:

| Part | Source |
| --- | --- |
| Stats on the combatant (`S_PARTNER_BASE_ATK/DEF/HP`) and on the supporter entries (`S_*_INC_ADD_OUT`) | `char_partner` `default_*_add` plus `partner_level` increments; the level follows the supporter's EXP on its rarity's `char_exp` curve |
| Skill card `p_<id>`: cost, effects and each effect's `eff_value`; also in `ep_skill_deck` and the battle-start deck-setting action | `card(partner)`, `card(partner)@skill_eff` |
| Tactic passive, only when the combatant's class equals the supporter's `passive_condition_link_base_class_define_id`; level = limit break + 1 | `partner_passive` |
| — stat passive, e.g. `EFF_STAT_UP_PARTNER` `atk_inc_rate_8` → `S_ATK_INC_RATE_IN` 8, ATK + round((base + supporter ATK) × 8%) | `partner_passive@nb_eff` |
| — status effects (`c1`, `c2`), some with trigger conditions, and the effects they set up at battle start | `partner_passive` `link_cs_id`; copied from a recorded battle |
| A supporter added to a member recorded without one: unit id = team size + slot, an entry in stage `supporters` and init `sups`, a partner card (`ep_skill`) in `ep_skill_deck`, `deck_info.all` and the deck-setting action | as recorded |

The old supporter's card, passives and status effects are removed, together with their skills, triggers, conditions, the effects they set up, their opening actions and log entries. The new card takes over the old card's id. Status effects are copied with fresh ids from the newest recorded battle that has them (`copy_effects` in `server/team.py`), with their skills, triggers, conditions and opening actions (`action_cs_new`). Team totals follow exactly, including the deck-setting action's HP.

Checked against the recordings: Zatera ↔ Lillian on Tressa, and Owen without a supporter → Owen with 20035 (the stat passive, both status effects, card, deck lists and totals match the recorded battle, and the reverse removes it again). A supporter that was never in a recorded battle gets its stats, card and stat passive, but not its status effects; the server logs this.

`server/snapshot_test.py` checks the tables and formula against every captured snapshot and builds a snapshot for every story battle node and Simulation stage. With `--port` it also checks the server.

**Teams.** `lobby/team_savedata_update` and `team_character_update` are stored on the account (seeded from the login's `savedata_teams` / `teams` and later updates) and listed at login. A story battle uses save-data team `team_idx` (200), a Simulation battle its `savedata_team_idx`. When a battle's recorded team differs, each changed slot is rebuilt from the newest recorded story or Simulation battle that has the wanted combatant:

| Part of a member | Where it lives in the snapshot |
| --- | --- |
| Stats and level | `battle_stage_wt.chars[s-1]`, `battle_wt.chars[s-1]` |
| Cards, including the Ego skill card | `cardMap` entries with `char_id` = slot, stage `all`, `deck_info`, `ep_skill_deck`, the deck-setting action's `card_map` |
| Equipment (from the member's save data) | stage `equipments`, `relicMap`, `relicActionMap`, `relicStackMap` |
| Status effects | `csMap` entries of the member, its cards and equipment |
| Skills, triggers, conditions | `skillMap` entries of those cards and effects, the `stackMap` triggers they own (`stack_trigger`, `stackParentMap`) and their `condMap` conditions, registered in `timingMap` and `eventMaps` |
| Named triggers | `userStackMap` entries found only in recorded teams with this member |
| Supporter | stage `supporters`, init `sups`, its card and passives |

The copied records get fresh ids. Cards, units and equipment share one id space; skills, triggers, conditions and status effects each have a counter (`skill_id`, `stack_id`, `cond_id`, `cs_id`). The new member's cards take over the old member's card ids one for one, so the shuffled deck, the opening hand and the actions listing them stay valid. Extra cards go to the bottom of the deck, and a removed hand card is replaced by the top deck card. Team totals follow: player HP is the members' sum, ATK and DEF their average. Levels and supporters are then set from the account as above. The battle is made when the stage is entered: the client places the team on screen from the enter reply's `stage_info` (`chars`, `enter_chars`, `deck`, `equipments`, `player`, `supporters`, `enter_supporters`, which mirror `battle_stage_wt`), so these are copied from the prepared snapshot, and `battle_start` then sends that snapshot.

`server/team_test.py` rebuilds each recorded Simulation team from every other recorded team and compares the result with the real battle; with `--port` it also checks a server (it writes `account.json`).

**Limits:**

- Still replayed as captured: stage list, gacha history, supporter ascension and limit break.
- Gacha guesses, because these were never captured: what a duplicate **combatant** returns (taken here to be the constant's items, with no new character), the result shape for card-factor items, and the error reply for a refused pull or purchase. The per-character duplicate caps (`gacha_char_dup_max_*`) are not applied.
- Daily and weekly tasks: kills count every enemy of a won stage and Ego breaks count `ep_skill` uses, since the battle itself is not simulated. Achievements, season pass missions and collection counters (`accumulate_condition`) are still the recorded values.
- Currency and item changes recorded after the newest login (for example the gold spent on recorded level-ups) are not added to the seed; the account starts from that login's amounts.
- Chaos run rewards are the recorded ones (or a borrowed run's), added to the account. Story and Simulation rewards are computed.
- Uncaptured stages start with the opening wave described above. Chaos battles replay recorded snapshots with the run's team (the members of its enter reply), combatant levels and supporters applied as for story and Simulation; their stress and mental breaks (a mental break cuts max HP by a third) are the recorded ones. A map spot never recorded has no reply of its own.
- Chaos battles are played out by the live server, so a Chaos run's HP is approximated (`server/chaos.py`): it starts at the run's HP, each battle changes it by what the recorded battle did (from its `init_curhp` to its `battle_end` HP), a rest heals `EFF_HP_HEAL_PCT_SAFETY` % (20%) of max HP rounded down (the rest action's `old_hp` + `value` = `hp`), and any other reply tied to the map spot that matches the request exactly moves it as the recording did. Replies keyed by their parameters alone (reward picks, rests) may come from another recorded run, so they never move HP; max HP comes from the run's entry. Every reply of the run shows that HP, including the next battle's starting HP. Replaying the recorded run this way reproduces its HP at every step. Equipment choices and credits are still the recorded ones.
- Team members come from recorded battles: a combatant never recorded in a story or Simulation battle cannot join, and a member brings the deck and equipment it had in that recording. Teams with an empty slot keep the recorded team.
- At battle start, a shared trigger that reacts to another member's equipment keeps the state it had in the recording until the game re-checks it, and the free "lead" card is the recorded one rather than a fresh random pick.
- A supporter's status effects are copied from a recorded battle: one never used in a recorded battle has no status effects in battle. Supporter limit breaks (passive level) also need a recording at that level.

## Credits

- [ChaosZeroNightmare-AssetRipper](https://github.com/cznrip/ChaosZeroNightmare-AssetRipper) for pack and table decoding.
- [hub-czn-updated](https://github.com/steve1316/hub-czn-updated) (MIT) for the capture approach, server hosts and zstd dictionary.
- [UncleDecodeCZN](https://github.com/CaptainBexo/UncleDecodeCZN) for format research.
