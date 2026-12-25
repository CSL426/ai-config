"""The Rust hook gate never stays silent where the Python hook would act.

`hook/` answers a hook without starting Python when it is certain there is
nothing to do, and hands everything else to `ai-config`. These run the real
binary with no `ai-config` beside it: exit 0 means it answered by itself,
exit 1 means it handed the call over. Whatever it answers by itself, the
Python hook must agree is silent.

Set ACG_HOOK_BIN to the binary (CI does); a local `cargo build` in `hook/`
is found on its own. ACG_HOOK_CASES raises the number of random cases, and
ACG_HOOK_SEED picks other ones.
"""

import hashlib
import io
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import time
import warnings
from pathlib import Path

import pytest

from ai_config import (
    command_guard,
    commit_style,
    config,
    handoff_reminder,
    keepalive_settings,
    keepalive_window,
    locking,
    memory_paths,
)

ROOT = Path(__file__).resolve().parents[1]
NAME = "acg-hook.exe" if os.name == "nt" else "acg-hook"
CASES = int(os.environ.get("ACG_HOOK_CASES", "1500"))
SEED = os.environ.get("ACG_HOOK_SEED", "acg")


def _binary() -> "Path | None":
    named = os.environ.get("ACG_HOOK_BIN")
    if named:
        return Path(named).resolve()
    built = [ROOT / "hook/target" / kind / NAME for kind in ("release", "debug")]
    return next((path for path in built if path.is_file()), None)


@pytest.fixture(scope="module")
def gate(tmp_path_factory):
    binary = _binary()
    if binary is None:
        pytest.skip("hook/ 還沒編譯")
    alone = tmp_path_factory.mktemp("gate") / NAME
    shutil.copy2(binary, alone)
    return alone


def _asks(gate: Path, hook: str, args: list, text: str, **environment) -> bool:
    """Whether the gate hands this call to Python."""
    done = subprocess.run(
        [str(gate), hook, *map(str, args)], input=text.encode(), capture_output=True, check=False,
        env={**os.environ, **{key: str(value) for key, value in environment.items()}}, timeout=30,
    )
    assert done.returncode in (0, 1), done
    assert done.stdout == b""
    assert (done.returncode == 1) == (b"acg-hook" in done.stderr), done
    return done.returncode == 1


def _python(module, hook_args: list, text: str, monkeypatch, capsys) -> bool:
    """Whether the Python hook does anything but exit 0 in silence."""
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        code = module.run_hook([str(arg) for arg in hook_args])
    shown = capsys.readouterr()
    return bool(code or shown.out or shown.err)


# ─── command-guard ─────────────────────────────────────────────────────

RULES = [
    {"name": "gh", "command": r"gh\s+auth\s+(?:switch|login)\b", "reason": "r"},
    {"name": "force", "command": r"git\s+push\b(?=.*\s(?:-f|--force)(?:\s|$))", "reason": "r"},
    {"name": "npm", "command": r"(?:npm|npx)(?!\s+view\b)\b", "reason": "r"},
    {"name": "rm", "command": r"rm\s+-[a-zA-Z]*r[a-zA-Z]*f?\s+[\"'/~]", "reason": "r"},
]
PIECES = [
    "gh", "auth", "switch", "gh auth switch", "gh  auth\tlogin", "git", "push", "git push", "-f", "--force",
    "npm", "npm i", "npx", "view", "rm", "-rf", "/tmp", "~", "ls", "echo", "cat", "a.txt", "--", "-v",
    "-u", "-n",
    " ", " ", " ", " ", " ", "  ", "\t", "\r", "\n", "\n", ";", ";;", "&", "&&", "|", "||", "(", ")", "( ",
    " )",
    "'", "'", '"', '"', "\\", "\\\n", "\\ ", "#", " # ", "$(", "`", "$x", "{ ", " }", "!", "! ",
    "<<EOF\n", "<<-'EOF'\n", '<< "EOF"\n', "<<<", "\nEOF\n", "EOF", "\n EOF \n", "<", ">", ">>", "2>", "2> ",
    "2>&1", ">&2", ">&-", "&>", "&>>log", "3<&0", "\u0663>", "٣> ",
    "sudo ", "sudo -u root ", "sudo -l ", "env ", "env -i A=1 ", "env -u X ", "A=1 ", "é=1 ", "command ",
    "command -v ", "exec ", "time ", "nohup ", "nice -n 5 ", "timeout 5 ", "timeout -k 1 5 ", "flock f ",
    "stdbuf -o0 ",
    "ionice -c 3 ", "setsid ", "if ", "then ", "do ", "while ", "elif ", "until ", "else ",
    "/usr/bin/", "./", "C:\\bin\\", "cd ", "cd ..", "cd -", "\u4e2d\u6587", "\u00e9", "\u3000", "\x1c",
    "\u00a0", "\u0301", "''", '""',
]


def _rules(directory: Path, document: object) -> Path:
    path = directory / command_guard.RULES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    text = document if isinstance(document, str) else json.dumps(document)
    path.write_text(text, encoding="utf-8")
    return directory


def _bash(command: str, cwd: str = "/") -> str:
    return json.dumps({"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": command}})


def test_random_commands_agree(gate, tmp_path, monkeypatch, capsys):
    data = _rules(tmp_path, {"rules": RULES})
    pick = random.Random(f"{SEED} commands")  # noqa: S311 — 要能重現
    blocked = answered = 0
    for _ in range(CASES):
        command = "".join(pick.choice(PIECES) for _ in range(pick.randint(1, 14)))
        if pick.random() < 0.3:
            command = f"{command}{pick.choice([' ', ';', chr(10), ' && '])}gh auth switch"
        text = _bash(command)
        acts = _python(command_guard, [data], text, monkeypatch, capsys)
        asks = _asks(gate, "__command-guard", [data], text)
        assert asks or not acts, f"放過了 Python 會擋的指令:{command!r}"
        blocked += acts
        answered += not asks
    # 兩邊都要真的走到,不然上面的檢查等於沒測
    assert blocked > CASES / 20
    assert answered > CASES / 4


ATOMS = [
    "a", "b", "-", " ", "x", r"\s", r"\S", r"\w", r"\W", r"\d", r"\D", ".", "[ab]", "[^a]", "[a-c-]",
    r"[\w-]", r"[^\s\w]",
    "[]a]", r"\.", r"\-", r"\b", r"\B", "^", "$", r"\Z", "中", "[中文]", "é", "A", "[A-Z]", "[^A-Z]", "k", "ı",
]
COUNTS = ["", "", "", "", "*", "+", "?", "*?", "+?", "??", "{2}", "{1,2}", "{,2}", "{1,}?", "{", "*+", "**"]
LETTERS = [*"aabbbcxABK-_ .19", "中", "文", "é", "É", "\n", "\t", "ı", "ſ", "\u0301", "²", "\x1c", "。"]


def _pattern(pick: random.Random, depth: int = 0) -> str:
    out = []
    for _ in range(pick.randint(1, 4)):
        if depth < 3 and pick.random() < 0.25:
            opening = pick.choice(["(", "(", "(?:", "(?:", "(?=", "(?!", "(?<=", "(?<!", "(?P<n>", "(?>"])
            inner = "|".join(_pattern(pick, depth + 1) for _ in range(pick.randint(1, 3)))
            atom = f"{opening}{inner})"
        elif pick.random() < 0.04:
            atom = r"\1"
        else:
            atom = pick.choice(ATOMS)
        out.append(atom + pick.choice(COUNTS))
    return "".join(out)


def test_random_patterns_agree(gate, tmp_path, monkeypatch, capsys):
    """Both ways a rule is matched: anchored on a command, searched without case on a subagent."""
    pick = random.Random(f"{SEED} patterns")  # noqa: S311 — 要能重現
    acted = answered = 0
    for index in range(CASES):
        pattern = _pattern(pick)
        value = "".join(pick.choice(LETTERS) for _ in range(pick.randint(0, 8)))
        data = _rules(tmp_path, {
            "rules": [{"name": "n", "command": f"x (?:{pattern})", "reason": "r"}],
            "agent_rules": [{"name": "n", "subagent_type": pattern, "reason": "r"}],
        })
        if index % 2:
            text = _bash(f"x {shlex.quote(value)}")
        else:
            text = json.dumps({"tool_name": "Agent", "cwd": "/", "tool_input": {"subagent_type": value}})
        acts = _python(command_guard, [data], text, monkeypatch, capsys)
        asks = _asks(gate, "__command-guard", [data], text)
        assert asks or not acts, f"{pattern!r} 對 {value!r}:Python 有動作,gate 沒有"
        acted += acts
        answered += not asks
    assert acted > CASES / 10
    assert answered > CASES / 10


@pytest.mark.parametrize("document", [
    "{", "[]", "{}", '{"rules": {}}', '{"rules": [1]}', '{"agent_rules": 1, "rules": []}',
    {"rules": [{"command": "ls"}]},
    {"rules": [{"command": "(", "reason": "r"}]},
    {"rules": [{"command": "x", "reason": "r", "when_file": "../a"}]},
    {"rules": [{"command": "x", "reason": "r", "when_file": "/a"}]},
    {"rules": [{"command": "x", "reason": "r", "when_file": None}]},
    {"rules": [{"command": "x", "reason": "r", "when_running": "("}]},
    {"rules": [], "agent_rules": [{"subagent_type": "x", "reason": "r", "when_env": ""}]},
    {"rules": [], "agent_rules": [{"subagent_type": "x", "reason": "r", "description": None}]},
    {"rules": [], "agent_rules": [{"description": "x", "reason": "r"}]},
    {"rules": [], "agent_rules": [{"description": "x", "reason": "r", "require_model": [""]}]},
    {"rules": [], "agent_rules": [{"description": "x", "reason": "r", "require_model": ["m"],
    "when_env": "A"}]},
    {"rules": [], "agent_rules": [{"reason": "r"}]},
])
def test_a_broken_rules_file_is_still_reported(gate, tmp_path, monkeypatch, capsys, document):
    data = _rules(tmp_path, document)
    for text in (
        _bash("ls"), _bash("'"),
        json.dumps({"tool_name": "Task", "cwd": "/", "tool_input": {"description": "d"}}),
    ):
        if _python(command_guard, [data], text, monkeypatch, capsys):
            assert _asks(gate, "__command-guard", [data], text)


def test_subagent_launches_agree(gate, tmp_path, monkeypatch, capsys):
    data = _rules(tmp_path, {"rules": [], "agent_rules": [
        {"name": "review", "description": "review|審查", "require_model": ["opus", "fable"], "reason": "r"},
        {"name": "typed", "description": "sync", "require_model": ["opus"], "allow_subagent_types": [],
        "reason": "r"},
        {"name": "codex", "subagent_type": "^codex", "when_env": "ACG_TEST_PANE", "reason": "r"},
    ]})
    answered = 0
    for description in ("Review it", "幫忙審查", "look", "ſync", "SYNC", None, 3):
        for model in ("opus", "sonnet", None, ["opus"]):
            for kind in ("fork", "Codex:run", "explore", None):
                for pane in ("", "1"):
                    monkeypatch.setenv("ACG_TEST_PANE", pane)
                    launch = {"description": description, "model": model, "subagent_type": kind}
                    text = json.dumps({"tool_name": "Agent", "cwd": "/", "tool_input": launch})
                    acts = _python(command_guard, [data], text, monkeypatch, capsys)
                    asks = _asks(gate, "__command-guard", [data], text)
                    assert asks or not acts, launch
                    answered += not asks
    assert answered > 60


@pytest.mark.parametrize("command", [
    "ls -la", "git status && git diff | head -50", 'grep -rn "gh auth switch" docs', "npm view left-pad",
    "cat <<'EOF' > notes.md\ngh auth switch\nEOF", "python -m pytest tests/ -q 2>&1 | tail -5",
    'git commit -m "docs: 說明 gh auth switch 為什麼不能用"', "for f in *.py; do wc -l \"$f\"; done",
    "FOO=1 timeout 30 cargo test", "sed -n '1,20p' a.txt; echo done", "cd /tmp && ls",
])
def test_everyday_commands_need_no_python(gate, tmp_path, command):
    assert not _asks(gate, "__command-guard", [_rules(tmp_path, {"rules": RULES})], _bash(command))
    assert not _asks(gate, "__command-guard", [tmp_path / "no-rules"], _bash(command))


@pytest.mark.parametrize("text", [
    "", "{", "[]", "null", "{}", '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": []}',
    '{"tool_name": "Bash", "tool_input": {"command": "gh auth switch"}}',
    '{"tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_input": {"command": "gh auth switch"},'
    ' "cwd": "/"}',
    '{"tool_name": "Bash", "tool_input": {"command": "gh auth switch \\ud800"}, "cwd": "/"}',
    '{"tool_name": "Bash", "tool_input": {"command": "gh auth switch"}, "cwd": "/", "x": NaN}',
    '{"tool_name": "Edit", "tool_input": {"command": "gh auth switch"}, "cwd": "/"}',
])
def test_odd_payloads_agree(gate, tmp_path, monkeypatch, capsys, text):
    data = _rules(tmp_path, {"rules": RULES})
    for args in ([data], [], [data, "extra"]):
        if _python(command_guard, args, text, monkeypatch, capsys):
            assert _asks(gate, "__command-guard", args, text)


def test_more_than_the_input_limit_is_left_to_python(gate, tmp_path):
    data = _rules(tmp_path, {"rules": RULES})
    assert _asks(gate, "__command-guard", [data], _bash("ls " + "a" * command_guard.MAX_INPUT))


# ─── commit-style ──────────────────────────────────────────────────────

SUBJECTS = [
    "feat: add x", "fix(hooks): y", "fix(a,b): z", "fix(a, b): z", "fix(A): z", "feat:no space", "feat: ",
    "wip",
    "docs: 中文說明", "docs: ends.", "chore: " + "a" * 65, "chore: " + "a" * 66, "chore: " + "字" * 65, "", " ",
    " feat: x ",
    "feat: x\n\nbody", "\nfeat: x", "feat: $x", "feat: `x`", "feat: x\x0bmore", "feat: x\u2028more.",
]
SHAPES = [
    "git commit -m {q}", "git commit -am {q}", "git commit -m{q}", "git commit --message={q}",
    "git commit --message {q}",
    "git -C /tmp commit -m {q}", "git -c a=b --no-pager commit -q -m {q}", "cd x && git commit -m {q}",
    "git commit --amend",
    "git commit --amend -m {q}", "git commit -F f -m {q}", "git log -m {q}",
    "sudo git commit -m {q} -m more", "git commit -m",
    "git commit -m \"$(cat <<'EOF'\n{r}\nEOF\n)\"", "git commit -m \"$(cat <<EOF\n\n{r}\n\nmore\n  EOF\n)\"",
    "git commit -m \"$(cat <<-\"E\"\n{r}\nE\n)\" && ls", "git commit -m \"$(date)\"",
    "git add . && git commit -m {q} && git push",
    "git commit -m '{r}", "echo git; git commit -m {q}", "git commit --squash x -m {q}",
]


def test_commit_subjects_agree(gate, monkeypatch, capsys):
    monkeypatch.setattr(commit_style, "_recent_subjects", lambda _cwd: "")
    acted = answered = 0
    for shape in SHAPES:
        for subject in SUBJECTS:
            command = shape.replace("{q}", shlex.quote(subject)).replace("{r}", subject)
            text = _bash(command)
            try:
                acts = _python(commit_style, [], text, monkeypatch, capsys)
            except (IndexError, AttributeError):
                acts = True  # hook 自己出錯,使用者看得到
            asks = _asks(gate, "__commit-style", [], text)
            assert asks or not acts, command
            if not asks:
                answered += 1
            acted += acts
    assert acted > 100
    assert answered > 100


def test_a_good_commit_needs_no_python(gate):
    message = "$(cat <<'EOF'\nfix(hooks): 換成 Rust\n\n說明\nEOF\n)"
    for command in (f'git commit -m "{message}"', 'git commit -m "feat: x"', "ls", "git status"):
        assert not _asks(gate, "__commit-style", [], _bash(command))


# ─── handoff-reminder ──────────────────────────────────────────────────


@pytest.fixture
def reminder(tmp_path, monkeypatch):
    """Reminders installed under a home of their own; returns (environment, state directory)."""
    home = tmp_path / "home"
    claude = home / ".claude"
    claude.mkdir(parents=True)
    (claude / "settings.json").write_text("{}", encoding="utf-8")
    local = tmp_path / "config.json"
    monkeypatch.setattr(memory_paths, "CLAUDE_HOME", claude)
    monkeypatch.setattr(locking, "BACKUP_BASE", tmp_path / "backup")
    monkeypatch.setenv(config.CONFIG_ENV, str(local))
    monkeypatch.setattr(handoff_reminder, "_handoff_gap", lambda _session: ("還沒有寫交接", ""))
    from ai_config.commands import memory_lifecycle

    monkeypatch.setattr(memory_lifecycle, "BACKUP_BASE", tmp_path / "backup")
    handoff_reminder.configure(True)
    return {"HOME": home, config.CONFIG_ENV: local}, claude / ".acg-handoff-reminder", local


def test_reminders_agree(gate, reminder, monkeypatch, capsys, tmp_path):
    environment, states, local = reminder
    pick = random.Random(f"{SEED} reminders")  # noqa: S311 — 要能重現
    acted = answered = 0
    cwd = str(tmp_path)
    for _ in range(CASES):
        shutil.rmtree(states, ignore_errors=True)
        local.unlink(missing_ok=True)
        if pick.random() < 0.6:
            limit = pick.choice([0, 50, 80, 90, None, "x", 1.5, True])
            value = pick.choice([{}, {}, {handoff_reminder.FORCE_KEY: limit}])
            local.write_text(json.dumps(value), encoding="utf-8")
        payload = {
            "session_id": pick.choice(["s", "s", "s", "é", "", None, "x" * 513]), "cwd": pick.choice([cwd,
            cwd, cwd, "rel", 3]),
            "hook_event_name": pick.choice([*handoff_reminder.EVENTS, "SessionStart"]),
            "stop_hook_active": pick.choice([True, False]),
        }
        if pick.random() < 0.15:
            payload["agent_id"] = pick.choice(["", "a"])
        if pick.random() < 0.85 and isinstance(payload["session_id"], str):
            state: dict = {
                "cwd": pick.choice([cwd, cwd, cwd, "/other"]),
                "used": pick.choice([10, 69.9, 70, 71.5, 85, 89.99, 90, 95, 100, 101, None, True, "80"]),
                "time": time.time() - pick.choice([0, 1, 200, 400, -50]),
                "threshold": pick.choice([70, 70, 70, 60, None]), "notified": pick.choice([False, False, True]),
            }
            for key, choices in {"told": [True, False, 1], "asks": [0, 1, 2]}.items():
                if pick.random() < 0.3:
                    state[key] = pick.choice(choices)
            name = hashlib.sha256(payload["session_id"].encode()).hexdigest()
            states.mkdir(exist_ok=True)
            (states / f"{name}.json").write_text(
                pick.choice([json.dumps(state)] * 9 + ["{", "[]", json.dumps(state) + " " * 9000]),
                encoding="utf-8",
            )
        before = {path.name: path.read_bytes() for path in states.glob("*")}
        text = json.dumps(payload)
        asks = _asks(gate, "__handoff-reminder", [], text, **environment)
        assert {path.name: path.read_bytes() for path in states.glob("*")} == before
        try:
            said = _python(handoff_reminder, [], text, monkeypatch, capsys)
        except (KeyError, AttributeError):
            said = True
        acts = said or {path.name: path.read_bytes() for path in states.glob("*")} != before
        assert asks or not acts, (payload, before)
        acted += acts
        answered += not asks
    assert acted > CASES / 20
    assert answered > CASES / 4


def test_a_conversation_with_room_left_needs_no_python(gate, reminder, monkeypatch, tmp_path):
    environment, _states, _local = reminder
    for event in ("UserPromptSubmit", "PostToolUse", "Stop", "PreCompact", "SessionEnd"):
        text = json.dumps({"session_id": "new", "cwd": str(tmp_path), "hook_event_name": event})
        assert not _asks(gate, "__handoff-reminder", [], text, **environment)
    handoff_reminder.record({"session_id": "s", "cwd": str(tmp_path),
    "context_window": {"used_percentage": 40}}, 70)
    for event in ("UserPromptSubmit", "PostToolUse", "Stop"):
        text = json.dumps({"session_id": "s", "cwd": str(tmp_path), "hook_event_name": event})
        assert not _asks(gate, "__handoff-reminder", [], text, **environment)


# ─── status line ───────────────────────────────────────────────────────

NOTES = {
    "mine": "---\nthread: 一條: 線 \nstate: open\nauthor: s-1\nupdated: 2026-01-02\n---\nbody\n",
    "done": "---\nthread: 做完的\nstate: done\nauthor: s-1\n---\n",
    "claimed": "---\nthread: 舊狀態\nstate: claimed\nauthor: s-1\n---\n",
    "other": "---\nthread: 別人的\nstate: open\nauthor: s-2\nclaimed_by: s-1\n---\n",
    "crlf": "\ufeff---\r\nthread: 換行\r\nstate: open\r\nauthor: s-1\r\n---\r\n",
    "torn": "---\nthread: 沒有結尾\nauthor: s-1\n",
    "plain": "s-1 出現在內文\n",
    "noname": "---\nstate: open\nauthor: s-1\n---\n",
}


def _files(root: Path) -> dict:
    """What a call left under a home, without the lock both sides create."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*")) if path.is_file() and ".ai-config-backup" not in path.parts
    }


@pytest.fixture
def status_line(gate, tmp_path, monkeypatch, capsys):
    """Runs one call through both sides, each under a home prepared the same way."""
    homes = [tmp_path / "rust", tmp_path / "python"]
    monkeypatch.setattr(memory_paths, "CLAUDE_HOME", homes[1] / ".claude")
    monkeypatch.setattr(memory_paths, "SCRIPT_DIR", homes[1] / "data")
    monkeypatch.setattr(locking, "BACKUP_BASE", homes[1] / ".ai-config-backup")
    monkeypatch.setattr(keepalive_settings, "HOME", homes[1])
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)

    def both(arguments: list, text: str, files: dict) -> "tuple[bool, str]":
        """(whether Rust answered, what is shown); raises when the two differ."""
        for home in homes:
            shutil.rmtree(home, ignore_errors=True)
            for name, content in files.items():
                (home / name).parent.mkdir(parents=True, exist_ok=True)
                (home / name).write_bytes(content.encode())
        before = _files(homes[0])
        done = subprocess.run(
            [str(gate), handoff_reminder.STATUS_COMMAND, *arguments], input=text.encode(), capture_output=True,
            check=False, timeout=30,
            env={**os.environ, "HOME": str(homes[0]), config.DATA_REPO_ENV: str(homes[0] / "data")},
        )
        if done.returncode:
            assert b"acg-hook" in done.stderr and done.stdout == b"", done
            assert _files(homes[0]) == before, "交給 Python 之前就先寫了東西"
            return False, ""
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        assert handoff_reminder.run_statusline(arguments) == 0
        shown = capsys.readouterr().out
        assert done.stdout.decode().replace("\r\n", "\n") == shown
        assert done.stderr == b""
        left, right = _files(homes[0]), _files(homes[1])
        assert left.keys() == right.keys()
        for name in left:
            if name.endswith(".json") and left[name] != right[name]:
                ours, theirs = json.loads(left[name]), json.loads(right[name])
                assert list(ours) == list(theirs), name
                if "time" in ours and name.startswith(".claude"):
                    assert abs(ours.pop("time") - theirs.pop("time")) < 60
                assert repr(ours) == repr(theirs), name   # 連 66 和 66.0、1 和 true 都要一樣
            else:
                assert left[name] == right[name], name
        return True, shown

    return both


def _status_payload(tmp_path: Path, used: object = 40, **extra) -> dict:
    return {
        "session_id": "s-1", "cwd": str(tmp_path), "context_window": {"used_percentage": used, "current_usage": {}},
        **extra,
    }


def _state_file(session: str = "s-1") -> str:
    return f".claude/.acg-handoff-reminder/{hashlib.sha256(session.encode()).hexdigest()}.json"


def test_status_lines_agree(status_line, tmp_path):
    pick = random.Random(f"{SEED} status")  # noqa: S311 — 要能重現
    answered = noted = 0
    cases = max(CASES // 5, 200)    # 每次都要開兩個 shell,比其他的慢
    for _ in range(cases):
        used = pick.choice([0, 1, 40, 69, 70, 71, 85, 90, 99, 100] * 3 + [83.5, 12.25, 101, -1, None, "80", True])
        window: object = {"used_percentage": used, "current_usage": pick.choice([{}, {}, {}, None])}
        window = pick.choice([window] * 20 + [None, {"remaining_percentage": 20}, {"used_percentage": 75}])
        payload = {
            "session_id": pick.choice(["s-1"] * 40 + ["", None, "é", "x" * 513, " s-1 "]),
            "cwd": pick.choice([str(tmp_path), str(tmp_path / '中 "x"')] * 15 + ["rel", 3]), "context_window": window,
            "model": {"display_name": "中文"},
        }
        if pick.random() < 0.7:
            reset = pick.choice([1798113600, 1798113601] * 10 + [None, "2026-12-25T00:00:00Z", 1.5, True, -5])
            limits = {"five_hour": {"resets_at": reset}}
            payload["rate_limits"] = pick.choice([limits] * 6 + [{}, None, {"five_hour": 1}])
        files = {}
        if pick.random() < 0.6:
            state = {
                "cwd": "/old", "used": 10, "time": 5.5, "threshold": pick.choice([70, 70, 60, 70.0, None, "70", 85]),
                "notified": pick.choice([True, True, False, 1]),
            }
            for key, choices in {"told": [True, False], "asks": [0, 1, 2, 0, 1, 2, "x", 1.5]}.items():
                if pick.random() < 0.4:
                    state[key] = pick.choice(choices)
            text = json.dumps(state)
            files[_state_file()] = pick.choice([text] * 20 + ["{", "[]", "", text + " " * 9000])
        if pick.random() < 0.6:
            files[".local/state/acg/window-claude.json"] = pick.choice(
                ['{"resets_at": 1798113600}\n', '{"resets_at": 1}'] * 5 + ["[]", "{", '{"resets_at": 1798113600.0}'])
        for name in pick.sample(sorted(NOTES), pick.choice([0, 0, 1, 1, 2])):
            files[f"data/memory/handoff/{name}{pick.choice(['.md'] * 15 + ['.conflict-pc-20260101.md'])}"] = NOTES[name]
        command = pick.choice([
            "printf 'model | t\\nbar\\n'", "printf 'one line'", "cat", "true", "exit 3", "echo err >&2; echo out",
            "printf 'a\\r\\nb'", "printf '\\377x'",
        ])
        original = pick.choice([{"type": "command", "command": command}] * 9 + [None])
        ran, shown = status_line(
            [handoff_reminder._encode(original), pick.choice(["70", "70", "85", "1"])], json.dumps(payload), files)
        answered += ran
        noted += "建議準備" in shown or "交接已寫好" in shown
    assert answered > cases / 3
    assert noted > cases / 15


@pytest.mark.parametrize("used", [10, 66, 70, 83, 90, 100])
@pytest.mark.parametrize("note", [None, "mine"])
def test_an_ordinary_status_line_needs_no_python(status_line, tmp_path, used, note):
    payload = _status_payload(tmp_path, used, rate_limits={"five_hour": {"resets_at": 1798113600}})
    files = {f"data/memory/handoff/{note}.md": NOTES[note]} if note else {}
    original = {"type": "command", "command": "printf 'model | t\\nbar\\n'", "padding": 2}
    ran, shown = status_line([handoff_reminder._encode(original), "70"], json.dumps(payload), files)
    assert ran
    assert shown.endswith("\nbar\n") and ("建議準備" in shown) == (used >= 70 and not note)


def test_the_reading_reaches_the_ninety_percent_rule(gate, reminder, tmp_path, monkeypatch):
    """The Rust reading, and what Python stored beside it, are what force() decides on."""
    environment, states, local = reminder
    local.write_text(json.dumps({"data_repo": str(tmp_path / "data")}), encoding="utf-8")
    arguments = [handoff_reminder._encode(None), "70"]

    def redraw(used: int) -> None:
        assert not _asks_status(gate, arguments, _status_payload(tmp_path, used), environment)

    stop = {**_status_payload(tmp_path), "hook_event_name": "Stop"}
    redraw(89)
    assert handoff_reminder.force(stop) is None
    redraw(90)
    answer = handoff_reminder.force(stop)
    assert answer and answer["decision"] == "block"
    redraw(91)
    assert json.loads(next(states.glob("*.json")).read_text(encoding="utf-8"))["asks"] == 1
    assert handoff_reminder.force(stop) is not None
    redraw(92)
    assert handoff_reminder.force(stop) is None    # 最多擋兩次,重畫狀態列不會重新計算


def _asks_status(gate: Path, arguments: list, payload: dict, environment: dict) -> bool:
    done = subprocess.run(
        [str(gate), handoff_reminder.STATUS_COMMAND, *arguments], input=json.dumps(payload).encode(),
        capture_output=True, check=False, timeout=30,
        env={**os.environ, **{key: str(value) for key, value in environment.items()}},
    )
    return done.returncode == 1


def test_a_taken_lock_leaves_the_reading_alone(status_line, gate, tmp_path):
    """Python gives up after 0.2 s and shows the line without a note; so does Rust."""
    home = tmp_path / "locked"
    (home / ".claude").mkdir(parents=True)
    arguments = [handoff_reminder._encode({"type": "command", "command": "printf shown"}), "70"]
    environment = {**os.environ, "HOME": str(home), config.DATA_REPO_ENV: str(home / "data")}

    def draw() -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(gate), handoff_reminder.STATUS_COMMAND, *arguments], capture_output=True, check=False, timeout=30,
            input=json.dumps(_status_payload(tmp_path, 80)).encode(), env=environment,
        )

    locking.BACKUP_BASE = home / ".ai-config-backup"
    with locking.apply_lock():
        held = draw()
    assert (held.returncode, held.stdout) == (0, b"shown")
    assert not (home / ".claude/.acg-handoff-reminder").exists()
    assert "建議準備" in draw().stdout.decode()


def test_a_status_command_that_hangs_is_cut_off(status_line, tmp_path):
    arguments = [handoff_reminder._encode({"type": "command", "command": "printf early; exec sleep 20"}), "70"]
    started = time.monotonic()
    ran, shown = status_line(arguments, json.dumps(_status_payload(tmp_path)), {})
    assert ran and shown == ""
    # Windows 的 Git Bash 底下還有一層,只結束得了外面那個:兩邊都要等到指令自己做完
    assert os.name == "nt" or time.monotonic() - started < 12


@pytest.mark.skipif(os.name == "nt", reason="建立連結要權限")
def test_a_reading_is_never_written_through_a_link(gate, tmp_path):
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    (home / ".claude").mkdir(parents=True)
    elsewhere.mkdir()
    (home / ".claude/.acg-handoff-reminder").symlink_to(elsewhere)
    environment = {"HOME": home, config.DATA_REPO_ENV: home / "data"}
    assert _asks_status(gate, [handoff_reminder._encode(None), "70"], _status_payload(tmp_path), environment)
    assert list(elsewhere.iterdir()) == []


# 以下是獨立審查重現出來的(2026-12-25)


@pytest.mark.skipif(os.name == "nt", reason="建立連結要權限")
def test_a_folder_swapped_while_waiting_for_the_lock_is_noticed(gate, tmp_path, monkeypatch):
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    states = home / ".claude/.acg-handoff-reminder"
    states.mkdir(parents=True)
    elsewhere.mkdir()
    monkeypatch.setattr(locking, "BACKUP_BASE", home / ".ai-config-backup")
    with locking.apply_lock():
        started = subprocess.Popen(
            [str(gate), handoff_reminder.STATUS_COMMAND, handoff_reminder._encode(None), "70"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "HOME": str(home), config.DATA_REPO_ENV: str(home / "data")},
        )
        assert started.stdin
        started.stdin.write(json.dumps(_status_payload(tmp_path, 93)).encode())
        started.stdin.close()
        time.sleep(0.08)    # 它最多等 0.2 秒
        states.rename(home / "aside")
        states.symlink_to(elsewhere)
    started.stdin = None
    assert started.wait(timeout=20) == 1
    started.communicate()
    assert list(elsewhere.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="建立連結要權限")
def test_the_reset_time_is_never_written_through_a_link(gate, tmp_path, monkeypatch):
    home, target = tmp_path / "home", tmp_path / "mine.json"
    target.write_text("{}", encoding="utf-8")
    path = home / ".local/state/acg/window-claude.json"
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    payload = _status_payload(tmp_path, 93, rate_limits={"five_hour": {"resets_at": 123}})
    environment = {"HOME": home, config.DATA_REPO_ENV: home / "data", "XDG_STATE_HOME": ""}
    assert _asks_status(gate, [handoff_reminder._encode(None), "70"], payload, environment)
    monkeypatch.setattr(keepalive_settings, "HOME", home)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    keepalive_window.record_window(payload)
    assert target.read_text(encoding="utf-8") == "{}"
    path.unlink()
    keepalive_window.record_window(payload)
    assert json.loads(path.read_text(encoding="utf-8")) == {"resets_at": 123}
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]


@pytest.mark.parametrize("odd", ["number", "name", "zero"])
def test_odd_input_ends_up_the_same_on_both_sides(status_line, tmp_path, odd):
    arguments, files = [handoff_reminder._encode(None), "70"], {}
    text = json.dumps(_status_payload(tmp_path, 93))
    if odd == "number":
        text = text[:-1] + ', "x": ' + "9" * 4301 + "}"
    elif odd == "name":
        files = {"data/memory/handoff/.md": NOTES["mine"]}
    else:
        text = text.replace("93", "-0")
    ran, shown = status_line(arguments, text, files)
    assert ran == (odd != "number")
    assert ("交接已寫好" in shown) == (odd == "name")


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 會找不到 bash")
def test_without_git_bash_in_its_usual_place_python_looks_for_a_shell(gate, tmp_path):
    environment = {
        "HOME": tmp_path, config.DATA_REPO_ENV: tmp_path / "data", "PROGRAMFILES": tmp_path / "none",
        "CLAUDE_CODE_GIT_BASH_PATH": "",
    }
    original = {"type": "command", "command": "echo shown"}
    assert _asks_status(gate, [handoff_reminder._encode(original), "70"], _status_payload(tmp_path), environment)
    assert not (tmp_path / ".claude").exists()


# ─── handing over, and staying in step with Python ─────────────────────


def test_anything_else_is_handed_over(gate):
    assert _asks(gate, "__memory-project-entry", ["x"], "{}")
    assert _asks(gate, "status", [], "")


@pytest.mark.skipif(os.name == "nt", reason="用 shell script 假裝主程式")
def test_the_handover_passes_everything_through(gate, tmp_path):
    shutil.copy2(gate, tmp_path / NAME)
    beside = tmp_path / "ai-config"
    beside.write_text('#!/bin/sh\nprintf "%s|" "$@"; cat; echo reason >&2; exit 2\n')
    beside.chmod(0o755)
    text = _bash("gh auth switch 中文")
    data = _rules(tmp_path / "data dir", {"rules": RULES})
    done = subprocess.run(
        [str(tmp_path / NAME), "__command-guard", str(data)], input=text.encode(), capture_output=True,
        check=False,
    )
    assert done.returncode == 2
    assert done.stdout.decode() == f"__command-guard|{data}|{text}"
    assert done.stderr == b"reason\n"


def test_the_rust_side_uses_the_same_patterns():
    """Runs without the binary: a pattern changed on one side only fails here."""
    guard = (ROOT / "hook/src/guard.rs").read_text(encoding="utf-8")
    commit = (ROOT / "hook/src/commit.rs").read_text(encoding="utf-8")
    for pattern in (
        command_guard._ASSIGNMENT, command_guard._REDIRECTION, command_guard._BARE_REDIRECTION,
        command_guard._AMPERSAND_REDIRECTION, command_guard._HEREDOC_START,
    ):
        assert f'"{pattern.pattern}"' in guard
    assert f'"{commit_style._SUBJECT.pattern}"' in commit
    assert f'"{commit_style._HEREDOC.pattern}"' in commit
    assert f"MAX_SUBJECT: usize = {commit_style.MAX_SUBJECT};" in commit

    def listed(name: str) -> set:
        found = re.search(rf"const {name}: &\[&str\] = &\[(.*?)\];", guard, re.DOTALL)
        assert found
        return set(re.findall(r'"([^"]+)"', found[1]))

    assert listed("KEYWORDS") == command_guard._KEYWORDS
    assert listed("WRAPPERS") == command_guard._WRAPPERS
    assert listed("WRAPPER_OPERAND") == command_guard._WRAPPER_OPERAND
    for name, table in (
        ("query_options", command_guard._QUERY_OPTIONS), ("wrapper_values", command_guard._WRAPPER_VALUES),
    ):
        body = guard.split(f"fn {name}(", 1)[1].split("\n}\n", 1)[0]
        rows = re.findall(r'"([a-z]+)" => &\[(.*?)\]', body)
        assert {wrapper: set(re.findall(r'"([^"]+)"', options)) for wrapper, options in rows} == table
