import os
import sys
from pathlib import Path

from .config import (
    ConfigError,
    configured_data_repo,
    default_data_repo,
    legacy_default_data_repo,
)

HOME = Path(os.environ.get("HOME", str(Path.home())))

CONFIG_ERROR = None
try:
    configured_repo = configured_data_repo()
except ConfigError as exc:
    configured_repo = None
    CONFIG_ERROR = str(exc)

if configured_repo is not None:
    SCRIPT_DIR = configured_repo
else:
    parents_root = Path(__file__).resolve().parents[1]
    checkout_data_repo = (parents_root / "data").resolve()
    default_home_repo = default_data_repo().resolve()
    previous_default_repo = legacy_default_data_repo().resolve()
    legacy_home_repo = (HOME / "ai-config").resolve()
    frozen = getattr(sys, "frozen", False)
    if not frozen and any(
        (parents_root / d).is_dir() for d in ("claude", "codex", "agy")
    ):
        SCRIPT_DIR = parents_root
    elif not frozen and any(
        (checkout_data_repo / d).is_dir() for d in ("claude", "codex", "agy")
    ):
        SCRIPT_DIR = checkout_data_repo
    elif any((default_home_repo / d).is_dir() for d in ("claude", "codex", "agy")):
        SCRIPT_DIR = default_home_repo
    elif any(
        (previous_default_repo / d).is_dir() for d in ("claude", "codex", "agy")
    ):
        SCRIPT_DIR = previous_default_repo
    elif any((legacy_home_repo / d).is_dir() for d in ("claude", "codex", "agy")):
        SCRIPT_DIR = legacy_home_repo
    else:
        SCRIPT_DIR = default_home_repo

WINDOWS_MODE = os.environ.get("AI_CONFIG_PLATFORM") == "windows" or os.name == "nt"
NATIVE_WINDOWS = os.name == "nt"
ENTRYPOINT = os.environ.get(
    "AI_CONFIG_ENTRYPOINT",
    ".\\ai-config.ps1" if WINDOWS_MODE else "./ai-config.sh",
)

CLAUDE_HOME = HOME / ".claude"
CODEX_HOME = HOME / ".codex"
AGY_HOME = HOME / ".gemini" / "antigravity-cli"

CODEX_CANONICAL_SKILLS = HOME / ".agents" / "skills"
CODEX_LEGACY_SKILLS = CODEX_HOME / "skills"
CODEX_SKILLS_MIGRATION_MARKER = ".ai-config-codex-skills-migrated"
# Codex installs these itself under $CODEX_HOME/skills and refreshes them from a
# version marker; they are vendor content, not user configuration.
CODEX_VENDOR_SKILL_DIRS = frozenset({".system"})

# Claude Code downloads the first-party skills into skills/synced/ itself and
# refreshes them on its own. Mirroring that tree would put a machine-local
# cache under version control, and — because Claude's managed directories are
# exact mirrors — apply would delete the copy Claude Code is still using.
# The first-party skills it replaces go to skills/.trash/<stamp>/, which is
# its own bin, not a skill (seen 2026-10-06).
CLAUDE_VENDOR_SKILL_DIRS = frozenset({"synced", ".trash"})

# Antigravity 2.0 stores global skills here. AGY_HOME/skills points to this
# canonical store so the editor and CLI share one skills directory.
AGY_CANONICAL_SKILLS = HOME / ".gemini" / "config" / "skills"
AGY_LEGACY_SKILLS = HOME / ".gemini" / "antigravity" / "skills"
AGY_SKILLS_MIGRATION_MARKER = ".ai-config-agy-skills-migrated"

# All managed tools (order matters for init/apply/status)
ALL_TOOLS = ["claude", "codex", "agy"]

# 共用記憶:資料 repo 裡的普通追蹤目錄,三方經由一個固定連結讀寫
MEMORY_DIR_NAME = "memory"
MEMORY_LINK = CLAUDE_HOME / "shared-memory"
# agy CLI 的全域客製化根目錄,rules/ 下的 markdown 對所有專案生效
AGY_CONFIG_RULES = HOME / ".gemini" / "config" / "rules"

# Credential files to never copy
EXCLUDED_FILES = {
    ".credentials.json",
    "auth.json",
    "gdrive_token.json",
    "google_accounts.json",
    "oauth_creds.json",
    "trustedFolders.json",
}

BACKUP_BASE = HOME / ".ai-config-backup"
BACKUP_KEEP = 5

CLAUDE_MANAGED_FILES = ["CLAUDE.md", "keybindings.json", "mcp.json", "settings.json", "statusline.sh"]
CLAUDE_MANAGED_DIRS = ["rules", "agents", "commands", "skills"]

CLAUDE_BACKUP_PATHS = CLAUDE_MANAGED_FILES + CLAUDE_MANAGED_DIRS
CODEX_BACKUP_PATHS = ["AGENTS.md", "config.toml", "rules", "skills"]
AGY_BACKUP_PATHS = ["mcp_config.json", "settings.json", "skills", "plugins"]

MANIFEST_NAME = ".ai-config-managed"
# 使用者確認過「這些是工具自帶的,不用再提醒」的技能名單。
# 放在技能目錄裡而不是共用 config:每台機器裝的工具版本不同。
ACKNOWLEDGED_NAME = ".ai-config-known-unmanaged"

TOOL_HOMES = {"claude": CLAUDE_HOME, "codex": CODEX_HOME, "agy": AGY_HOME}

# Claude source dir for projections; the `project` command temporarily points
# this at the live ~/.claude (mirrors CLAUDE_SOURCE_DIR in the bash version).
_claude_source_dir = SCRIPT_DIR / "claude"


def claude_source_dir() -> Path:
    return _claude_source_dir


def set_claude_source_dir(path: Path) -> None:
    global _claude_source_dir
    _claude_source_dir = path


def tool_home(tool: str) -> Path:
    return TOOL_HOMES[tool]


def codex_live_skills() -> Path:
    if os.path.lexists(CODEX_CANONICAL_SKILLS):
        return CODEX_CANONICAL_SKILLS
    if os.path.lexists(CODEX_LEGACY_SKILLS):
        return CODEX_LEGACY_SKILLS
    return CODEX_CANONICAL_SKILLS


def tilde(path: "Path | str") -> str:
    """Render a path with $HOME abbreviated to ~ (for log messages)."""
    text = str(path)
    home = str(HOME)
    if text.startswith(home):
        return "~" + text[len(home):]
    return text


def standalone_install_path() -> Path:
    """Where the installer and `update` keep the standalone executable."""
    executable = "ai-config.exe" if NATIVE_WINDOWS else "ai-config"
    default_bin = Path.home() / ".local" / "bin"
    return Path(os.environ.get("AI_CONFIG_BIN_DIR", default_bin)) / executable


def scheduled_command() -> list:
    """What a timer should run to reach acg: the launcher updates keep current.

    `python -m ai_config` resolves to whatever that interpreter has
    installed. Enabled from a checkout, a timer ran a stale site-packages
    copy for days while every release went to the standalone launcher.
    """
    launcher = standalone_install_path()
    if launcher.is_file():
        return [str(launcher)]
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, "-m", "ai_config"]
