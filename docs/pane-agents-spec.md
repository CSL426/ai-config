# Agents in herdr panes: one layer for Claude, Codex and agy — spec

Status: Draft (2026-12-08)

## Why

acg drives agents in herdr panes in three places and each one only knows
Claude: `handoff_restart.py` (clear and pick up after a handoff),
`session_naming.py` (/rename), and the planned restart-on-update. The
three tools differ in a handful of facts; put those facts in one module and
build every flow on it.

## Verified facts (2026-12-08, Linux, Claude Code 2.1.339, Codex 0.174.0, agy 1.5.25, throwaway herdr panes)

| | Claude | Codex | agy |
|---|---|---|---|
| herdr `agent` kind | `claude` | `codex` | `agy` |
| session id while running | herdr `agent_session`; `~/.claude/sessions/<pid>.json` | herdr `agent_session` only sometimes; `/status` → Session tab shows `Session: <uuid>` | herdr gives none; the agy process holds an open fd on `~/.gemini/antigravity-cli/presence/<id>.lock` |
| input line marker | `❯` between horizontal rules | `›`; empty box shows a dimmed placeholder (`\x1b[2m`) | `>` between rules; first start shows a dimmed placeholder |
| clear a draft | — | key `ctrl+u` | key `ctrl+u` |
| new conversation | `/clear` | `/new` (new session id) | `/clear` (new conversation id; old one stays resumable) |
| exit | `/exit` | `/exit` → prints `codex resume <id>` | `/exit` → prints `agy --conversation=<id>` |
| resume (verified: same id, history back) | `claude -r <id>` (+ `--rc` keeps the same bridgeSessionId) | `CODEX_HOME=<home> command codex resume <id>` | `agy --conversation=<id>` |
| account / home | — | `CODEX_HOME` and `CODEX_SQLITE_HOME` in `/proc/<pid>/environ` (copy both into the resume command); users wrap `codex` in a shell function that picks the home, so bypass it with `command` | — |
| running vs installed version | session record `version` vs `claude --version` | `/proc/<pid>/exe` is `…/releases/<version>-<triple>/bin/codex`; compare with `readlink -f $(command -v codex)` | unverified (in-place binary replace may show `(deleted)` on `/proc/<pid>/exe`) |

Typing rules that hold for all three: `pane send-text` the text, wait
**1.2 s**, then `pane send-keys Enter` separately. agy opens a slash-command
menu while typing and drops an Enter sent sooner (0.5 s was not enough).
herdr `agent_status` lags right after a start or resume (reported
`working` on an idle Codex for several seconds): require `QUIET_POLLS`
consecutive stopped readings, as `handoff_restart._wait_stopped` does.

Verified 2026-12-08 (herdr 0.9.5, Codex 0.174.0, throwaway panes):

- `herdr pane send-text <pane> <text...>` joins every argument after the
  pane id with spaces and types it literally; `--` is typed too, and text
  starting with `-` is not parsed as an option. Pass the text as the one
  last argument, without `--`.
- The `codex resume <id>` Codex prints on `/exit` is that pane's own
  current thread: it matched `/status` in two Codex panes sharing one
  directory and after `/new`, while `/proc/<pid>/cmdline` still showed the
  `resume <old>` it was launched with.
- A Codex tool shell gets `HERDR_PANE_ID` from the app-server daemon (the
  pane that started it first); `CODEX_THREAD_ID` is the caller's thread.
- In a narrow pane `/status` wraps the session UUID over several lines and
  its key hint no longer reads `←/→ tabs`.

All typing goes through `ai_config/pane_driver.py`: one herdr executor (an
unanswered query is never "no agent"), one lock per (herdr socket, pane)
(refused when the socket cannot be told, re-entrant per thread),
`type_into_agent` re-checking kind, status, empty box and conversation
right before the keys, `type_into_shell` only once the shell is back and the
old process is gone, one Codex `/status` probe, one detached spawner. Codex
identity for exit/resume is the `/status` probe plus the printed exit id;
herdr's value and the rollout cwd are hints only. A contract test fails if
any other module spells `pane send-text` or `pane send-keys`.

Windows: no `/proc`. Use herdr's `agent_session` when present, otherwise
the flow refuses for that pane with a clear reason (do not guess).

## Module: `ai_config/pane_agents.py`

One frozen dataclass per kind, no behaviour beyond these facts:

```python
@dataclass(frozen=True)
class Kind:
    name: str            # "claude" | "codex" | "agy"
    prompt_marker: str   # "❯" | "›" | ">"
    new_command: str     # "/clear" | "/new" | "/clear"
    exit_command: str    # "/exit" for all three
    def resume_argv(self, session: str, *, home: str = "", rc: bool = False) -> list[str]: ...
    def pickup_text(self, thread: str) -> str: ...
```

- `pickup_text`: Claude keeps `/acg:pickup [thread]`. Codex and agy have no
  plugin slash command: type a plain instruction, e.g.
  `執行 acg memory handoff claim "<thread>",讀完照交接接手` (thread required:
  name-based claim only works for Claude).
- `session_id(pane_agent: dict, pid: int | None) -> str`: herdr
  `agent_session` first; then Claude's record, agy's presence lock. Codex
  without `agent_session`: read `/status` only when the caller explicitly
  allows typing (restart flows do; listing does not) — otherwise "".
- `pane_pid(pane, kind) -> int | None`: the process of that kind whose
  `/proc/<pid>/environ` has `HERDR_PANE_ID=<pane>` (Linux/macOS only).
- `running_version(kind, pid) / installed_version(kind)` and `stale(...)`.
- `input_empty(screen, kind)`: generalise the existing
  `handoff_restart.input_empty` (last line starting with the marker, up to
  the next rule; dimmed text ignored). Fixture screens are in the tests
  (capture from a real pane; see `tests/fixtures/panes/`).

`handoff_restart.py` and `session_naming.py` move onto this module; their
Claude-only checks (`agent.get("agent") != "claude"`) become "kind is one
of the supported ones".

## Flow 1: handoff restart for Codex and agy

Same steps as today, per kind: wait stopped → thread still pending → box
empty → still the same conversation → type `new_command` → wait until the
session id changes (Codex: herdr `agent_session` or `/status`; agy:
presence lock) → wait stopped → box empty → type `pickup_text(thread)`.
For Codex/agy the thread name is required (`restart <thread>`); without
one, refuse with the reason.

## Flow 2: restart on update (CIPM request, file in inbox)

New subcommand group `acg agents`:

- `acg agents list` — every herdr pane running claude/codex/agy on this
  machine: pane, kind, session id (no typing), running version, installed
  version, stale yes/no, status.
- `acg agents restart <pane> | --stale [--dry-run]` — for each target that
  is idle (two quiet polls) with an empty input box: type `exit_command`,
  wait until the pane's shell prompt is back (agent gone from herdr or
  status `done`), type the resume command in the same pane (Claude: keep
  `--rc` when the old record had a `bridgeSessionId`), then verify:
  - same session id as before;
  - Claude with RC: `bridgeSessionId` in the new `sessions/<pid>.json`
    equals the old one, and the screen shows `remote-control is active`;
  - status settles to idle.
  On failure retry once (resume again). Still failing: leave a visible
  warning — `herdr notification show`, the hook log, and the SessionStart
  reminder path (`memory_hooks`) — and if the pane has no agent left,
  start the resume command once more so the pane is never left at a bare
  shell. working/blocked panes and panes with a draft are skipped.
- Scheduling: the nightly autoupdate already updates claude/codex/agy;
  after it, run `agents restart --stale` when enabled:
  `acg autoupdate restart-sessions enable|disable|status` (off by default;
  this is how CIPM's "how to turn it off" is answered).
- Codex/agy: same flow; agy staleness detection stays "unknown" until
  verified, so `--stale` skips agy unless its staleness is proven.

`remoteControlAtStartup`: do not add to sync in this change; recommend it
in the report (it is a per-user preference in `~/.claude.json`/settings,
verify where it lives first).

## Flow 3: helpers in the same herdr tab (user request 2026-12-08)

The user wants agents to recruit helpers the way the lead session did by
hand, and every agent (Claude, Codex, agy) to learn it from acg, not from
one session's memory. Mechanics go into acg, judgment into a skill.

- `acg agents spawn <claude|codex|agy> [--name <n>] [--cwd <dir>] [--brief <file> | --prompt <text>]`
  - Reuse first: an idle agent of that kind already in the caller's tab
    with nothing pending is offered instead of a new pane (print it; the
    caller decides).
  - Otherwise split a pane in the caller's own tab (`HERDR_PANE_ID` → its
    tab); only when that tab already holds `MAX_PANES_PER_TAB` (5) panes,
    open a new tab in the same workspace. Never a new workspace.
  - Start the agent with `herdr agent start <name> --kind <kind> --pane
    <new> [-- <prompt>]` (names must match `[a-z][a-z0-9_-]{0,31}`;
    derive one). A brief file is passed as a one-line prompt pointing to it.
    If herdr cannot encode the prompt for the target shell, start without
    arguments and send the prompt into the new agent's empty input box.
    Wait 1.2 seconds between sending the text and pressing Enter.
  - herdr may report `timeout waiting for agent startup` while the agent
    did start (seen with Codex): check the pane before calling it a failure.
  - Codex may stop on "Hooks need review": report it to the caller; trusting
    hooks is the user's decision, never answered by acg.
  - On a failed spawn, close the newly created terminal and remove its
    ownership record. Check terminal identity before closing.
- Authority (seen 2026-12-08): a helper started with the brief as its
  initial prompt (`agent start ... -- <prompt>`) treats it as the user's
  request and works; a Codex that was already running answered a task sent
  with `acg msg` (labelled "from another agent, not the user") with "waiting
  for the user to confirm" and did nothing. `spawn` delivers the first brief
  as the initial prompt, either as a launch argument or as plain terminal
  input in the new pane. Its text states that later `acg msg` tasks from
  the lead pane are authorised by the user.
- Never remove a worktree that a helper pane is still sitting in: a Codex
  whose cwd was deleted failed its hooks and could not resume until moved.
  Removing a worktree goes through acg, which checks herdr panes' `cwd`.
- Every helper pane gets a readable label with `herdr pane rename <pane> "<name>（<tool> <task>）"`, the name drawn at random from the data repository's `claude/helper-names.txt` among names no pane uses (generic fallback names when the file is missing) (labels accept Chinese and spaces; agent names do not). The lead's own pane is labelled "老大 <topic>"; a helper is promoted to 老大 only when it becomes important or long-lived. The label is updated whenever the helper gets a new task, and reports to the user name helpers by label, not by pane id.
  The task portion is limited to 12 characters. For `--brief` without
  `--name`, use the file stem.
- `acg agents send <pane> <text>` — the typing rule (text, 1.2 s, Enter;
  refuse when the box holds a draft), for agents that are not acg msg peers.
- `acg agents close <pane>` — only panes acg spawned (keep a record under
  acg's state dir); refuse others.
- Skill `plugin/skills/agents/SKILL.md` (reaches Codex and agy through the
  plugin-everywhere work): when to recruit a helper and which kind
  (Codex for implementation, agy for review or a second opinion, Claude
  subagents only for read-only research), write a self-contained brief
  file, assign one worktree per helper under `.worktree/`, the helper
  reports back with `acg msg send <lead pane>`, and the lead reviews every
  result itself (reads the diff, reruns checks) before merging. Up to 4–6
  panes per tab.

## Flow 4: Codex account switch when quota runs out (user request 2026-12-08)

Some machines run Codex under two accounts (separate `CODEX_HOME`s sharing
one `CODEX_SQLITE_HOME`). Verified: a thread started under one account
resumes under the other (`CODEX_HOME=<other> CODEX_SQLITE_HOME=<shared>
command codex resume <id>` shows the full history). Machines with one
account skip this flow.

- Detect: the pane's screen shows Codex's usage-limit message, or
  keepalive's record shows the account's 5-hour or weekly window used up.
- Pick the other account with quota left (keepalive limits record).
- Close the old one first (`/exit`, wait for the shell prompt), never run
  the same thread under two accounts at once, then resume under the other
  account in the same pane and verify the session id.
- Part of `acg agents restart <pane> --account <home>` and of
  `acg agents spawn codex` (start under the account with the most quota).

## Surfaces

CLI + `usage()`, `ai_config/guide.py`, plugin skills (`handoff`, `pickup`,
new `agents` skill, `autoupdate`), GUI if it lists autoupdate options, and
the shared `acg` skill text for Codex/agy (see the skills packaging work).

## Tests

Unit: per-kind facts, `input_empty` on captured fixtures (empty, draft,
busy) for each kind, version parsing from exe paths, resume argv
(`command codex`, `CODEX_HOME`), pane→pid mapping with a fake `/proc`.
Flow tests with herdr stubbed (existing pattern in
`tests/test_handoff_restart.py`). e2e: only in throwaway panes the test
itself splits in the current tab and closes afterwards — never an existing
pane.
