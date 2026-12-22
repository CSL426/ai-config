# acg: lifecycle of agent sessions in herdr panes — inventory

Code: `the repository` at `b9bb1b4` (branch `feat/pickup-relaunch`, one docs commit ahead of `main`).
Read-only review. Nothing executed against live panes. herdr on this machine: 0.9.5.

Confidence labels used in every row:

- **[code]** read directly in the code at the cited line.
- **[inferred]** follows from the code path, not executed.
- **[not verified]** depends on what herdr or the agent CLIs do themselves.

Classification column: **auto** (happens without anyone running a command), **auto (opt-in, default off)**, **manual** (a command the user or agent must run), **doc-only** (only a skill/guide instruction tells the agent to do it), **missing**, **refused** (code deliberately declines).

---

## 0. Platform gates (referenced by every scenario)

The deciding gate is `pane_agents._is_proc_available`: `False` when `os.name == "nt"`, otherwise `Path("/proc").is_dir()`. **macOS has no `/proc`, so macOS fails exactly the same gate as Windows.** Every doc that explains the refusal names only "native Windows".

| Gate / behaviour | Linux | macOS | Windows | Evidence |
|---|---|---|---|---|
| `/proc` available | yes | **no** (no dir) | no (`os.name == "nt"`) | `pane_agents.py:224-227` [code] |
| `pane_pid()` (agent pid in pane, via `/proc/*/environ` HERDR_PANE_ID) | pid | `None` | `None` | `pane_agents.py:659-730`, gate at 675 [code] |
| running version / running exe → staleness | works | `""` → `stale=None` ("?") | same | `pane_agents.py:753-803`, `890-926` [code] |
| agy live conversation id (presence-lock fd) | works | `""` (falls back to herdr value) | same | `pane_agents.py:311-369`, gate 318; fallback 390-396 [code] |
| Codex `CODEX_HOME`/`CODEX_SQLITE_HOME` of a pane | read from environ | `{}` | `{}` | `pane_agents.py:230-254` [code] |
| `agents restart` | runs | **refused** | refused | `agents_restart.py:425-429` [code] |
| `handoff restart` (Codex) | runs | **refused** | refused | `handoff_restart.py:88-90` [code] |
| `handoff restart` (Claude, agy) | pid + herdr value | herdr `agent_session` only | same | `handoff_restart.py:158-168`, `pane_driver.py:309-317` [code] |
| `handoff name` for Codex | runs | returns `""` → CLI says "不在 herdr 窗格裡" (wrong) | same | `session_naming.py:217-227`, `commands/memory_handoff.py:96-103` [code] |
| `agents switch-account` | runs | **refused** | refused | `agent_helpers.py:604-608` [code] |
| `agents tidy` / nightly Codex tidy | runs | **raises** "無法讀取 /proc" | raises | `codex_archive.py:279-281`, `296-298`, `388-392` [code]; effect on nightly [inferred] |
| `agents close` archive of a Codex helper | archives | skips archive | skips archive | `agent_helpers.py:404-412` [code] |
| msg: merge local + herdr entry of one agent | merged | listed twice | listed twice | `messaging.py:420-437` (raw `/proc/{pid}/environ`), `607-641`; documented `plugin/skills/msg/SKILL.md:35-37` [code] |
| RC autostart "instance" key | `pid:<pid>` (new per process) | `session:<id>` (survives resume) | same | `rc_autostart.py:163` [code] |
| `--rc` already on cmdline check | `/proc/<pid>/cmdline` | always False | always False | `rc_autostart.py:76-84` [code] |
| `session_naming._alive` | `os.kill(pid,0)` | `os.kill` | always True | `session_naming.py:43-52` [code] |
| `processes.parent_pid` (handoff author fallback when `CLAUDE_CODE_SESSION_ID` unset) | `/proc/<pid>/stat` | `None` | Toolhelp snapshot | `processes.py:33-41`; used by `handoff.py:71-91` [code] |
| Detached worker spawn | `start_new_session` | same | `CREATE_NO_WINDOW` | `subproc.background`, used by `pane_driver.spawn_detached` [code] |
| Codex helper shell prep (unset wrapper, export CODEX_HOME) | runs | runs | skipped | `agent_helpers.py:151-175`, `352` [code] |
| `WINDOWS_MODE` | — | — | — | only `paths.py:49` and `memory_hooks.py:98` (journal entry repair, not lifecycle) [code] |
| `NATIVE_WINDOWS` | — | — | shell choice for statusLine/reminder | `handoff_reminder.py:432-455` [code] |

Docs that say "native Windows" but omit macOS: `plugin/skills/agents/SKILL.md:42`, `:134`; `ai_config/guide.py:448-449`, `:567-568`, `:747`; module docstring `agents_restart.py:10`.

---

## 1. A new version of the agent CLI or acg is installed

How updates happen: nightly `autoupdate` runs `claude update`, `codex update`, `agy update`, then herdr (only if no session runs), then `acg update` (`autoupdate.py:441-473`, `374-401`, `404-405`). Each CLI installs beside the old binary, so running sessions keep the old one (`autoupdate.py:8-10`) [code]. **The only automatic restart path is `nightly.run` → `agents restart --stale`, gated by `restart-sessions` (default off)** (`nightly.py:86-99`, `autoupdate.py:528-541`). Manual `acg update` (`commands/update.py:464-478`) and `acg autoupdate run` (`autoupdate.run`, no restart call) never restart anything [code]. Staleness is consumed only by `agents_restart.list_pane_agents` (`agents_restart.py:195-197`); grep `pane_stale|\.stale\(` over `ai_config/`, `plugin/`, `gui/src` finds no other consumer (only unit tests in `tests/test_pane_agents.py`), so **no hook tells a running stale session it is stale** [code].

### 1a. Agent CLI binary

| Agent | Platform | Behaviour | Class | Evidence |
|---|---|---|---|---|
| Claude | Linux | Running pane keeps old binary. `agents list` marks STALE by session-record `version` vs `claude --version`, plus exe path. `restart --stale` restarts idle, empty-box panes only; nightly runs it only with `restart-sessions enable`. | auto (opt-in, default off) / manual | `pane_agents.py:777-803`, `836-852`, `890-926`; `agents_restart.py:170-212`; `commands/agents.py:119-129`; `nightly.py:93-99` [code] |
| Claude | macOS | `stale=None` ("?"). `--stale` selects nothing and prints "沒有需要重開的舊版 agent 窗格", exit 0. Nightly restart is a silent no-op. | missing | `commands/agents.py:124-127`; gate §0 [code] |
| Claude | Windows | Same as macOS. | missing | same [code] |
| Codex | Linux | Version from `/proc/<pid>/exe` `.../releases/<ver>-<triple>/`; same opt-in restart. Shared `app-server` daemon is not restarted by a TUI restart. | auto (opt-in) / manual | `pane_agents.py:801-802`, `844-852`; daemon behaviour [not verified] |
| Codex | macOS | No detection, no restart. | missing | §0 [code] |
| Codex | Windows | Same. | missing | §0 [code] |
| agy | Linux | No semver; stale when exe ends `.old` / ` (deleted)` or differs from installed exe. Same opt-in restart. | auto (opt-in) / manual | `pane_agents.py:874-887`, `789-790` [code] |
| agy | macOS | No detection, no restart. | missing | §0 [code] |
| agy | Windows | Same. | missing | §0 [code] |

### 1b. acg binary, acg plugin, herdr (agent-independent)

| Thing updated | Behaviour | Class | Evidence |
|---|---|---|---|
| acg binary | Every `acg` call is a new process; hooks, statusLine and the timer call the stable launcher, so the next call uses the new acg. A detached worker already running (handoff restart, rc autostart, self-restart) finishes on the old code. | auto | `paths.py:159-171`; `hooks.py:231`; `handoff_reminder.py:237-245`; `pane_driver.py:664-688` [code]; worker point [inferred] |
| acg plugin (`/acg:*` skills) in a running Claude/Codex/agy | `acg update` refreshes the plugin on disk (`claude_plugin.ensure`; frozen builds through `__claude-plugin` in the new exe). Nothing marks a session stale for a plugin change: `stale()` only compares CLI version/exe. Whether a running session reads the new SKILL.md is not known. | missing (detection) | `commands/update.py:476-478`, `506-520`, `549-556`; `pane_agents.py:890-926` [code]; session reload [not verified] |
| herdr | Not updated while any herdr session runs; marked ⚠ for the user. After a manual `herdr update`, integrations can go outdated; only `acg apply` (herdr category) reinstalls them; autoupdate does not. | manual | `autoupdate.py:374-401`; `herdr.py:484-521`, `593-614` [code] |

---

## 2. Restarting a pane to apply an update

Flow (`agents restart <pane>` / `--stale`): `/proc` gate (425-429). Caller's own pane goes to a detached `__agents-restart` (431-438, 245-248, 577-592). Then: quiet-idle check (254-296), empty-box check (456-460), pane lock (478-483). Identity is read: Codex via typed `/status`, others via record/herdr (328-332). `/exit` (517), then the resume command is typed into the shell (335-348, 351-379). It verifies the same session id and, for Claude with `--rc`, the bridge and "remote-control is active" banner (299-325). Retry once (531-546); never leave a bare shell (405-408, 548). On failure: hook log + herdr notification + SessionStart notice (411-414; `memory_hooks.py:312-328`) [code].

| Agent | Platform | Resume same session | Remote Control | Names | Class | Evidence |
|---|---|---|---|---|---|---|
| Claude | Linux | `/exit` → `claude -r <sid> [--rc]`, verified same id | `--rc` if old record had `bridgeSessionId` or `agents rc enable`; bridge id + banner verified | herdr **agent** name restored via `herdr agent rename`. Pane **label** not touched (persistence across exit [not verified]). Claude `/rename` name comes back with `-r` [not verified]; `sync_herdr` re-applies it on next SessionStart/prompt | manual / auto (opt-in nightly) | `agents_restart.py:335-348`, `503-505`, `222-243`, `542`; `pane_agents.py:120-124`; `session_naming.py:131-151` [code] |
| Claude | macOS | Refused. User can `/exit` and `claude -r <id> --rc` by hand. | After a hand resume without `--rc`, RC autostart is keyed `session:<id>` and already recorded → not retried | — | refused | `agents_restart.py:425-429`; `rc_autostart.py:95-100`, `163-165` [code]; RC effect [inferred] |
| Claude | Windows | Same as macOS. | Same. | — | refused | same |
| Codex | Linux | `/status` reads thread, `/exit`, compare printed `codex resume <id>`, then `CODEX_HOME=… [CODEX_SQLITE_HOME=…] command codex resume <id>` | n/a (no RC in Codex) | herdr agent name restored; Codex thread name [not verified] | manual / auto (opt-in) | `agents_restart.py:328-341`, `514-529`; `pane_driver.py:497-552`, `573-602`; `pane_agents.py:125-134` [code] |
| Codex | macOS | Refused. | n/a | — | refused | §0 |
| Codex | Windows | Refused. | n/a | — | refused | §0 |
| agy | Linux | `/exit` → `agy --conversation=<id>`; id from presence-lock fd | n/a | herdr agent name restored | manual / auto (opt-in) | `pane_agents.py:135-136`, `311-369` [code] |
| agy | macOS | Refused. | n/a | — | refused | §0 |
| agy | Windows | Refused. | n/a | — | refused | §0 |

RC controls: `acg agents rc enable|disable|status` writes `claude/remote-control.json` in the data repo (`rc_autostart.py:37-73`; `commands/agents.py:167-209`). The SessionStart worker is Claude-only and needs the `memory-entry` hook (`memory_hooks.py:331-339`, `366`; `hooks.py:53-60`; warning `commands/agents.py:183-187`). The worker waits for the turn, types `/remote-control` and verifies the banner (`rc_autostart.py:136-226`) [code]. Grep `remote-control` repo-wide: no other code path enables RC on an already-running pane. The msg skill tells the agent to run `acg agents send <pane> "/remote-control"` by hand (`plugin/skills/msg/SKILL.md:50-51`) [code].

---

## 3. Writing a handoff and auto clear + pickup in herdr

`handoff write` itself never clears. Inside herdr it only prints "執行 acg memory handoff restart…" (`commands/memory_handoff.py:51-55`). Running `restart` is a skill instruction, used only when the user asked to hand off and continue here (`plugin/skills/handoff/SKILL.md:91-107`) [code]. `restart` → `handoff_restart.schedule` (`handoff_restart.py:64-99`). It needs a pending thread (102-122); one background job per pane (`pane_driver.py:646-661`). The detached worker waits ≤30 min for quiet (125-140, 209-210) and takes the pane lock. It re-checks the conversation and that the thread is still pending (220-225), types the new-conversation command (226), waits for a new session id (175-206) and then for stopped (231). It types the pickup text (233; `pane_agents.py:152-161`). Failures go to the hook log + herdr notification (148-155, 236-246) [code].

| Agent | Platform | Behaviour | Class | Evidence |
|---|---|---|---|---|
| Claude | Linux | `/clear` → wait for new id (herdr `agent_session` first, else `sessions/<pid>.json`) → `/acg:pickup` (no thread: relies on the session name surviving `/clear`). | doc-only trigger, then auto | `handoff_restart.py:43-49`, `209-233`; `pane_agents.py:372-403`; `handoff.py:125-132`, `446-472` [code] |
| Claude | macOS | Same, but the session id comes only from herdr's `agent_session` (no pid). Works only if the herdr Claude integration reports the new id after `/clear`. | doc-only trigger, then auto | `handoff_restart.py:158-168` [code]; herdr update after `/clear` [not verified] |
| Claude | Windows | Same as macOS. | same | same |
| Codex | Linux | Needs `CODEX_THREAD_ID`; pane found by `resolve_codex_pane` (working pane whose cwd contains the tool cwd). `/new` → auto-accept the "current worktree" picker → `/status` until a new thread → types "執行 acg memory handoff claim '<線>'…". Thread name required. | doc-only trigger, then auto | `handoff_restart.py:66-91`, `226-233`; `pane_agents.py:547-607`, `159-161`; `pane_driver.py:555-570`, `621-632` [code] |
| Codex | macOS | Refused at schedule ("沒有 /proc 的系統不支援;請自己 /new"). | refused | `handoff_restart.py:88-90` [code] |
| Codex | Windows | Same. | refused | same |
| agy | Linux | `/clear` → new id from presence lock → plain claim instruction (thread required). | doc-only trigger, then auto | `pane_agents.py:177-183`, `390-393` [code] |
| agy | macOS | Schedules (no refusal), but without `/proc` the id comes from herdr's antigravity value, which "only updates on hook turns (staying stale after /clear)". `_fresh_session` would then wait 120 s and stop with "對話沒有換新;沒有接著 pickup". The docs claim agy works with no caveat. | likely broken | `pane_agents.py:380-396`; `handoff_restart.py:175-206`; `STEP_LIMIT = 120.0` at `handoff_restart.py:25` [inferred]; docs `guide.py:558-563`, `plugin/skills/handoff/SKILL.md:94-102` |
| agy | Windows | Same as macOS. | likely broken | same [inferred] |

---

## 4. Picking up (`handoff claim`, `/acg:pickup`)

If the line being claimed was written by this same conversation and we are in herdr, `claim` does not claim it. It schedules the same clear+pickup job instead (`commands/memory_handoff.py:118-162`; `handoff.py:494-505`) [code]. **Nowhere in this path (or in `handoff_restart`) is the pane's binary compared with the installed one.** `/clear` (Claude, agy) and `/new` (Codex) keep the same process, so a pane on an outdated CLI stays outdated across every handoff cycle (same grep over `ai_config/`, `plugin/`, `gui/src`: no consumer outside `agents_restart`) [code]. This matches the expected "missing".

| Agent | Platform | Behaviour | Stale relaunch before pickup | Evidence |
|---|---|---|---|---|
| Claude | Linux | Self-written line detected by `author == CLAUDE_CODE_SESSION_ID` (or ancestor session record, or herdr value) → schedules `/clear` + `/acg:pickup`. | **missing** (same process) | `memory_handoff.py:128-162`; `handoff.py:94-103` [code] |
| Claude | macOS | Same detection (env var; ancestor walk returns nothing without `/proc`). | missing (and undetectable, §0) | `processes.py:33-41` [code] |
| Claude | Windows | Same; ancestor walk works through Toolhelp. | missing (undetectable) | same |
| Codex | Linux | **Self-claim detection never fires.** `handoff.write` stores `author=session_id()`, which only reads `CLAUDE_CODE_SESSION_ID` or Claude session records, so a Codex-written note has `author=""`. `claim` looks up `me` only when some note has an author (line 130), and `written_by_this_session` needs `author == me`. Result: claim proceeds without clearing, contrary to the pickup skill ("Claude Code、Codex、Antigravity 皆適用") and the guide. | missing | `handoff.py:94-103`, `375`, `494-505`; `memory_handoff.py:129-137` [inferred]; docs `plugin/skills/pickup/SKILL.md:51-54`, `guide.py:553-557` |
| Codex | macOS | Same as Linux. | missing | same |
| Codex | Windows | Same. | missing | same |
| agy | Linux | Same as Codex (author empty). | missing | same [inferred] |
| agy | macOS | Same. | missing | same |
| agy | Windows | Same. | missing | same |

Constraint any fix must respect: a fresh `claude` (not `-r`) has no session name. A bare `/acg:pickup` then fails with "讀不到這個 session 的名稱" (`handoff.py:457-459`). The relaunch has to pass the thread name(s) explicitly, or restore the name first [code].

---

## 5. Context nearly full (`handoff-reminder`)

| Agent | Platform | Behaviour | Class | Evidence |
|---|---|---|---|---|
| Claude | Linux | statusLine wrapper records used %; once per threshold crossing, `UserPromptSubmit`/`PostToolUse` injects context telling the agent **not** to mention it. The status line shows "Context N% · 建議準備 /acg handoff". It does not write a handoff, `/clear` or restart. Reset on PreCompact/SessionEnd. **No herdr-specific behaviour** (the module never reads `HERDR_*`). The handoff skill forbids `restart` when the agent itself decides context is full. | auto reminder (opt-in via `memory enable` / `remind enable`); handoff manual | `handoff_reminder.py:307-370`, `390-429`; `hooks.py:63-70`; `plugin/skills/handoff/SKILL.md:27-30`, `104-107` [code] |
| Claude | macOS | Same. | same | same |
| Claude | Windows | Same; statusLine runs through Git Bash or PowerShell. | same | `handoff_reminder.py:432-455` [code] |
| Codex | all | None (Claude settings.json only). | missing | `handoff_reminder.py:139-145`; skill `:27` "Claude Code 專用" [code] |
| agy | all | None. | missing | same |

---

## 6. Messaging another agent

`acg msg send`: `resolve` → if the peer runs in a herdr pane, herdr types into it (`messaging.py:1219-1245`, `1179-1195`; `pane_driver.py:390-410`). Claude outside herdr goes through the `claude-msg` channel only (`messaging.py:328-363`, `738-753`). Codex addressed by thread id goes through its daemon queue (`messaging.py:1198-1210`, `775-790`) [code]. **Unknown target:** `MessagingError("找不到在線上的…;用 acg msg list 看有誰")`, exit 1 (`messaging.py:689`; `commands/msg.py:143-145`). **No automatic fallback and no automatic RC enabling** [code]. Grep `SendMessage|ListAgents`: no code, only `memory_paths.py:88`, `plugin/skills/msg/SKILL.md:11,47`, `plugin/skills/handoff/SKILL.md:36`. The "use herdr, then send `/remote-control`, then report" fallback exists only in the msg skill, added on this branch (`plugin/skills/msg/SKILL.md:47-52`), and is not in `guide.py` [code].

| Agent (target) | Platform | Behaviour | Class | Evidence |
|---|---|---|---|---|
| Claude | Linux | In herdr: typed via herdr, one merged row. Outside herdr: needs `claude-msg`, else listed ○ "只能發訊息、收不到". Built-in SendMessage/ListAgents need RC: acg does nothing; RC only exists via `agents rc enable` (indirect). | auto routing; fallback doc-only | `messaging.py:607-641`, `358` [code] |
| Claude | macOS | Same, but the agent is listed twice (local record + herdr pane). Both rows reach it. | same | `messaging.py:420-437` [code] |
| Claude | Windows | Same as macOS. The channel uses a named pipe. | same | `messaging.py:320-326`, `742-746` [code] |
| Codex | Linux | Addressed by pane/herdr name → herdr. By thread id → daemon `thread/queue/add`. Merge by start time. | auto | `messaging.py:1198-1210`, `490-506` [code] |
| Codex | macOS | Same, no merge. | auto | §0 |
| Codex | Windows | Daemon reached via `codex app-server proxy`; no merge. | auto | `messaging.py:14-17`, `139-160` [code] |
| agy | Linux | Only through herdr. Outside herdr: ○ "收不到外部訊息". | auto (herdr) / unreachable | `messaging.py:366-395`, `644-651` [code] |
| agy | macOS | Same, listed twice. | same | `messaging.py:644-651` [code] |
| agy | Windows | Same. | same | same |
| any | cross-machine | `<pane-or-name>@<label>` over `herdr --machine`; listing needs `--remote`; no reply command is attached. A label that is not saved falls through to the generic "找不到". | manual | `messaging.py:663-686`, `580-604`, `1232-1233`; `pane_driver.py:97-116` [code] |

---

## 7. herdr restarts or the machine reboots

herdr's own `[session] resume_agents_on_restore` defaults to `true` in herdr 0.9.5 (`herdr --default-config`: "Requires official integrations that report session refs"); this machine's `~/.config/herdr/config.toml` does not override it [code: external]. acg never sets it (grep `resume_agents_on_restore`: only the docstring `rc_autostart.py:3`). It syncs `config.toml` only as a whole file (`herdr.py:276-300`, `484-531`). acg installs/updates the herdr integrations for each installed CLI and every `CODEX_HOME`, but only on `acg apply` (`herdr.py:357-386`, `484-521`, `593-614`). acg has no code that starts the herdr server after boot [code].

| Agent | Platform | Comes back? | RC | Names | Class | Evidence |
|---|---|---|---|---|---|---|
| Claude | Linux | herdr resumes it (needs integration) | herdr resumes without `--rc` (per acg docstring). SessionStart RC worker re-enables it if `agents rc enable` + memory-entry hook; the new pid is a new instance. | herdr agent name re-synced from the Claude session name on every SessionStart/prompt (named sessions only) | herdr auto; RC auto (opt-in) | `rc_autostart.py:1-14`, `136-175`; `session_naming.py:131-151`; `memory_hooks.py:282-290`, `365-366` [code]; herdr resume [not verified] |
| Claude | macOS | Same | **Likely not re-enabled**: instance key `session:<id>` survives the restore, and the attempt file lives in persistent `~/.local/state/acg`, so `_already_attempted` skips it if this pane id + session was auto-RC'd before. | same sync | RC missing | `rc_autostart.py:87-100`, `163-165`; `autoupdate.py:31-33` [inferred]; pane id kept across restore [not verified] |
| Claude | Windows | Same | Same as macOS. | same | same | same |
| Codex | Linux | herdr resumes it. Which `CODEX_HOME` is used is up to herdr. | n/a | acg does nothing: no acg SessionStart hook for Codex (memory-entry is Claude settings only) | herdr auto; acg missing | `hooks.py:53-60` [code]; CODEX_HOME on restore [not verified] |
| Codex | macOS | Same. | n/a | Same. | same | same |
| Codex | Windows | Same (integration `.ps1`). | n/a | Same. | same | `herdr.py:29` [code] |
| agy | all | herdr resumes it. | n/a | acg does nothing. | herdr auto | same |
| helpers | all | Ownership records are keyed by herdr `terminal_id`. If restore gives new terminal ids, `agents close` refuses "不是 acg 建立的幫手窗格". | missing? | `agent_helpers.py:97-115`, `392-399` [code]; id change [not verified] |

Restored sessions get no acg announcement apart from the general SessionStart failure notices (Claude only).

---

## 8. Session naming across restarts and clears

`acg memory handoff name <名稱>` → `session_naming.schedule` → detached `rename_now`. It waits for the turn, re-checks the conversation under the lock, types `/rename <name>` for **Claude and Codex**, and runs `herdr agent rename <derived>` for all three. The herdr **pane label** is not touched (`session_naming.py:176-227`) [code]. The nudge to take a name is Claude-only (`session_naming.py:103-128`). The herdr name re-sync is Claude-only (`session_naming.py:131-151`) [code].

| Agent | Platform | Name / rename | Across `/clear` | Across `agents restart` | Across herdr restore | Evidence |
|---|---|---|---|---|---|---|
| Claude | Linux | `/rename` + herdr agent name | Claude name kept (handoff relies on it); herdr name kept (same process) | herdr agent name restored; sync re-applies | sync re-applies (named sessions) | `handoff.py:125-132`; `agents_restart.py:228-243`; `session_naming.py:131-151` [code]; Claude behaviour [not verified] |
| Claude | macOS | Same (session id from herdr value). | same | restart refused | same | §0 |
| Claude | Windows | Same. | same | restart refused | same | §0 |
| Codex | Linux | `/rename` typed + herdr name (needs pane pid) | herdr name kept; Codex name [not verified] | herdr agent name restored | not handled by acg | `session_naming.py:217-221`, `192-194` [code] |
| Codex | macOS | `schedule` returns `""` → CLI prints "不在 herdr 窗格裡,沒辦法自動改名" (wrong reason) | — | refused | not handled | `session_naming.py:217-224`; `memory_handoff.py:102-103` [code] |
| Codex | Windows | Same as macOS. | — | refused | not handled | same |
| agy | Linux | herdr agent name only (no `/rename`) | herdr name kept | restored | not handled | `session_naming.py:192-194` [code] |
| agy | macOS | herdr name only. Identity check through herdr value; stale after `/clear` [inferred]. | — | refused | not handled | `handoff_restart.py:158-168` |
| agy | Windows | Same as macOS. | — | refused | not handled | same |

Doc drift: `plugin/skills/handoff/SKILL.md:56` says the automatic `/rename` is "限 Claude Code", but the code also types it into Codex (`session_naming.py:192-193`).

---

## 9. Helpers (`acg agents spawn/send/close/switch-account/remove-worktree/tidy`)

| Command | Linux | macOS | Windows | Lifecycle gaps | Evidence |
|---|---|---|---|---|---|
| `spawn` | Splits a pane or opens a tab; `herdr agent start <helper-hash> --kind <k>` starts a **fresh process of the installed CLI**. Codex: `--env CODEX_HOME=<best account>` + shell prep. Claude helper gets RC only through the opt-in SessionStart worker (helpers are not excluded). | same | Codex shell prep skipped (only `--env`). | **Reusing an idle helper has no staleness check**: work can go to an old-binary helper. `_idle_helpers` skips a helper when `note.author == session`. With Codex/agy-written notes (author `""`) and helpers whose session is unreadable (`""`), every such helper counts as busy. | `agent_helpers.py:177-198`, `212-263`, `266-362`; `rc_autostart.py:136-175` [code]; `""==""` [inferred] |
| `send` | `type_into_agent(allow_working=True)` | same | same | none specific | `agent_helpers.py:365-389` [code] |
| `close` | Closes acg-owned pane; archives a verified Codex thread | closes, skips archive | closes, skips archive | ownership keyed by `terminal_id` (see §7) | `agent_helpers.py:392-430` [code] |
| `switch-account` | Codex only: `/status` → `/exit` → resume under another `CODEX_HOME`; falls back to the original account | refused | refused | Docs say "native Windows" only | `agent_helpers.py:597-608`; `plugin/skills/agents/SKILL.md:134`; `guide.py:747` [code] |
| `remove-worktree` | Refuses while any pane's cwd is inside | same | same | none | `agent_helpers.py:433-465` [code] |
| `tidy` | Archives disposable Codex threads | **raises** "無法讀取 /proc" | raises | `protected_threads` calls `active()` unconditionally. **Executed:** `codex_archive.tidy(dry_run=True)` with `PROC_ROOT` pointed at a missing directory raised `RuntimeError: 無法讀取 /proc…`. The nightly tidy is on by default (`tidy_enabled` → True when unset) and runs with `scheduled=True`. On macOS/Windows with Codex installed the nightly run should therefore fail every night and show up as a SessionStart "自動更新有步驟失敗" [inferred for the nightly part]. | `codex_archive.py:279-281`, `296-298`, `388-392`; `autoupdate.py:410-438`, `465-468`, `548-555`; `memory_hooks.py:243-258` |
| helpers after an update | Ordinary herdr agents, so included in `restart --stale` (Linux, opt-in) | not | not | — | `agents_restart.py:170-212` [code] |

---

## 10. Other single-platform / single-agent / doc-vs-code findings

| Finding | Kind | Evidence |
|---|---|---|
| Codex/agy sessions get none of the `memory-entry` SessionStart features: failed-autoupdate/restart/push notices, name sync, RC (n/a). | single-agent | `hooks.py:53-60`; `memory_hooks.py:342-366` [code] |
| `others_left_by_this_session` matches on `other.author == note.author`. For a Codex/agy write both are `""`, so it lists every authorless open line in the project as "this session's other lines". | bug (Codex/agy) | `handoff.py:475-485`; `memory_handoff.py:39-47` [inferred] |
| Pickup skill and guide say self-claim → auto clear works for Codex and agy; the code cannot detect it for them (§4). | documented, not implemented | `plugin/skills/pickup/SKILL.md:51-54`; `guide.py:553-557` |
| agy handoff restart is documented as working everywhere; without `/proc` it likely times out (§3). | documented, not implemented (macOS/Win) | `guide.py:558-563` |
| "No /proc = native Windows" wording everywhere; macOS behaves the same. | doc gap | §0 list |
| `restart --stale` reports "nothing to restart" when staleness is unknown ("?") for every pane. | misleading output | `commands/agents.py:124-127` |
| The msg fallback (herdr first, then `/remote-control`) is only in the msg skill, not in `guide.py` or `--help`. | surface gap | `plugin/skills/msg/SKILL.md:47-52`; grep `ListAgents` in `ai_config/`: none |
| The GUI has a `restart-sessions` toggle but no `agents rc` toggle or pane-agent list. | surface gap (AGENTS.md "Surfaces") | `gui_management.py:538-547`; `gui/src/automation.ts:229-230, 295`; grep `remote.control` in `gui/`: none |
| `/rename` "限 Claude Code" in the handoff skill, but the code types it into Codex too. | doc drift | `plugin/skills/handoff/SKILL.md:56`; `session_naming.py:192-193` |
| `handoff name` on Codex without `/proc` says "not in a herdr pane". | wrong message | `memory_handoff.py:102-103` |
| herdr integrations are refreshed only by `acg apply`, not after any herdr update. | manual | `herdr.py:484-521` |

---

## Gaps

1. **high**: Pickup never relaunches a stale binary. `/clear`/`/new` keep the old process, so a pane can stay on an old CLI through every handoff cycle. *Fix:* in `handoff_restart.restart`, when `pane_agents.pane_stale(kind, pid)` is True, replace the clear step with `pane_driver.exit_agent` + `type_into_shell` of a **fresh** launch (`claude [--rc]` when bridge/rc enabled; `CODEX_HOME=… command codex`; `agy`). Wait settled, restore the herdr agent name (reuse `agents_restart._restore_agent_name`), then **restore the Claude session name (`/rename`) and also** type pickup with explicit thread name(s). Both are needed: a fresh Claude has no name, so a bare `/acg:pickup` fails (`handoff.py:457-459`), every later nameless claim fails, and `sync_herdr` (which acts only on a chosen name) stops. Linux only; keep `/clear` elsewhere.
2. **high**: Self-claim detection is dead for Codex/agy. `handoff.write` sets `author` only from Claude's id, so `claim` never schedules clear+pickup, contrary to the pickup skill and the guide. *Fix:* when `CLAUDE_CODE_SESSION_ID` is absent, set `author` in exactly the form `claim` compares against: the lowercased `CODEX_THREAD_ID` for Codex, and for agy what `commands/memory_handoff.py:135` looks up (`_session(_agent(pane), pane)`). Add a test that replays a Codex-written line.
3. **medium**: No staleness signal reaches a running session. Only `agents list` consumes it. *Fix:* the Claude SessionStart hook prints one line when its own pane's `pane_stale` is True, suggesting `acg agents restart <pane>` or a handoff.
4. **medium**: macOS has no `/proc`, so stale detection, restart, switch-account, Codex handoff restart and tidy all fail there. The docs say "native Windows" only. *Fix:* reword the docs and the `--stale` output ("staleness unknown on this platform") instead of "nothing to restart".
5. **medium**: The nightly `restart-sessions` is a silent no-op on macOS/Windows. *Fix:* `_run_restart --stale` warns and exits non-zero when every pane is `stale=None` on a no-`/proc` host; `restart-sessions enable` warns there too.
6. **medium**: agy `handoff restart` on macOS/Windows likely waits 120 s and gives up (herdr's agy id goes stale after `/clear`). *Fix:* refuse at `schedule` for agy when `pane_pid` is None, as Codex does, and add the caveat to the docs.
7. **medium**: Codex tidy raises without `/proc` (verified by a dry run with `PROC_ROOT` redirected). The nightly tidy is on by default, so on macOS/Windows with Codex it probably fails every night and nags at SessionStart. *Fix:* `_tidy_codex` returns a skipped Step when `/proc` is absent.
8. **medium**: RC autostart on macOS/Windows is keyed `session:<id>` in persistent state, so a resumed or restored session is never re-RC'd. *Fix:* include the herdr `terminal_id` (or the SessionStart `source`) in the instance key.
9. **medium (not verified)**: A plugin update is invisible to running sessions and is not part of staleness. *Fix:* compare the loaded plugin version (the `CLAUDE_PLUGIN_ROOT` path) with the installed one at SessionStart.
10. **low**: Codex/agy get no SessionStart notices, name sync or context reminder. *Fix:* project the notices through `shared_hooks` (Codex supports SessionStart).
11. **low**: Authorless notes match each other (`others_left_by_this_session`, `_idle_helpers`). *Fix:* require a non-empty author.
12. **low**: Idle-helper reuse ignores staleness. *Fix:* skip stale helpers in `_idle_helpers`.
13. **low**: Codex `handoff name` without `/proc` reports "not in herdr". *Fix:* return a reason from `schedule`.
14. **low**: Doc drift: `/rename` "限 Claude Code"; the msg fallback is missing from `guide.py`; the GUI has no `agents rc` toggle. *Fix:* sync the guide and skill; add the toggle or record the GUI exemption.
15. **low**: herdr integrations are not refreshed after a herdr update. *Fix:* run the integration part of `herdr.plan()`/`finish()` after the autoupdate herdr step.
16. **low (not verified)**: Helper ownership records may orphan after a herdr restore if `terminal_id` changes. *Fix:* fall back to the herdr agent name `helper-<hash>`.
