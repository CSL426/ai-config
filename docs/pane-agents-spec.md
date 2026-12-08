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
| account / home | — | `CODEX_HOME` in `/proc/<pid>/environ`; users wrap `codex` in a shell function that picks the home, so bypass it with `command` | — |
| running vs installed version | session record `version` vs `claude --version` | `/proc/<pid>/exe` is `…/releases/<version>-<triple>/bin/codex`; compare with `readlink -f $(command -v codex)` | unverified (in-place binary replace may show `(deleted)` on `/proc/<pid>/exe`) |

Typing rules that hold for all three: `pane send-text` the text, wait
**1.2 s**, then `pane send-keys Enter` separately. agy opens a slash-command
menu while typing and drops an Enter sent sooner (0.5 s was not enough).
herdr `agent_status` lags right after a start or resume (reported
`working` on an idle Codex for several seconds): require `QUIET_POLLS`
consecutive stopped readings, as `handoff_restart._wait_stopped` does.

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
