# CZN game protocol notes

Based on capture `captures/20261117-150620-asia` (PC client `cznlive 1.853`, resources build 166, Asia server). View any capture with:

```powershell
.venv\Scripts\python.exe -I tools\czn_view.py captures\<session>\traffic.jsonl
.venv\Scripts\python.exe -I tools\czn_view.py captures\<session>\traffic.jsonl --full <seq>
```

## Transport

Everything goes over **one WebSocket**. No other HTTP requests were made to the game host.

- URL: `wss://<game host>:13701/api/`
- Request headers of note:
  - `User-Agent: Yuna WebSocket/0.1 Supercreative inc.`
  - `Sec-WebSocket-Protocol: game-v1` (the server must echo this subprotocol)
  - `X-App-Id: cznlive`
  - `X-App-NS: ssr-stove-261111`
- Frames are **text frames of plain JSON**. The zstd dictionary from hub-czn was not needed in this session; large responses may still use binary zstd frames.

## Message format

**Client → server**: always a JSON **array** of commands. The client batches several commands into one frame (up to 12 seen).

```json
[{"cmd": "item", "qid": 9, "seqnum": 1942582528, "ctk": 4239869, "cts": 1794902851000,
  "params": {"cmd": "get_item_list"}}]
```

| Field | Meaning |
| --- | --- |
| `cmd` | Command family (`auth`, `load`, `item`, `gacha`, ...) |
| `params.cmd` | Sub-command (`get_item_list`, `run`, ...). A handler key is `cmd/params.cmd`. |
| `qid` | Request id, starts at 1 per connection and increments. |
| `seqnum` | 0 on `helo`, then an opaque 32-bit value per message, likely derived from the `seqnum` the server returns in the `helo` reply (an anti-replay counter). A private server can ignore it. |
| `ctk` | Client tick in ms. |
| `cts` | Client wall-clock time in ms. |

**Server → client**: a single object for a single command, or an array of objects for a batch, in the same order.

```json
{"res": "ok", "items": [...], "service_server_time": 1794902851, "reset_resp": {...}, "qid": 9}
```

- `res`: `"ok"` on success. Every reply in this capture was `ok`, so the error format is still unknown.
- `qid`: echoes the request.
- `service_server_time`: Unix seconds, included in nearly every reply.
- `reset_resp`: state that changed due to a daily reset (for example `gacha_free_entities`), piggybacked on any reply.

### Entity and change shapes

Persistent objects are "entities" with `user_id`, `res_id` (a key into the client data tables), and a `version` counter that increments on every change.

Changes are reported as `{doc, diff}` pairs inside `add_result`, `dec_result` or `item_result`:

```json
"dec_result": {"currency": {"2000004": {"doc": {"res_id": 2000004, "amount": 50, "version": 6, ...}, "diff": -160}}}
```

`doc` is the full new entity and `diff` is the signed change.

## Connection sequence

| # | Direction | Message | Notes |
| --- | --- | --- | --- |
| 1 | s2c | `{"res": "session", "session": "<108 chars>"}` | Sent by the server immediately after the upgrade, before any client message. Probably used for reconnects. |
| 2 | c2s | `helo` | `params`: `device_id`, `device_platform`, `device_data` (platform, model, OS version, `client_version`, `patch_version: "{\"res\":166}"`), `publisher_uid` (STOVE member number), `user_nation`, `build_hash` (64 hex), `ctn`. |
| 3 | s2c | `helo` reply | `seqnum` (seed), `features: {"array_api": true}`, `notice_rollings`, `content_locks`. |
| 4 | c2s | `auth/auth_with_stove` | `user_access_token` (STOVE token, 384 chars), `guid`, `world_id` (`world_live_asia` / `world_live_global`), `client_version: "cznlive B853 P166"`, `text_region`, `voice_region`. |
| 5 | s2c | auth reply | `auth: {id, device_id, user_id, step, createAt, updateAt, deleteAt}`, `is_new`, `stove_nickname_no`. |
| 6 | c2s/s2c | `auth/req_cheetah_cookie` | Server returns `cheetah_cookie`, a ~4.7k-character JSON string encoding an array of single characters. This is probably an integrity challenge. |
| 7 | c2s/s2c | `load/user` | Full user profile: level, exp, nickname, day ids, month window. |
| 8 | c2s/s2c | `card_skin`, `tutorial_help`, `growth_guide`, `system/server_config`, `item`, `stage`, `unlock`, `story_system`, `mission`, `world`, `outgame_tutorial` (`get_*` calls) | Initial state loading. |
| 9 | c2s/s2c | `lobby/lobby_update` (`first_lobby: 1, from_title: true`) | ~25 KB: currencies, event schedules and more. |
| 10 | c2s/s2c | `guide_system`, `reddot`, `mail`, `shop`, `gacha`, `event`, `disaster`, `tower`, ... batches | The `disaster/get_list` batch reply is the largest (~340 KB). |
| 11 | c2s/s2c | `auth/req_very_cheetah_cookie` (`cookie`: 76 chars) | Client answers the challenge from step 6. The server replies a bare `ok`. |

After this, the client is in the lobby.

## Commands observed (47)

```
auth/auth_with_stove            load/touch_to_start          story_system/start_episode
auth/req_cheetah_cookie         load/user                    story_system/complete_episode
auth/req_very_cheetah_cookie    lobby/lobby_update           story_system/get_completed_episode_ids
card_skin/get_list              mail/get_mail_exist          system/server_config
chaos_assault/check_season_reset messenger/get_list          tower/get_tower
character/get_visit_list        mission/get_list             town/load_town_hide_ids
disaster/get_list               mission/sync_mission         trauma_code/get_list
event/get_list                  monster_archive/get_monster_archive_list
event_idle_tycoon/get_info      outgame_tutorial/get_outgame_tutorial_ids
gacha/get_list                  reddot/get_all               tutorial/enter_story_map_content
gacha/run                       shop/buy                     tutorial/log_story_start
growth_guide/get_growth_target  shop/get_list                tutorial/log_story_step
guide_system/get_list           stage/get_list               tutorial/log_story_step_end
helo                            unlock/get_unlock_list       tutorial_help/get_list
hyperspace/get_list             world/get_stage_info         world/play_continue_info
item/get_item_list              world/world_info             zero_orb/get_list
item/load_sort_setting
```

### Gameplay flows captured

- **Story episode** (a visual-novel node, not combat): `story_system/start_episode` → `tutorial/enter_story_map_content` → `tutorial/log_story_*` → `story_system/complete_episode`, which carries a `story_play_log` with an `events` array. The reply has `story_reward_result` with currency and item changes.
- **Shop**: `shop/buy {product_id: "gacha_ticket_1", price_type: "ITEM", amount: 1}` → `dec_result` and `add_result`.
- **Gacha**: `gacha/run {id: "gacha_pickup_combatant_30134", count: 1}` → `result`, `item_result` and the pulled character.

## Battles

Source: capture `captures/20261117-151334-asia`, which covers story battle nodes B1–B3 of chapter 1:

- B1: full auto with fast-forward, won.
- B2: auto, then retreat; then a retry played by hand, won.
- B3: team edited, auto, won.

### Flow

| Step | Request | Reply |
| --- | --- | --- |
| Team (optional) | `lobby/team_savedata_update {team_idx: 200, character_id_list: [1050, 1039, 1056]}` (`-1` = empty slot) | `ok` |
| Episode | `story_system/start_episode {res_id: "battle_node_01_01_2"}` (only on first entry, not on a retry) | `allow: true` |
| Enter | `story_stage/enter_story_simulation_stage {team_idx, story_map_simulation_id: "story_simulation_chaos_02", story_map_node_id}` | ~15 KB `stage_info` (deck, chars, equipments, `monsterStat`, floors, `enter_stamina`), `playing_stage_info` (`floor_info`, `wave_info`), `first_battle_bg` |
| Start | `battle/battle_start {}` | ~90 KB `snapshot: {seeds, cache}` |
| Manual play | `battle/card_use {source_id, target_id, battle_hash}` | `ok` + `dev_msg` |
| Auto play | `battle/card_auto_use {auto_card_use_action: {type: "card_use", card_id, target}, battle_hash}` | `ok` + `dev_msg` |
| Turn end | `battle/end_of_turn {turn, auto?, battle_hash}` | `ok` + `dev_msg` (includes monster moves) |
| End | `battle/battle_end {game_result: "BATTLE_RESULT_TYPE_REWARD", finished_condition: "default2"}` | `battle_info` (full final state), `floor`, `mission_condition`, `dev_msg` |
| Result | `stage/clear_stage {is_emergency_exit: false, is_accel_skip: false}` | `return_info` (`result: "CLEAR"`, exp, drops, `mvp`, `episode_stage_result`), `relics`, `stage_chars` |
| Retreat | no `battle_end`; `stage/clear_stage {is_emergency_exit: true}` | `return_info.result: "FAIL"`, 0 exp |
| Close | `world/play_continue_info`, then `world/confirm_stage_result` | `ok` |

Target `-1` means no target. Card and unit ids (`card_id`, `source_id`, `target_id`) are per-battle instance ids from the snapshot, not table ids. Card resource names in the logs (`c_1039_uni4`) do match the tables.

### Who simulates the battle

The client and the server **both** run the battle:

- **Client side:** it plays the battle locally. Replies to `card_use`, `card_auto_use` and `end_of_turn` contain no game state at all, only `ok`, a `dev_msg`, and sometimes `notice_rollings` and `content_locks`. So the client cannot be getting outcomes from the server.
- **Server side:** it replays each action. `dev_msg` is the server's own battle log, leaked to the client. It lists every card use, skill effect (`SKILL_EFF_CS_SET_ADD`), condition trigger, timing phase and monster card.
- **`battle_hash`:** `[step, rng_state, checksum]`, sent with every action so the server can detect a desync. `step` follows the turn count, and `rng_state` changes after random events.
- **The client trusts the server's verdict:** it sends `game_result` itself in `battle_end`, and the server's `clear_stage` reply decides the rewards.

No action was rejected in the capture, so the reply for a hash mismatch is still unknown.

### The battle snapshot (`battle_start` reply)

`snapshot.seeds`: `{"0": <rng seed>, "3": <ms timestamp>}`.

`snapshot.cache` has three parts:

| Part | Size | Contents |
| --- | --- | --- |
| `battle_init_wt` | ~0.7 KB | `seed`, `battle_res_id` (e.g. `base_00025`), `monsterStat.info` (`S_HP`, `S_ATK`, `S_DEF`, `S_DMG_DECREASE_RATE`), `max_hp_init`, `start_ep`, `shuffle`, `monster_lv`, `spot_type`, enter times. It also has debug flags: `set_monster_cheat`, `monster_tester`. |
| `battle_stage_wt` | ~13 KB | `chars`, `equipments`, `player`, `spark`, `stage_parameters`, `difficulty_level`, `story_simulation_info`, `mvp_info`, `cheat_info`. |
| `battle_wt` | ~87 KB | The full live battle state: `cardMap`, `condMap`, `action_blocks`, `chars`, `char`, `monsters`, `monsterPattern`, `monsterPhase`, `deck_info`, `ep_skill_deck`, `finish_conditions`, `dpt`, `eventMaps`, and more. |

The client starts its local simulation from this snapshot. Building it is the hardest part of a private server, because it is the server's battle engine state at turn 0.

**Waves.** `battle_wt.battle_step_mode` is `{battle_ids, pss, cur, type: "BATTLE_STEP_WAVE_MODE"}`. Only the first wave's monsters are in the snapshot. When a wave is beaten, the client spawns the next one itself from `battle_ids[cur]`; nothing is sent besides the usual card replies, whose `dev_msg` logs the new monsters. The `battle_end` reply's `battle_info` shows beaten waves moved to `retired_monsters` with `state: "death"`.

**Where the stage values come from** (checked against all 15 captured story and Simulation snapshots):

| Snapshot field | Table |
| --- | --- |
| `battle_ids`, `pss` | `wave_mode_stage_component.link_battle_id` / `link_powerstep_define_id`, reached through `story_map_simulation.stage_1_multiple_link` (story) or `simulation_content_list.stage_1_multiple_link` (Simulation). Simulation uses the row's own `link_powerstep_define_id` for every wave. |
| `monster_lv`, `tier_monster_stat_id` | `tier_monster_stat` (`link_tier_monster_stat_id` of the story or Simulation row) |
| `monsterStat.info` (`S_HP`, `S_ATK`, `S_DEF`, `S_DMG_DECREASE_RATE`) | `mon_stat` row named by `tier_monster_stat.stage_enter_link_mon_stat_id` |
| Monster `S_ATK`, `S_DEF`, damage reduction | Same as `monsterStat` |
| Monster `S_HP` | `round(S_HP × hp_revise(ps) / hp_revise(default_powerstep) × ps_offset × (stat_max_hp_pct_min + stat_max_hp_pct_max) / 200)`. `ps` is the monster's `ps` (a `powerstep_define` id), `ps_offset` the battle slot's `slotN_ps_offset_value`, the rest from the `monster` row. Exact for all 34 captured story and Simulation monsters. Chaos monsters vary within `hp_pct_min..max`. |

Entity ids are shared across the snapshot's maps: player characters, cards and relics come first, then monsters, their cards (`monsterCards`), conditions and stacks.

## Chaos runs, Simulation and more

Source: capture `captures/20261117-162000-asia`. It covers story 1-4 and 1-5, the Chaos and supporter tutorials, a full first Chaos run, a Simulation stage, B4, attendance and login rewards, gacha 1× and 10×, card-skin packs, and the shop. The full command list is in `docs/COVERAGE.md`.

### Chaos run flow

1. `chaos/enter_embody_chaos_stage {stage_component_res_id, chaos_info: {embody_info: {embody_chaos_define_id, embody_chaos_list_id}, chaos_id, is_psychosis_mode}}`
2. `stage/on_enter_stage`, then `stage/get_spot_info`
3. Repeat for each map spot:
   - `stage/enter_spot {info: {spot_id}}`
   - then one of the following, depending on the spot type:
     - **Encounter:** `encounter/get_options` → `roll_dice {info: {select_id}}` → `select_option` → `play_reward` → `nonbattle/select {select_resids, slot_id}` (pick equipment) → `continue` → `select_end` → `exit_encounter`
     - **Battle:** `battle/battle_start` … `battle_end` → `spot_reward/get_drop_item` → `spot_reward/get` → `spot_reward/get_ingame_currency {index}` / `get_card_copy` / `select` → `battle/reward_complete`
     - **Rest spot:** `safety_spot/enter` → `safety_spot/select {ability_id: "safety_ability_rest"}` → `safety_spot/exit`
   - `stage/get_nonebattle_effects` is requested between steps.
4. End of the run: `chaos_report_reward/battle_report_reward`, `get_chaos_reward_info`, `get_chaos_week_reward`, then `stage/clear_stage`.

New in-battle commands seen here:

- `battle/ep_skill {char_id, target_id, is_temp_ep_skill}`
- `battle/card_r_spark_select {source_id: {res_id, category}}`
- `monster_archive/monster_archive {monster_model_ids}`

### Other flows

| Feature | Request | Reply highlights |
| --- | --- | --- |
| Supporter | `character/set_partner {a_combatant_res_id, b_prime_supporter_id, ...}` | `characters` (both changed entities, with `partner_id`) |
| Level-up | `character/level_up {char_id, use_item_info: [{item_res_id, use_count}], is_supporter}` | `character`, `add_result`, `dec_result`, `mission_condition` |
| Team | `lobby/team_character_update {team_idx, character_id_list}` | `team {index, slot1..3, version}` |
| Gacha | `gacha/run {id, count: 1 / 10}` | `item_result` (cost; `{}` for a free pull), `list[count]` of `{index, res_id, is_new, is_prism, reward_character, reward_items}`, `gacha_pity_entity {pity_ssr_count, pity_ssr_cycle, pity_sr_count, pity_sr_cycle, gacha_count, mileage, rate_up_id}` |
| Gacha rates | `gacha/get_rate {gacha_id, clean_rate}` | `rates` (per 100,000), `pools` (pool ids per grade), `total_rate_info`. All of it follows from `gacha_list` + `gacha_pity` + `gacha_pool`. |
| Gacha list | `gacha/get_list` | `gacha_pity_entity_list`, `select_gacha_states [{gacha_list_id, gacha_count, has_in_progress_record, has_save_slot_1/2}]`, `select_completed_gacha_list_ids` |
| Selective rescue | `gacha/select_run {id}`, `gacha/select_save {id, slot}`, `gacha/select_confirm {id, source: "current"}` | run: `current_record.entries [{pool_id, res_id, is_new, is_prism}]` (nothing granted). save: `changed_slot`. confirm: the same `list` as `gacha/run`. |
| Card factor target | `gacha/pity_target {id, pool_id}` | `id`, `gacha_pity_entity` with `rate_up_id` set |
| Next stage | From a clear's reward screen, the client sends `enter_story_simulation_stage` for the stage after the one named by the clear reply's `stage_id` (no `start_episode`). | |

Gacha details from the captures:

- **Pity is shared per pity group.** For example, two different pickup-combatant banners continued one counter (12 → 13).
- **Duplicates.** A duplicate supporter still comes with a new instance in `reward_character`, plus `reward_items [{db_id, res_id: 2000012, count: 20, count_result, total_amount, total_use_amount}]`.
- **Locked instances.** SR and SSR supporters arrive with `lock: true`.
- **New combatants.** A new combatant's `reward_character` has no instance `id`, and the entry also carries `town_visit_info`.
| Simulation | `simulation/enter_savedata_stage {res_id: "growth_c_exp_1", drop_count, savedata_team_idx, is_boss_mode}` | |
| Attendance | `attendance/reward {event_id}`, `event/event_login_reward {event_id, reward_id}` | |

Some checks happen only in the client. Trying to buy with insufficient items shows "can't buy" without sending anything, so the server never sees it.

### Story rewards and account EXP

All captured values match the tables exactly:

- **Reward rows:** a story node (`nw_story_node_*`) links to `nw_story_reward_*` in `story_map_reward(chn)@story_map_reward.json`. A battle node (`battle_node_*`) links to `battle_reward_*` in `story_map_reward@story_map_reward.json`. Each row lists up to 8 `reward_<n>_link_item_id` / `reward_<n>_count` pairs.
- **Account EXP** is the "fake item" 3900013 (`account_exp_item_id` in `constant_meta`). Rewards carry it as `fake_items: {"3900013": {doc: {res_id, amount}, diff, fake_option: ["3900013"]}}`.
- **Where rewards appear:**
  - `complete_episode` puts them in `result.story_reward_result = {reward, exp_result}`.
  - A story battle's `clear_stage` puts them in `return_info.episode_stage_result = {res_id, story_reward_result, is_clear, account_title_level}`.
  - A retreat sends `{res_id, is_clear: false}`.
- **`exp_result`** is `{user_lv, user_exp, gain_exp}`. `user_exp` is the EXP within the current level. `clear_stage` repeats it as `gain_user_exp`, `result_user_lv` and `result_user_exp`.
- **`load/user`** keeps `user.lv` and the cumulative `user.exp`. Level L needs `account_level.require_exp[L]` more EXP to reach L+1. For example, level 10 with 2,000 EXP into the level is 13,300 cumulative.
- **Simulation** gives `simulation_content_list.exp` × `drop_count` as `gain_user_exp`, with no fake item.
- **Chaos** includes the 3900013 entry in `chaos_result.item_result`, while `gain_user_exp` stays 0.
- **Story battle missions** are three per node (`mission_<n>_link_story_map_condition_id`), worth 5 crystals each:
  - `CLEAR_STORY_SAVEDATA_BATTLE__ID`: clear the node.
  - `CLEAR_STORY_SAVEDATA_BATTLE__TURN_ID`: clear within `opt_1` turns (15 or 12).

  They are paid in `return_info.reward_story_mission`, reported in `mission_condition.condition.story_map_condition`, and listed at login in `mission/get_list` → `story_node_missions`. Battle commands carry no turn total, but `battle/end_of_turn {turn}` gives the last finished turn.
- **EXP materials:** `constant_meta` gives `combatant_exp_{common,rare,legend}_value` = 100 / 500 / 2000 for items 3100001–3100003. Supporter items 3100021–3100023 have the same values.

### Game files

The pack (`data/pack_files.tsv`, 92,913 files, from `tools/ripper-cli/build/Release/czn-list.exe`) contains only assets and data tables: textures, Spine, effects, Cocos Studio UI (`.csb`), sounds and `db/`. There are no scripts. Game logic and the command set live in the protected executable, so captures are the only source for the protocol.

## Implications for a private server

- **Single endpoint**: one TLS WebSocket server on port 13701 at `/api/` with subprotocol `game-v1` covers the whole game. There's no separate login or REST server to emulate.
- **TLS**: the client accepts a certificate signed by a CA in the Windows user Root store, as the mitmproxy capture showed. The server can therefore reuse the mitmproxy CA to issue a certificate for the game host.
- **STOVE login**: the launcher still signs in to STOVE and hands the client a token. The server receives it in `auth_with_stove` and can ignore it.
- **Anti-cheat challenge**: replaying a captured `cheetah_cookie` and accepting any `req_very_cheetah_cookie` works. This was confirmed in game against the replay server.
- **`seqnum`**: client seqnums only need validating on the real server. A private server can ignore them.
- **Data**: response `res_id` values match the extracted tables in `data/db/`, for example `account_initial_asset@account_initial_asset.json` for new accounts and `gacha*` tables for banners.
- **Battles**: the client simulates battles itself. This was confirmed in game: B1–B3 finished against the replay server, which answered card plays with recorded generic replies. So a private server does not need its own battle engine to make battles playable:
  - Reply `ok` to `card_use`, `card_auto_use` and `end_of_turn`.
  - Trust the client's `battle_end`.
  - Compute rewards in `clear_stage` from the tables.

  What the server must supply is the `battle_start` snapshot:
  1. Replay captured snapshots (enough for the captured stages).
  2. Then template them: swap characters, deck and monsters from `data/db`.
  3. Only later reproduce the server's battle engine.

## Still unknown

- The error reply format (no failures were captured), including what happens on a `battle_hash` mismatch.
- Whether the client needs the `battle_info` in the `battle_end` reply, or only `ok`.
- How the first wave's monster entries (`monsterPattern`, `monsterPhase`, `monsterCards`, their conditions and skills) are built from the tables. The client does this for later waves, but the server sends the first wave ready-made.
- How the player side of the snapshot (characters, deck, equipment stats) follows from the team and character levels.
- New-account creation (`is_new: true`) and its follow-up steps.
- Reconnect behaviour using the `session` value.
- When the server sends unsolicited pushes (none in this capture apart from `session`).
- How account level-up rewards (`account_level_reward`) are delivered. No reply in the captures carries them, so they probably arrive by mail.
- What a repeat clear of an already-cleared story node pays.
