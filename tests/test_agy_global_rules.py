"""Exercise the global rule through the real CLI with a disposable home."""

import os
from pathlib import Path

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


@pytest.mark.parametrize("broken", [memory_paths.BLOCK_BEGIN.encode(), b"\xff\xfe not utf-8"])
def test_a_broken_old_file_stops_before_anything_is_written(tmp_path, broken):
    repo, home = make_full_repo(tmp_path)
    write(home / ".claude/CLAUDE.md", memory_paths.RULES_BLOCK)
    write(home / OLD, "")
    (home / OLD).write_bytes(broken)
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    result = run_ai_config(repo, home, "apply", "all", "--category", "settings")
    assert result.returncode != 0
    after = {p: p.read_bytes() for p in home.rglob("*") if p.is_file() and ".ai-config-backup" not in p.parts}
    assert {p: after.get(p) for p in before} == before
    assert not (home / GLOBAL).exists()


def test_the_users_bom_stays_and_a_bom_alone_is_nothing(tmp_path):
    repo, home = make_full_repo(tmp_path)
    write(home / ".claude/CLAUDE.md", memory_paths.RULES_BLOCK)
    block = memory_paths.RULES_BLOCK.replace("\n", "\r\n").encode()
    for own, left in ((b"mine\r\n", b"\xef\xbb\xbfmine\r\n"), (b"", None)):
        write(home / OLD, "")
        (home / OLD).write_bytes(b"\xef\xbb\xbf" + own + block)
        result = run_ai_config(repo, home, "apply", "agy", "--category", "settings")
        assert result.returncode == 0, result.stderr
        assert ((home / OLD).read_bytes() if (home / OLD).exists() else None) == left


@pytest.mark.parametrize("live, shared, warned", [("small", "large", True), ("large", "small", False)])
def test_the_preview_measures_what_will_be_there(tmp_path, live, shared, warned):
    from test_gui_preview_flow import _drive

    text = {"small": "short\n", "large": "x" * 24_500}
    repo, home = make_full_repo(tmp_path)
    (home / ".gemini").mkdir(exist_ok=True)
    write(home / ".claude/CLAUDE.md", text[live])
    write(repo / "claude/CLAUDE.md", text[shared])
    out = _drive(repo, home, [["preview_apply", ["all", "settings"]]])
    assert any("截斷" in line for line in out["preview_apply"]["warnings"]) == warned


def test_the_desktop_app_leaves_agy_out_where_it_is_not_installed(tmp_path):
    from test_gui_preview_flow import _drive

    repo, home = make_full_repo(tmp_path)
    assert run_ai_config(repo, home, "memory", "enable").returncode == 0
    tools = [e["tool"] for e in _drive(repo, home, [["memory_info", None]])["memory_info"]["entries"]]
    assert tools == ["claude", "codex"]


def test_an_old_block_left_beside_the_import_is_reported_and_removed(tmp_path):
    repo, home = make_full_repo(tmp_path)
    write(home / ".claude/CLAUDE.md", memory_paths.RULES_BLOCK)
    write(home / GLOBAL, "")
    (home / GLOBAL).write_bytes(memory_paths.AGY_RULES.encode())
    write(home / OLD, memory_paths.RULES_BLOCK)
    status = run_ai_config(repo, home, "status", "agy")
    assert "acg-memory.md" in status.stdout + status.stderr
    applied = run_ai_config(repo, home, "apply", "agy", "--category", "settings")
    assert "acg-memory.md" in applied.stdout + applied.stderr
    assert not (home / OLD).exists()


def test_a_plain_file_named_gemini_does_not_block_memory(tmp_path):
    repo, home = make_full_repo(tmp_path)
    write(home / ".gemini", "not a folder")
    for action in ("enable", "disable"):
        result = run_ai_config(repo, home, "memory", action)
        assert result.returncode == 0, result.stderr
    assert memory_paths.BLOCK_BEGIN not in (home / ".claude/CLAUDE.md").read_text(encoding="utf-8")
    assert (home / ".gemini").read_text() == "not a folder"


@pytest.mark.skipif(os.name == "nt", reason="needs a symlink")
def test_the_preview_works_when_the_temp_folder_is_reached_through_a_link(tmp_path, monkeypatch):
    """macOS: /var is a link to /private/var, so every temporary folder there is."""
    from test_gui_preview_flow import _drive

    repo, home = make_full_repo(tmp_path)
    (home / ".gemini").mkdir(exist_ok=True)
    (tmp_path / "real-temp").mkdir()
    (tmp_path / "temp").symlink_to(tmp_path / "real-temp", target_is_directory=True)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "temp"))
    out = _drive(repo, home, [["preview_apply", ["agy", "settings"]], ["confirm_apply", "preview_apply"]])
    assert out["confirm_apply"]["code"] == 0, out
    assert (home / GLOBAL).is_file()


@pytest.mark.parametrize("name", [".claude/CLAUDE.md", OLD])
def test_status_names_a_file_that_is_not_utf8_and_goes_on(tmp_path, name):
    repo, home = make_full_repo(tmp_path)
    write(home / ".claude/CLAUDE.md", memory_paths.RULES_BLOCK)
    write(home / GLOBAL, "")
    (home / GLOBAL).write_bytes(memory_paths.AGY_RULES.encode())
    write(home / OLD, memory_paths.RULES_BLOCK)
    (home / name).write_bytes("規則".encode("big5"))
    result = run_ai_config(repo, home, "status")
    text = result.stdout + result.stderr
    assert "Traceback" not in text
    assert Path(name).name in text and "UTF-8" in text
    assert "Plugin versions" in text


@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize("desktop", [False, True])
def test_a_linked_claude_file_is_read_and_never_stops_agy(tmp_path, whole, desktop):
    """Dotfile managers link it. agy only reads it, so the rest of agy must still be applied."""
    from test_gui_preview_flow import _drive

    repo, home = make_full_repo(tmp_path)
    (home / ".gemini").mkdir(exist_ok=True)
    dotfiles = tmp_path / "dotfiles"
    write(dotfiles / "CLAUDE.md", memory_paths.RULES_BLOCK)
    link = home / ".claude" if whole else home / ".claude/CLAUDE.md"
    link.parent.mkdir(parents=True, exist_ok=True)
    symlink(link, dotfiles if whole else dotfiles / "CLAUDE.md", directory=whole)
    before = (dotfiles / "CLAUDE.md").read_bytes()
    if desktop:
        out = _drive(repo, home, [["preview_apply", ["agy", "settings"]], ["confirm_apply", "preview_apply"]])
        assert out["confirm_apply"]["code"] == 0, out
    else:
        write(home / OLD, memory_paths.RULES_BLOCK)
        result = run_ai_config(repo, home, "apply", "agy")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (home / OLD).exists()
        assert "acg-global" not in run_ai_config(repo, home, "status", "agy").stdout
    assert (home / GLOBAL).read_bytes() == memory_paths.AGY_RULES.encode()
    assert (home / ".gemini/antigravity-cli/settings.json").is_file()
    assert link.is_symlink() and (dotfiles / "CLAUDE.md").read_bytes() == before


def test_disabling_memory_leaves_a_linked_global_rule_alone(tmp_path):
    repo, home = make_full_repo(tmp_path)
    (home / ".gemini").mkdir()
    assert run_ai_config(repo, home, "memory", "enable").returncode == 0
    own = tmp_path / "own.md"
    own.write_bytes(b"mine")
    (home / GLOBAL).unlink()
    symlink(home / GLOBAL, own)
    result = run_ai_config(repo, home, "memory", "disable")
    assert result.returncode == 0, result.stderr
    assert memory_paths.BLOCK_BEGIN not in (home / ".claude/CLAUDE.md").read_text(encoding="utf-8")
    assert (home / GLOBAL).is_symlink() and own.read_bytes() == b"mine"


def test_status_says_when_the_imported_file_is_not_there(tmp_path):
    repo, home = make_full_repo(tmp_path)
    (home / ".gemini").mkdir()
    write(repo / "claude/CLAUDE.md", "rules")
    assert run_ai_config(repo, home, "apply", "agy", "--category", "settings").returncode == 0
    assert "還沒有 ~/.claude/CLAUDE.md" in run_ai_config(repo, home, "status", "agy").stdout
    write(home / ".claude/CLAUDE.md", "rules")
    assert "還沒有 ~/.claude/CLAUDE.md" not in run_ai_config(repo, home, "status", "agy").stdout
