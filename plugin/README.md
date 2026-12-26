# acg plugin

Slash commands for [acg](https://github.com/CSL426/ai-config), a CLI that keeps
Claude Code, Codex and Antigravity settings, rules, skills and shared memory in
sync across your machines through a private git repository that you own. The
plugin also lets one session hand a work thread to the next one, so you can
clear the conversation instead of compacting it.

The skills are written in Traditional Chinese.

## You need the acg CLI

The plugin is instructions only. It does not bundle or download acg. Install
the CLI from this repository's releases first (see the
[main README](https://github.com/CSL426/ai-config#readme)), then set up your
private data repository with `acg setup` before you use the commands.

## Install

```bash
claude plugin marketplace add CSL426/ai-config
claude plugin install acg@acg
```

To keep the plugin and the CLI on the same version, pin the marketplace to the
tag that `acg --version` prints, for example `CSL426/ai-config#v1.0.184`.

## Commands

| Command | What it does |
| --- | --- |
| `/acg:status` | Shows how this machine differs from the data repository (read-only) |
| `/acg:sync` | Pulls updates from the data repository, fast-forward only |
| `/acg:save` | Shows what changed on this machine, then commits and pushes it after you confirm |
| `/acg:share` | Copies a Claude skill into the shared area for Codex and Antigravity |
| `/acg:skills` | Copies a project's `.agents/skills/` into `.claude/skills/` |
| `/acg:hooks` | Lists hooks, or shares a Claude Code hook with Codex and Antigravity |
| `/acg:memory` | Shows the state of shared memory |
| `/acg:keepalive` | Shows the usage-window schedule (read-only) |
| `/acg:memguard` | Shows the memory watchdog's state and heartbeat (read-only) |
| `/acg:autoupdate` | Shows the nightly schedule and last night's result (read-only) |
| `/acg:repos` | Lists the git repositories this machine syncs each night |
| `/acg:site` | Shows the state of your private notes website, or previews and updates it when you ask |
| `/acg:waiting` | Lists sessions that stopped and wait for you, with what each one asked (read-only) |
| `/acg:agents` | Lists agents in herdr panes; restarts or tidies them when you ask |
| `/acg:msg` | Lists sessions you can message |
| `/acg:apps` | Writes a guide so an app that can't run acg reads the same memory |
| `/acg:handoff` | Writes where this work thread got to, for the next session |
| `/acg:handoffs` | Lists threads waiting to be picked up |
| `/acg:pickup` | Picks up a thread and reads its notes back |
| `/acg` | Picks one of the above from what you say, such as "交接" (hand off) |

## What the plugin runs

The plugin has no hooks, no MCP servers and no scripts, so it never runs
anything on its own. Each skill tells Claude which `acg` command to run in your
shell when you ask for it.

Commands that read are pre-approved (`acg status`, the `list` and `status`
subcommands, `acg skill`). So is `acg memory handoff` in `/acg:handoff`,
`/acg:pickup` and `/acg`, because typing those is asking for that handoff note
to be written or picked up. Every other command that writes a file, pushes,
deletes or restarts a session goes through Claude Code's permission prompt, so
nothing changes until you approve that exact command. The skills also tell Claude to
show you what will change before it asks: for example `/acg:save` shows the diff
before `acg push`, and `acg apply` is never run without your word. When an apply
would install something that can run (scripts, hooks, MCP servers, plugins) or
loosen a permission, the CLI itself lists it and writes nothing until you agree.

## What acg reads and writes

- **Tool settings**: `~/.claude`, `~/.codex` and other Codex homes, `~/.agents/skills`,
  `~/.gemini/config`, and herdr's settings when herdr is installed. `acg apply`
  writes them from the data repository; `acg init` and `acg push` read them into it.
- **Backups**: files that `apply` replaces are kept under `~/.ai-config-backup/`.
- **Handoffs**: `acg memory handoff` writes notes into the shared memory folder.
  Picking a thread up moves the old Claude Code transcript it came from to
  `~/.claude/archived-sessions/`, so `/resume` doesn't list duplicates.
- **Hooks**: the CLI adds its own hooks to your settings only when you turn on
  the matching feature, such as shared memory or the handoff reminder.

## Where your data goes

acg sends your configuration only to the git remote of your own data
repository, with `git push`, after you confirm. Credentials, such as auth
files and tokens, are left out of every gather and deploy, and `push` stops
when a file it would upload looks like it holds a secret. acg sends nothing to
the plugin's author or to any other service.

A few features reach the network, and each one is off until you turn it on on
that machine:

- **Nightly update** (`acg autoupdate enable`) runs `claude update`, `codex update`,
  `agy update` and `acg update`, which download from each tool's own release source.
- **Memory autopush** (`acg memory autopush enable`) pushes shared memory to your data
  repository each night.
- **Repo sync** (`acg repos add`) commits and pushes the repositories you list.
- **Keepalive** (`acg keepalive enable`) sends a short prompt with each tool, on your
  own account, to start the five-hour usage window at a time you choose.
- **Memory watchdog** (`acg memguard enable`, Linux) runs a user service that stops docker
  containers you labelled `acg.memguard` when free memory stays low. It starts in dry-run
  and never touches an unlabelled container.

`acg update` also installs or updates this plugin for Claude Code, Codex and
Antigravity. Set `AI_CONFIG_NO_PLUGIN=1` to stop that.

## License

MIT. See [LICENSE](https://github.com/CSL426/ai-config/blob/main/LICENSE).
