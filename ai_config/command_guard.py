"""Shell commands the user has ruled out are refused before they run.

A rule written into CLAUDE.md is advice: the model has to remember it, and
the failures this guards against were each a sentence there that got passed
over. This PreToolUse hook reads the rules out of the database
(`claude/command-guard.json`) and, when the Bash command about to run starts
one of them, exits 2 so the reason goes back to the model instead.

Only the start of each simple command is matched, after leading
assignments, redirections, `!`, shell keywords (`if`, `then`, `do`...) and
wrappers such as `sudo -u x` or `env -i`. `git commit -m "never run gh auth
switch"` mentions a ruled-out command without running it, and a heredoc body
is text handed to a command, so both are left out. The guard catches
mistakes, not someone set on getting around it: `bash -c "..."`, quoted
`$(...)`, `eval` and a race between two hooks checking `when_running` at the
same moment all pass.

Opt-in per machine through the hook registry, like commit-style: the entry
names this machine's executable and the database it reads, so gather strips
it and apply re-adds the local one.
"""

import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from .subproc import UTF8

RULES_FILE = Path("claude") / "command-guard.json"
MAX_INPUT = 4 * 1024 * 1024

_SEPARATORS = ";&|()\n"
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_REDIRECTION = re.compile(r"^\d*(?:[<>]|&>)")
# 只有符號、目標在下一個詞的重導向,例如 `2> log`
_BARE_REDIRECTION = re.compile(r"^\d*(?:[<>]{1,2}|&>{1,2}|>&)$")
# 這些只是換個方式執行後面的指令,判斷時要跳過
_WRAPPERS = {
    "env", "command", "exec", "time", "nohup", "sudo", "nice", "!",
    "timeout", "stdbuf", "setsid", "ionice", "flock",
}
# 這些 wrapper 第一個非選項的詞是參數(逾時秒數、鎖檔),不是要跑的指令
_WRAPPER_OPERAND = {"timeout", "flock"}
# `command -v npm`、`sudo -l npm` 只是查詢,不會執行後面的指令
_QUERY_OPTIONS = {"command": {"-v", "-V"}, "sudo": {"-l", "-v", "-k", "-K"}}
# 會吃掉下一個詞當參數的 wrapper 選項
_WRAPPER_VALUES = {
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-U"},
    "env": {"-u", "-C", "-S"},
    "nice": {"-n"},
    "ionice": {"-c", "-n", "-p"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
}
# `2>&1`、`>&2`、`&>log` 的 & 不是指令分隔
_AMPERSAND_REDIRECTION = re.compile(r"\d*>&(?:\d+|-)|&>>?")
_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "{"}
# `<<<` 是 here-string,不是 heredoc
_HEREDOC_START = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


# Claude Code 的子代理工具，舊版叫 Task
AGENT_TOOLS = ("Agent", "Task")


@dataclass(frozen=True)
class AgentRule:
    """A subagent launch this rule turns away.

    With `description`, a matching subagent must run on one of these models;
    a fork inherits the parent's model and takes no `model`, so listed
    subagent types are let through. With `subagent_type`, a matching type is
    refused outright, only where `when_env` is set if it names a variable:
    inside herdr, Codex work goes to a helper pane the user can watch.
    """

    name: str
    description: "re.Pattern | None"
    require_model: tuple[str, ...]
    reason: str
    allow_subagent_types: tuple[str, ...] = ("fork",)
    subagent_type: "re.Pattern | None" = None
    when_env: str = ""


@dataclass(frozen=True)
class Rule:
    name: str
    command: re.Pattern
    reason: str
    when_file: str = ""
    when_running: "re.Pattern | None" = None


def load_rules(data_dir: Path) -> "tuple[list[Rule], list[str]]":
    """The usable rules, and why each unusable one was skipped.

    A broken rule must never block every command, so it is dropped and
    reported instead of failing the whole file.
    """
    path = data_dir / RULES_FILE
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError) as exc:
        return [], [f"{path} 讀不了:{exc}"]
    entries = document.get("rules") if isinstance(document, dict) else None
    if not isinstance(entries, list):
        return [], [f"{path} 沒有 rules 陣列"]
    rules, problems = [], []
    for index, entry in enumerate(entries):
        label = entry.get("name") if isinstance(entry, dict) else None
        label = label if isinstance(label, str) and label else f"#{index + 1}"
        try:
            rules.append(_rule(entry, label))
        except (TypeError, ValueError, re.error) as exc:
            problems.append(f"規則 {label} 略過:{exc}")
    return rules, problems


def load_agent_rules(data_dir: Path) -> "tuple[list[AgentRule], list[str]]":
    """The usable `agent_rules`, and why each unusable one was skipped."""
    path = data_dir / RULES_FILE
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError) as exc:
        return [], [f"{path} 讀不了:{exc}"]
    entries = document.get("agent_rules", []) if isinstance(document, dict) else []
    if not isinstance(entries, list):
        return [], [f"{path} 的 agent_rules 不是陣列"]
    rules, problems = [], []
    for index, entry in enumerate(entries):
        label = entry.get("name") if isinstance(entry, dict) else None
        label = label if isinstance(label, str) and label else f"#{index + 1}"
        try:
            rules.append(_agent_rule(entry, label))
        except (TypeError, ValueError, re.error) as exc:
            problems.append(f"規則 {label} 略過:{exc}")
    return rules, problems


def _strings(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise TypeError(f"{field} 要是字串陣列")
    return tuple(value)


def _agent_rule(entry: object, label: str) -> AgentRule:
    if not isinstance(entry, dict):
        raise TypeError("不是物件")
    description, reason = entry.get("description"), entry.get("reason")
    kind, when_env = entry.get("subagent_type"), entry.get("when_env", "")
    if not isinstance(reason, str) or not reason:
        raise ValueError("缺 reason")
    if not isinstance(when_env, str):
        raise TypeError("when_env 要是字串")
    # 空白或不合法的變數名永遠讀不到,規則會默默失效;明寫成空字串則變成到處都擋
    if "when_env" in entry and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", when_env):
        raise ValueError(f"when_env 不是合法的環境變數名:{when_env!r}")
    if when_env and kind is None:
        raise ValueError("when_env 只能用在 subagent_type 規則")
    if kind is not None:
        if not isinstance(kind, str) or not kind:
            raise ValueError("subagent_type 要是非空字串")
        # 兩種寫在一起會默默變成整個類型都擋:「codex 審查要用 opus」就連合規的也擋掉
        if any(field in entry for field in ("description", "require_model", "allow_subagent_types")):
            raise ValueError("subagent_type 不能跟 description、require_model 寫在同一條")
        return AgentRule(
            name=label, description=None, require_model=(), reason=reason,
            allow_subagent_types=(), subagent_type=re.compile(kind, re.IGNORECASE),
            when_env=when_env,
        )
    if not isinstance(description, str) or not description:
        raise ValueError("缺 description 或 subagent_type")
    models = _strings(entry.get("require_model"), "require_model")
    allowed = _strings(entry.get("allow_subagent_types", ["fork"]), "allow_subagent_types")
    return AgentRule(
        name=label, description=re.compile(description, re.IGNORECASE),
        require_model=models, reason=reason, allow_subagent_types=allowed,
    )


def agent_violations(tool_input: dict, rules: list[AgentRule]) -> list[AgentRule]:
    """Rules a subagent launch breaks.

    A description rule: the description matches but the model does not. A
    type rule: the subagent type matches where its variable is set.
    """
    description = tool_input.get("description")
    model = tool_input.get("model")
    subagent_type = tool_input.get("subagent_type")
    found = []
    for rule in rules:
        if rule.subagent_type is not None:
            if (
                isinstance(subagent_type, str)
                and rule.subagent_type.search(subagent_type)
                and (not rule.when_env or os.environ.get(rule.when_env))
            ):
                found.append(rule)
        elif (
            rule.description is not None
            and isinstance(description, str)
            and rule.description.search(description)
            and subagent_type not in rule.allow_subagent_types
            and model not in rule.require_model
        ):
            found.append(rule)
    return found


def _rule(entry: object, label: str) -> Rule:
    if not isinstance(entry, dict):
        raise TypeError("不是物件")
    command, reason = entry.get("command"), entry.get("reason")
    if not isinstance(command, str) or not command:
        raise ValueError("缺 command")
    if not isinstance(reason, str) or not reason:
        raise ValueError("缺 reason")
    when_file = entry.get("when_file", "")
    when_running = entry.get("when_running", "")
    if not isinstance(when_file, str) or not isinstance(when_running, str):
        raise TypeError("when_file / when_running 要是字串")
    if when_file and not _contained_name(when_file):
        raise ValueError(f"when_file 要是相對檔名,不能往外走:{when_file}")
    return Rule(
        name=label, command=re.compile(command), reason=reason,
        when_file=when_file,
        when_running=re.compile(when_running) if when_running else None,
    )


def _without_heredoc_bodies(command: str) -> str:
    """Drop every heredoc body: it is data handed to a command, not commands."""
    lines = command.split("\n")
    kept, waiting = [], []
    for line in lines:
        if waiting:
            if line.strip() == waiting[0]:
                waiting.pop(0)
            continue
        kept.append(line)
        waiting.extend(found[2] for found in _HEREDOC_START.finditer(line))
    return "\n".join(kept)


def simple_commands(command: str) -> "list[tuple[int, list[str]]] | None":
    """Each simple command's subshell depth and words, or None when unreadable."""
    text = _without_heredoc_bodies(command).replace("\\\n", " ")
    text = _AMPERSAND_REDIRECTION.sub(" ", text)
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_SEPARATORS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    found: list[tuple[int, list[str]]] = []
    words: list[str] = []
    depth = 0
    for token in tokens:
        if token and set(token) <= set(_SEPARATORS):
            if words:
                found.append((depth, words))
            words = []
            depth += token.count("(") - token.count(")")
            depth = max(depth, 0)
        else:
            words.append(token)
    if words:
        found.append((depth, words))
    return found


def _effective(words: list[str]) -> list[str]:
    """The words from the command actually being run onward."""
    rest = list(words)
    while rest:
        head = rest[0]
        if _ASSIGNMENT.match(head) or _REDIRECTION.match(head) or head in _KEYWORDS:
            rest.pop(0)
            if _BARE_REDIRECTION.match(head) and rest:
                rest.pop(0)
            continue
        if head in _WRAPPERS:
            rest.pop(0)
            takes_value = _WRAPPER_VALUES.get(head, set())
            while rest and rest[0].startswith("-"):
                option = rest.pop(0)
                if option in _QUERY_OPTIONS.get(head, set()):
                    return []
                if option in takes_value and rest:
                    rest.pop(0)
            if head in _WRAPPER_OPERAND and rest:
                rest.pop(0)
            continue
        break
    if rest:
        # `/usr/bin/npm`、`C:\\...\\npm.cmd` 跑的還是 npm
        rest[0] = re.split(r"[\\/]", rest[0])[-1]
    return rest


def _contained_name(name: str) -> bool:
    """when_file names a file beside the command, never a path out of it.

    Judged by both path flavours: the same rules file is read on Windows,
    where `/etc/passwd` has no drive and would otherwise count as relative.
    """
    if not name:
        return False
    for pure in (PurePosixPath(name), PureWindowsPath(name)):
        if pure.is_absolute() or pure.anchor or ".." in pure.parts:
            return False
    return True


def _has_file_upward(start: Path, name: str) -> bool:
    """`name` is a file in start or a parent, stopping at the repository root."""
    for directory in (start, *start.parents):
        if (directory / name).is_file():
            return True
        if (directory / ".git").exists():
            return False
    return False


def _native(path: str) -> str:
    """Git Bash spells C:\\x as /c/x; Python on Windows reads that as C:\\c\\x."""
    if os.name == "nt":
        found = re.match(r"^/([A-Za-z])(/|$)", path)
        if found:
            return f"{found[1]}:/{path[found.end():]}"
    return path


def _running(pattern: re.Pattern, problems: "list[str] | None" = None) -> bool:
    """Another process's command line matches, not counting our own ancestry.

    A shell that launched this check carries the checked text in its own
    arguments, and would otherwise always count as already running.
    """
    if os.name == "nt":
        # Windows 沒有便宜又可靠的方式列出完整指令列;寧可放行也不要誤擋
        return False
    try:
        listing = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,args="], capture_output=True, text=True, **UTF8,
            timeout=3, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        if problems is not None:
            problems.append(f"列不出行程,when_running 規則這次沒有作用:{exc}")
        return False
    parents, commands = {}, {}
    for line in listing.splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            pid = int(fields[0])
            parents[pid], commands[pid] = int(fields[1]), fields[2]
    ours, pid = set(), os.getpid()
    while pid and pid not in ours:
        ours.add(pid)
        pid = parents.get(pid, 0)
    return any(
        pattern.search(command) for pid, command in commands.items() if pid not in ours
    )


def violations(
    command: str, cwd: Path, rules: list[Rule], problems: "list[str] | None" = None,
) -> list[tuple[Rule, str]]:
    """(rule, the simple command it matched) for each rule the command breaks."""
    parsed = simple_commands(command)
    if not parsed or not rules:
        return []
    found = []
    # 子 shell 裡的 cd 出了括號就不算
    here = {0: cwd}
    previous: dict[int, Path] = {}
    for depth, words in parsed:
        base = here.get(depth) or here[max(d for d in here if d <= depth)]
        here = {d: p for d, p in here.items() if d <= depth}
        here[depth] = base
        effective = _effective(words)
        if not effective:
            continue
        if effective[0] == "cd" and len(effective) <= 2:
            target = effective[1] if len(effective) == 2 else "~"
            if target == "-":
                here[depth], previous[depth] = previous.get(depth, base), base
            # 有變數展開就不知道會到哪,維持原目錄
            elif "$" not in target and "`" not in target:
                previous[depth] = base
                here[depth] = (base / os.path.expanduser(_native(target))).resolve()
            continue
        text = " ".join(effective)
        for rule in rules:
            if not rule.command.match(text):
                continue
            if rule.when_file and not _has_file_upward(here[depth], rule.when_file):
                continue
            if rule.when_running is not None and not _running(rule.when_running, problems):
                continue
            found.append((rule, text))
    return found


def _warn(problems: list[str]) -> None:
    """Shown to the person: a rule that cannot work should not look active.

    Exit 0 stderr appears only in verbose mode, so the warning goes out as
    the hook's systemMessage instead.
    """
    if problems:
        message = "command-guard:" + ";".join(problems)
        print(json.dumps({"systemMessage": message}, ensure_ascii=False))


def run_hook(args: list[str]) -> int:
    """Hook entry point: exit 2 hands the reason back to the model.

    Anything unexpected lets the command through: a guard that crashes
    shows the person a hook error on every Bash call.
    """
    try:
        return _run_hook(args)
    except Exception:  # noqa: BLE001 - hook 出錯不能擋住所有指令
        return 0


def _run_hook(args: list[str]) -> int:
    if len(args) != 1:
        return 0
    try:
        payload = json.loads(sys.stdin.read(MAX_INPUT))
    except (ValueError, OSError):
        return 0
    if not isinstance(payload, dict):
        return 0
    if payload.get("tool_name") in AGENT_TOOLS:
        return _check_agent(payload, Path(args[0]))
    if payload.get("tool_name") != "Bash":
        return 0
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    cwd = payload.get("cwd")
    if not isinstance(command, str) or not isinstance(cwd, str) or not cwd:
        return 0
    rules, problems = load_rules(Path(args[0]))
    found = violations(command, Path(cwd), rules, problems)
    if not found:
        _warn(problems)
        return 0
    for rule, text in found:
        print(f"這個指令被 command-guard 的規則「{rule.name}」擋下:{text}", file=sys.stderr)
        print(f"  {rule.reason}", file=sys.stderr)
    print("\n請改用規則說的做法,不要繞過這個檢查。", file=sys.stderr)
    return 2


def _check_agent(payload: dict, data_dir: Path) -> int:
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    rules, problems = load_agent_rules(data_dir)
    found = agent_violations(tool_input, rules)
    if not found:
        _warn(problems)
        return 0
    for rule in found:
        if rule.subagent_type is not None:
            detail = f"subagent_type {tool_input.get('subagent_type')} 在這裡不能用"
        else:
            detail = f"model 要指定 {' 或 '.join(rule.require_model)}"
        print(
            f"這個子代理被 command-guard 的規則「{rule.name}」擋下:"
            f"{tool_input.get('description')}({detail})",
            file=sys.stderr,
        )
        print(f"  {rule.reason}", file=sys.stderr)
    # 類型被擋時換 model 也沒用,只給類型規則的指示
    if any(rule.subagent_type is not None for rule in found):
        print("\n請照規則說的做法派工，不要換個子代理類型來繞過這個檢查。", file=sys.stderr)
    else:
        print("\n請加上 model 參數重新派出，不要改寫描述來繞過這個檢查。", file=sys.stderr)
    return 2
