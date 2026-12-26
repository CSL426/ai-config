"""The plugin's contract with the people who install it.

Anything that changes a user's files needs that user's yes. The plugin keeps
that promise by running nothing on its own and by pre-approving only commands
that read, so every write reaches Claude Code's permission prompt. These tests
also hold the manifests to what the Claude plugin directory checks.
"""

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN = REPO_ROOT / "plugin"

# Subcommands that only read. A command that writes, pushes, deletes or
# restarts a session does not belong here: it has to go through the prompt.
READ_ONLY = (
    "status:*",
    "skill",
    "hooks list",
    "memory status",
    "memory autopush status",
    "memory handoff list:*",
    "keepalive status",
    "memguard status",
    # 只列出現在會停誰,不停任何容器
    "memguard check",
    "autoupdate status",
    "autoupdate tidy status",
    "autoupdate restart-sessions status",
    "autoupdate reload-plugins status",
    "update channel",
    "repos list",
    "site status",
    # 只讀各工具已經留下的紀錄
    "waiting:*",
    "msg list",
    "msg list --remote",
    "agents list",
    "agents rc status",
    "agents tidy --dry-run",
    "apps status",
    "apps instructions muse",
)
READ_ONLY_PATHS = (
    "Read(~/.claude/plugins/cache/acg/**)",
    "Read(~/.claude/shared-memory/**)",
)
# The one write that stays pre-approved: handoff notes, in the skills a person
# types to write or claim one. They exist to do exactly that write.
HANDOFF_SKILLS = {"acg", "handoff", "pickup"}
HANDOFF = ("memory handoff:*",)


def _skills() -> list[Path]:
    return sorted(PLUGIN.glob("skills/*/SKILL.md"))


def _frontmatter(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert match, f"{path} has no frontmatter"
    return match.group(1)


def test_skills_pre_approve_only_commands_that_read() -> None:
    read_only = set(READ_ONLY_PATHS)
    handoff = set()
    for entry in ("acg", "ai-config"):
        read_only.update(f"Bash({entry} {command})" for command in READ_ONLY)
        handoff.update(f"Bash({entry} {command})" for command in HANDOFF)

    offenders = []
    for path in _skills():
        allowed = read_only | (handoff if path.parent.name in HANDOFF_SKILLS else set())
        for line in _frontmatter(path).splitlines():
            if not line.startswith("allowed-tools:"):
                continue
            items = [item.strip() for item in line.removeprefix("allowed-tools:").split(",")]
            offenders.extend(f"{path.parent.name}: {item}" for item in items if item not in allowed)

    assert offenders == [], (
        "These pre-approve a command that changes files or reaches out; "
        "leave it to the permission prompt:\n" + "\n".join(offenders)
    )


def test_plugin_runs_nothing_on_its_own() -> None:
    manifest = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))

    assert not (PLUGIN / "hooks").exists()
    assert not (PLUGIN / ".mcp.json").exists()
    assert not (PLUGIN / ".lsp.json").exists()
    assert not {"hooks", "mcpServers", "lspServers"} & manifest.keys()
    preloaded = [
        f"{path.parent.name}:{number}"
        for path in _skills()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if line.startswith("!`")
    ]
    assert preloaded == []


def test_manifests_carry_what_the_directory_lists() -> None:
    manifest = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    market = json.loads(
        (REPO_ROOT / ".claude-plugin/marketplace.json").read_text(encoding="utf-8")
    )

    assert re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", manifest["name"])
    for key in ("description", "version", "license", "homepage", "repository"):
        assert manifest.get(key), f"plugin.json has no {key}"
    assert manifest["author"]["name"]
    assert market["description"]
    [entry] = market["plugins"]
    assert entry["name"] == manifest["name"]
    assert (REPO_ROOT / entry["source"] / ".claude-plugin/plugin.json").is_file()


def test_plugin_folder_has_a_readme_the_directory_accepts() -> None:
    text = (PLUGIN / "README.md").read_text(encoding="utf-8")
    prose = re.sub(r"```.*?```", "", text, flags=re.S)

    assert len(prose.split()) >= 40


def test_plugin_folder_holds_only_small_portable_files() -> None:
    junk = {".DS_Store", "Thumbs.db", "desktop.ini", "__MACOSX"}
    problems = []
    for path in PLUGIN.rglob("*"):
        if path.name in junk or path.is_symlink():
            problems.append(str(path.relative_to(PLUGIN)))
        elif path.is_file() and path.stat().st_size >= 256 * 1024:
            problems.append(f"{path.relative_to(PLUGIN)} is 256 KiB or more")

    assert problems == []
