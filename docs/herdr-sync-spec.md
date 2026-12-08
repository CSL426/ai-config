# herdr settings sync — spec

Status: Draft (2026-12-08)

## Goal

Every machine that runs herdr gets the same herdr setup from the data
repository: the same `config.toml` (theme, toast delivery, keybindings) and
the same set of plugins, installed and enabled. Machine-specific state never
travels.

## What herdr keeps on disk (verified on Linux, herdr with plugin support)

| Path (Linux) | What | Sync? |
|---|---|---|
| `~/.config/herdr/config.toml` (or `$HERDR_CONFIG_PATH`) | theme, UI, keybindings, plugin action bindings | yes, whole file |
| `~/.config/herdr/plugins.json` | installed plugins: id, version, `enabled`, `source` {kind: github, owner, repo, requested_ref, resolved_commit, managed_path}, absolute paths, build/actions | no: derive a manifest from it |
| `~/.config/herdr/plugins/github-installations/…` | plugin checkouts and builds | no |
| `~/.config/herdr/plugins/config/<plugin>/` and plugin-owned config such as `~/.config/herdr-file-viewer/config.toml` | per-plugin settings; may hold absolute tool paths that differ per machine | no (v1) |
| `~/.local/state/herdr/client/endpoints.json` | saved SSH machines (`herdr machine …`) | never: each machine has its own peers |
| `session.json`, `sessions/`, `session-snapshots/`, `*.log`, sockets, `config.toml.bak-*` | runtime state | never |

The Windows location of `config.toml` is unverified: read it from
`herdr --help` (it prints `Config: <path>`) instead of hard-coding.

## Data repository layout

```
herdr/
  config.toml          # verbatim copy of the live file
  plugins.json         # manifest acg writes, not herdr's file
```

Manifest format (sorted by id, no absolute paths, no build data):

```json
[{"id": "herdr-file-viewer", "source": "github:smarzban/herdr-file-viewer",
  "ref": "v1.18.0", "enabled": true}]
```

`ref` is null for an install using the repository's default branch. A plugin
that declares supported platforms also carries a `platforms` list so other
machines can skip it before installation.

## Behaviour

- herdr is not an AI tool: do not add it to `paths.ALL_TOOLS` (that list
  drives skills, agents, memory and instructions). Add a separate settings
  category `herdr`, selectable like the existing categories and included in
  `all`, skipped silently when `herdr` is not on PATH.
- `init` / gather: copy `config.toml`; write the manifest from
  `plugins.json` (only `kind: github` sources; skip others with a warning).
- `status`: diff both files like other settings, and report Herdr agent
  integration status (`claude`, `codex` for each local `CODEX_HOME`, and
  `antigravity-cli`) for tools installed on this machine.
- `apply`:
  - `config.toml`: same backup-then-write path as other settings, then
    `herdr server reload-config` when a server is running (ignore failure,
    report it).
  - plugins: for each manifest entry missing locally run
    `herdr plugin install <owner>/<repo>[/subdir] --ref <ref> --yes`
    (omit `--ref` for the default branch); align `enabled` with
    `herdr plugin enable|disable`. Never uninstall a local plugin that the
    manifest lacks; list it as "only on this machine".
    Herdr requires a running server for enable and disable. Existing installs
    from the same source keep their ref and still get their enabled state aligned.
  - A plugin whose `platforms` excludes this OS is skipped with a note.
  - agent integrations: check `herdr integration status` for installed
    `claude`, `codex` (per local `CODEX_HOME`: `~/.codex` and `~/.codex-*`),
    and `agy` (`antigravity-cli`). Install or update any `not installed` /
    `outdated` target with `herdr integration install <target>` (passing
    `CODEX_HOME` for each Codex home), then trust newly installed/updated
    Codex hooks via `codex_hook_trust`. Integrations are machine-local and
    not stored in `data/herdr/`. Older `herdr` binaries without `integration`
    are skipped gracefully.
- Credentials: `config.toml` may in future carry tokens; run it through the
  existing credential check like every gathered file.

## Surfaces

CLI (`init`/`apply`/`status` with the new category), `usage()`,
`ai_config/guide.py`, GUI category list (`gui/` + bridge), plugin skills
`sync`/`status` that list categories, and the `plugin.json` version.

## Tests

Gather from a fake herdr home (config + plugins.json with absolute paths →
manifest without them); apply with herdr stubbed (install/enable calls
recorded, nothing uninstalled); missing herdr → skipped; Windows path read
from `herdr --help` output.

## Open questions

- Plugin-owned config files (file viewer renderer paths): sync with `~`
  expansion later, or keep per machine. v1 keeps them per machine.
