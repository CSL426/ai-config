"""Exercise the global rule through the real CLI with a disposable home."""

import os

import pytest
from test_apply_projection import run_ai_config, write
from test_commands import make_full_repo
from test_memory_safety import symlink

from ai_config import memory_paths

RULES = ".gemini/config/rules"
GLOBAL = f"{RULES}/acg-global.md"
OLD = f"{RULES}/acg-memory.md"


def test_rule_projection(tmp_path):
    repo, home = make_full_repo(tmp_path)
    rule = home / GLOBAL
    assert run_ai_config(repo, home, "apply", "agy", "--category", "skills").returncode == 0
    assert not rule.exists()
    assert GLOBAL in run_ai_config(repo, home, "status", "agy").stdout
    result = run_ai_config(repo, home, "apply", "agy")
    assert result.returncode == 0, result.stderr
    for path in (home / RULES).glob("*.md"):
        assert path.read_bytes().startswith(b"---\ntrigger: always_on\n")
    data = rule.read_bytes()
    assert b"\r" not in data
    assert "@[全域規則](~/.claude/CLAUDE.md)" in data.decode()
    os.utime(rule, (1000000000, 1000000000))
    stamp = rule.stat().st_mtime_ns
    assert run_ai_config(repo, home, "apply", "agy").returncode == 0
    assert rule.stat().st_mtime_ns == stamp
    assert GLOBAL not in run_ai_config(repo, home, "status", "agy").stdout
    rule.write_bytes(data.replace(b"always_on", b"old"))
    assert GLOBAL in run_ai_config(repo, home, "status", "agy").stdout
    assert run_ai_config(repo, home, "apply", "agy").returncode == 0
    assert rule.read_bytes() == data


@pytest.mark.parametrize("extra", ["", "custom\n", None])
def test_migrate_only_after_live_memory(tmp_path, extra):
    repo, home = make_full_repo(tmp_path)
    old = home / OLD
    write(old, memory_paths.RULES_BLOCK + (extra or ""))
    before = old.read_bytes()
    if extra is not None:
        write(home / ".claude/CLAUDE.md", memory_paths.RULES_BLOCK)
    result = run_ai_config(repo, home, "apply", "agy", "--category", "settings")
    assert result.returncode == 0, result.stderr
    assert (home / GLOBAL).exists()
    if extra is None:
        assert old.read_bytes() == before
    elif extra:
        assert old.read_text() == extra
    else:
        assert not old.exists()
    if extra is not None:
        assert any(p.read_bytes() == before for p in (home / ".ai-config-backup").rglob(old.name))


@pytest.mark.parametrize("kind", ["file", "link", "parent"])
def test_refuse_unsafe_rule(tmp_path, kind):
    repo, home = make_full_repo(tmp_path)
    write(home / ".claude/CLAUDE.md", memory_paths.RULES_BLOCK)
    outside = tmp_path / "outside"
    outside.mkdir()
    if kind == "parent":
        symlink(home / RULES, outside, directory=True)
    elif kind == "link":
        symlink(home / GLOBAL, outside / "foreign")
    else:
        write(home / GLOBAL, "mine")
    write(home / OLD, memory_paths.RULES_BLOCK)
    before = (home / OLD).read_bytes()
    result = run_ai_config(repo, home, "apply", "agy")
    assert result.returncode != 0
    assert (home / OLD).read_bytes() == before
    if kind == "file":
        assert "Refusing unmanaged agy rules file" in result.stderr
        assert (home / GLOBAL).read_text() == "mine"
    assert not (outside / "foreign").exists()
    assert not (outside / "acg-global.md").exists()


@pytest.mark.parametrize("command", ["status", "apply"])
def test_byte_limit(tmp_path, command):
    """agy measures the rule after pulling CLAUDE.md in, so the lines around it count too."""
    repo, home = make_full_repo(tmp_path)
    (home / ".gemini").mkdir(exist_ok=True)
    around = memory_paths.AGY_RULES.replace(memory_paths.AGY_INCLUDE, "").encode()
    room = 24_000 - len(around)
    for extra in (0, 1):
        write(home / ".claude/CLAUDE.md", "字" * (room // 3) + "x" * (room % 3 + extra))
        result = run_ai_config(repo, home, command, "agy")
        assert result.returncode == 0
        output = result.stdout + result.stderr
        assert ("截斷" in output) == bool(extra)
        if extra:
            assert str(room + 1) in output


def test_memory_without_agy(tmp_path):
    repo, home = make_full_repo(tmp_path)
    assert run_ai_config(repo, home, "memory", "enable").returncode == 0
    assert not (home / ".gemini").exists()
    assert "agy 規則" not in run_ai_config(repo, home, "memory", "status").stdout
    assert "acg-global.md" not in run_ai_config(repo, home, "status", "agy").stdout


def test_preview_and_memory_status(tmp_path):
    from test_gui_preview_flow import _drive

    repo, home = make_full_repo(tmp_path)
    (repo / "claude/CLAUDE.md").unlink()
    write(home / ".claude/CLAUDE.md", memory_paths.RULES_BLOCK)
    write(home / OLD, memory_paths.RULES_BLOCK)
    out = _drive(repo, home, [
        ["preview_apply", ["agy", "settings"]],
        ["read_live", OLD],
        ["confirm_apply", "preview_apply"],
        ["memory_info", None],
    ])
    assert memory_paths.BLOCK_BEGIN in out["read_live"]["text"]
    assert out["confirm_apply"]["code"] == 0, out
    assert not (home / OLD).exists()
    assert (home / GLOBAL).read_bytes() == memory_paths.AGY_RULES.encode()
    entry = next(e for e in out["memory_info"]["entries"] if e["tool"] == "agy")
    assert entry["status"] == "installed"
    assert entry["path"].endswith(GLOBAL)
    assert "agy 規則已安裝" in run_ai_config(repo, home, "memory", "status").stdout
    (home / GLOBAL).write_bytes(b"invalid")
    assert "agy 規則未安裝" in run_ai_config(repo, home, "memory", "status").stdout


def test_failed_atomic_write_keeps_old_rule(tmp_path, monkeypatch):
    rules = tmp_path / RULES
    monkeypatch.setattr(memory_paths, "AGY_CONFIG_RULES", rules)
    monkeypatch.setattr(memory_paths, "CLAUDE_HOME", tmp_path / ".claude")
    write(memory_paths.live_rules_path(), memory_paths.RULES_BLOCK)
    write(tmp_path / OLD, memory_paths.RULES_BLOCK)
    before = (tmp_path / OLD).read_bytes()

    def fail(source, destination):
        assert destination == tmp_path / GLOBAL
        raise OSError("injected failure")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="injected"):
        memory_paths.install_agy_rules()
    assert (tmp_path / OLD).read_bytes() == before
    assert not (tmp_path / GLOBAL).exists()


def test_keep_user_bytes_around_windows_legacy_block(tmp_path):
    repo, home = make_full_repo(tmp_path)
    write(home / ".claude/CLAUDE.md", memory_paths.RULES_BLOCK)
    old = home / OLD
    old.parent.mkdir(parents=True)
    block = memory_paths.RULES_BLOCK.replace("\n", "\r\n").encode()
    old.write_bytes(b"before\r\n" + block + b"after")
    result = run_ai_config(repo, home, "apply", "agy", "--category", "settings")
    assert result.returncode == 0, result.stderr
    assert old.read_bytes() == b"before\r\nafter"


def test_no_claude_instructions_and_skills_only_leave_rules_alone(tmp_path):
    repo, home = make_full_repo(tmp_path)
    (repo / "claude/CLAUDE.md").unlink()
    assert run_ai_config(repo, home, "apply", "agy").returncode == 0
    assert not (home / GLOBAL).exists()
    write(home / ".claude/CLAUDE.md", memory_paths.RULES_BLOCK)
    write(home / GLOBAL, "foreign")
    write(home / OLD, memory_paths.RULES_BLOCK)
    before = (home / OLD).read_bytes()
    result = run_ai_config(repo, home, "apply", "agy", "--category", "skills")
    assert result.returncode == 0, result.stderr
    assert (home / GLOBAL).read_bytes() == b"foreign"
    assert (home / OLD).read_bytes() == before
