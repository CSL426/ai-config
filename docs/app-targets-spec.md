# App targets (phones and cloud agents) — spec

Status: Draft (2026-12-11)

## Goal

A phone or cloud AI app is one more machine: it should see the same rules,
skills and shared notebook as a computer that runs acg. The difference is
that it cannot run acg, so nothing can be pushed into it. It has to pull.

Targets, in order of how well they can pull today:

| App | Can reach outside data | Can be written to from outside |
|---|---|---|
| Claude (web, iOS, Android) | custom connector = remote MCP server, added once on the web, synced to the phone apps; one connector on the free plan | no API for Projects, Skills or memory in a claude.ai account |
| Meta Muse | GitHub connector reads a repository the user granted; Muse Code (CLI) supports MCP and `SKILL.md` | no public write API; the consumer app's support for a private MCP URL is not documented |
| ChatGPT / Dots | custom MCP server on the web (paid plans); mobile support for custom MCP is unreliable | no API for memory, Projects or custom instructions |
| Gemini app | Connected Apps > Custom Apps (remote MCP) for personal accounts, rolling out by region; a Gem can read a Drive file at its latest version | no API for Gems or saved info |

Source: research on 2026-12-11, links kept with the evaluation. Product claims
about rollouts and plans are as documented then, not verified by hand.

## Decision

Phase 1 is **Muse only**, through the GitHub connector it already has: acg
writes an entry file into the data repository and Muse reads the repository as
it is. No server, no copy of the notebook. The Claude app is out of scope: the
user works in Claude Code and reaches it from the phone through Remote Control,
which already carries the rules and notebook (2026-12-11).

Phase 2, only when an app without repository access is wanted (Gemini app,
ChatGPT / Dots): one **read-only remote MCP server** as the common entry,
described below. No app gets a copy of the notebook to keep in step: the
server reads the data repository as it is.

Nothing an app learns is written back in this version. Writing back (an app
proposing a note) comes later as a reviewed change, never a direct commit.

## The MCP server (phase 2)

### Tools

| Tool | Returns |
|---|---|
| `rules()` | the global instructions (`claude/CLAUDE.md`), with the acg-managed blocks and machine-only parts left out |
| `notebook_index(project?)` | `memory/MEMORY.md`, or a project's index when a project key is given |
| `read_note(path)` | one note under `memory/` (topics, project notes, recent journal) |
| `search_notes(query)` | matching lines with their paths, across synced notes |
| `skills()` | name and description of each portable skill |
| `read_skill(name)` | a portable skill's `SKILL.md` |

Paths are validated against `memory/` and the portable skill list; anything
else is refused. Handoffs are not served: claiming a line is a computer's job.

### What is served

Every skill, as in phase 1 (the user's decision, 2026-12-11). Rules are served as written,
with the acg-managed block (the shared-notebook instructions for CLI tools)
replaced by one paragraph telling the app to call `notebook_index` first.

### Where it runs

| Option | For | Against |
|---|---|---|
| Cloudflare Workers reading the private data repository through the GitHub API (fine-grained token, read-only, one repository) | always on, no machine has to be awake; free tier fits | the token lives in Cloudflare |
| Cloudflare Tunnel from a machine that already has `data/` checked out | no token outside; reads the same checkout acg updates | the app sees nothing while that machine is off |

Recommended: Workers. The server is stateless; the token is read-only and
scoped to the data repository.

### Authentication

The notebook is private, so the endpoint never runs without authentication.
OAuth 2.1 with GitHub sign-in and an allow-list of one account works for
Claude, ChatGPT and Gemini alike; a static bearer token is accepted only as a
first step for Claude. Every response is checked by the same credential
pattern acg's push uses (`safety.SECRET_PATTERN`); a match is withheld, not
redacted, so a waived false positive in the repository still never leaves
through the server.

### Making the app use it

A connector is pulled by the model, not loaded into every turn like a CLI's
`CLAUDE.md`. Each app's own instructions (Claude profile preferences, a Gem's
instructions, Muse's custom skill) carry one sentence: at the start of a
conversation about existing work, call `rules()` and `notebook_index()`.
`acg apps instructions <app>` prints that sentence for the user to paste.

## Muse (phase 1, implemented)

Muse reads the repository through its GitHub connector today. `acg apps setup
muse` writes a guide into the notebook, `memory/APPS.md`, so it travels with
every memory push (nightly included) and never trips the tool scopes:

- what the repository is and which parts an app should read (`memory/`,
  `claude/CLAUDE.md`, every skill under `claude/skills/`);
- what it must not read or repeat (handoffs, anything that looks like a
  credential) and that it never writes to the repository unless asked.

All skills are offered: the user wants to see where an app's limits are, so
the guide tells the app to say which step it cannot run instead of pretending.

Muse applies it when asked ("套用 acg"), listing what it will take into its
own memory first. Its persona is never replaced.

## acg surfaces

- Phase 1: `acg apps status`, `acg apps setup muse`, `acg apps instructions
  muse`; `--help`, `guide.py`, shell completion and the plugin skill `apps`.
  The desktop app has no part in it: setup is a one-time command, and acg
  cannot see from here whether the app is set up.
- Phase 2 adds `acg apps deploy` (the Worker) and its reachability in status.

## Risks

- The notebook leaves the user's machines for a third-party cloud (Meta for
  Muse; Anthropic, OpenAI or Google for connectors). The user chose this on
  2026-12-11, treating these apps as one more machine.
- A connector URL plus a leaked token reads the whole notebook. OAuth with an
  allow-list, a read-only scoped GitHub token, and response scanning limit it.
- Apps quote what they read. Sensitive journal content (incident notes,
  internal hosts) can surface in an app's reply; the server serves journals
  only from `recent.md`, not the daily files.

## Not in this version

- Writing back from an app.
- Automatic Gemini Gem / Drive mirroring (only if Custom Apps is not
  available on the user's account).
- Muse Code (CLI): it can run on a computer with acg and takes `SKILL.md` and
  MCP like the other CLIs; a separate change.

## Open questions

- When phase 2 starts: the first app without repository access the user wants.
