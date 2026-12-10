# One acg plugin for Claude Code, Codex and agy — spec

Status: Draft (2026-12-08)

## Why

The 15 acg skills (`plugin/skills/*`) reach Claude Code only. Codex sees
just the older shared `acg` skill from the data repository; agy has an acg
plugin that was imported once (1.0.160, 14 skills, on 2026-11-17) and is
never updated. So only Claude knows `msg`, `handoff restart`, `pickup` and
the rest, and the agents cannot work with each other on equal terms.

## Verified (2026-12-08, throwaway homes; Codex 0.174.0, agy 1.5.25)

- Codex reads a plugin manifest from `.codex-plugin/`, else
  `.claude-plugin/`; a marketplace from `.agents/plugins/marketplace.json`
  or `.claude-plugin/marketplace.json`. `codex plugin marketplace add
  <path | owner/repo --ref <ref> | git url>` then `codex plugin add acg@acg`
  installs `plugin/` as is; skills show as `acg:<name>`. Re-adding after a
  version bump replaces the cache; `codex plugin remove` removes it.
- agy: `agy plugin install <dir>` converts a Claude plugin directory
  (`import_manifest.json` source `claude-code`), installing to
  `~/.gemini/config/plugins/acg`; running it again replaces the copy; `agy
  plugin uninstall acg` removes it. No update command. Invocation
  `/acg:<skill>` (from the binary's changelog; not run).
- Codex ignores `disable-model-invocation: true` (14 acg skills set it, e.g.
  save, handoff, msg): it would run them on its own. Codex's switch is
  `skills/<name>/agents/openai.yaml` with
  `policy:\n  allow_implicit_invocation: false`; Claude ignores that file.
  agy has a `DisableModelInvocation` field (probably honours the flag;
  unverified).
- `$ARGUMENTS` is substituted only by Claude. `allowed-tools` paths under
  `~/.claude/...` mean nothing to the others.
- In Codex the data repo's shared `~/.agents/skills/acg` loads beside
  `acg:acg`, with a competing description.

## Change

1. `acg update` / install step (today `ai_config/claude_plugin.py` installs
   the Claude plugin): after the Claude plugin, for each of Codex and agy
   that is installed on the machine:
   - Codex, for every Codex home acg manages (`~/.codex*` that are real
     homes; `~/.codex-csl/plugins` etc. may be symlinks to one shared
     `~/.codex/plugins`, so install once per distinct plugins directory):
     marketplace `CSL426/ai-config --ref v<version>` (remove and re-add when
     the ref differs), then `codex plugin add acg@acg`. Run with that home's
     `CODEX_HOME`, bypassing a user's `codex` shell function.
   - agy: `agy plugin install <local plugin dir of this exact version>`.
     Use the Claude plugin cache directory of the same version when it
     exists; otherwise a temporary extract of the release's `plugin/`
     (the standalone binary already ships it for the Claude install — find
     how `claude_plugin.py` gets the files).
   - Failures are reported per tool and never fail the update.
   - `acg status` (or `acg plugin status`, wherever the Claude plugin's
     version is reported today) shows the acg plugin version per tool.
2. Every skill with `disable-model-invocation: true` gets
   `agents/openai.yaml` with `allow_implicit_invocation: false`; contract
   test in `tests/test_release_contract.py` (or a new plugin contract test)
   that the two always agree.
3. Skill text is tool-neutral: where a step differs per tool (clear =
   Claude `/clear`, Codex `/new`, agy `/clear`; `/acg:pickup` exists only
   where the plugin slash form works), say so in one line; don't rely on
   `$ARGUMENTS` without a fallback sentence ("the user's words after the
   command").
4. The shared `acg` skill in the data repository
   (`claude/shared/both/acg`) is retired once the plugin reaches Codex and
   agy: acg's apply removes the projected copy it owns. (Data repo change is
   done by the lead, not in this repository.)

## Surfaces

`usage()`, `ai_config/guide.py`, the plugin's `acg` skill, GUI where the
plugin install state is shown (`ai_config/gui_*`), version in
`plugin.json` (the lead bumps once).

## Tests

Install flow with `codex`/`agy` stubbed: commands, `CODEX_HOME`, one
install per distinct plugins dir, re-add on ref change, failures isolated.
Contract test for `openai.yaml`. e2e only in throwaway homes
(`CODEX_HOME=<tmp>`, `HOME=<tmp>`), never the real ones.
