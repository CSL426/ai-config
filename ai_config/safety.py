"""Path preflight checks for managed repository and live destinations."""

import hashlib
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path

from .categories import includes, selected_paths
from .paths import (
    AGY_CANONICAL_SKILLS,
    AGY_HOME,
    AGY_LEGACY_SKILLS,
    CLAUDE_HOME,
    CODEX_CANONICAL_SKILLS,
    CODEX_HOME,
    CODEX_LEGACY_SKILLS,
    SCRIPT_DIR,
    WINDOWS_MODE,
)


def is_reparse_point(path: Path) -> bool:
    try:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        attributes = 0
    if attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
        return True
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction and is_junction())


def _same_path(left: Path, right: Path) -> bool:
    try:
        return os.path.samefile(left, right)
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(
            os.path.abspath(right)
        )


def _is_within_existing_root(path: Path, root: Path) -> bool:
    return any(_same_path(candidate, root) for candidate in (path, *path.parents))


def assert_root_not_reparse(path: Path, label: str = "managed root") -> None:
    if is_reparse_point(path):
        raise RuntimeError(f"Refusing reparse point {label}: {path}")


def assert_no_symlinks(path: Path) -> None:
    if is_reparse_point(path):
        raise RuntimeError(f"Refusing reparse point in managed path: {path}")
    if not path.exists() or not path.is_dir():
        return
    for child in path.rglob("*"):
        if is_reparse_point(child):
            raise RuntimeError(f"Refusing reparse point in managed path: {child}")


def assert_internal_symlinks(path: Path) -> None:
    if is_reparse_point(path):
        raise RuntimeError(f"Refusing reparse point managed root: {path}")
    if not path.exists() or not path.is_dir():
        return
    root = Path(os.path.abspath(path))
    for child in path.rglob("*"):
        if not is_reparse_point(child):
            continue
        if not child.is_symlink():
            raise RuntimeError(f"Refusing non-symlink reparse point: {child}")
        try:
            raw_target = Path(os.readlink(child))
        except OSError as exc:
            raise RuntimeError(f"Cannot read managed symlink target: {child}") from exc
        if raw_target.is_absolute():
            raise RuntimeError(f"Refusing absolute managed symlink: {child}")
        try:
            resolved = (child.parent / raw_target).resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise RuntimeError(f"Refusing broken managed symlink: {child}") from exc
        if not _is_within_existing_root(resolved, root):
            raise RuntimeError(f"Refusing managed symlink escaping root: {child}")


def assert_safe_write_target(path: Path) -> None:
    if is_reparse_point(path):
        raise RuntimeError(f"Refusing reparse point file destination: {path}")
    parent = path.parent
    if is_reparse_point(parent):
        raise RuntimeError(f"Refusing reparse point parent destination: {parent}")


def codex_agents_shared_target(path: "Path | None" = None) -> "Path | None":
    agents = path or CODEX_HOME / "AGENTS.md"
    if not is_reparse_point(agents):
        return None
    if not agents.is_symlink():
        raise RuntimeError(f"Refusing non-symlink Codex AGENTS reparse point: {agents}")
    try:
        target = Path(os.readlink(agents))
    except OSError as exc:
        raise RuntimeError(f"Cannot read Codex AGENTS link target: {agents}") from exc
    if not target.is_absolute():
        target = agents.parent / target
    target = Path(os.path.abspath(target))
    expected = Path(os.path.abspath(CLAUDE_HOME / "CLAUDE.md"))
    if not _same_path(target, expected):
        raise RuntimeError(f"Refusing Codex AGENTS link target mismatch: {agents}")
    assert_safe_write_target(expected)
    if not expected.is_file():
        raise RuntimeError(f"Refusing broken Codex AGENTS shared target: {expected}")
    return expected


def assert_managed_paths_safe(
    root: Path, file_names: tuple[str, ...], directory_names: tuple[str, ...]
) -> None:
    _assert_tool_root(root)
    for name in file_names:
        assert_safe_write_target(root / name)
    for name in directory_names:
        assert_no_symlinks(root / name)


def _assert_tool_root(path: Path) -> None:
    assert_root_not_reparse(path, "tool home")


def _assert_expected_agy_link() -> None:
    skills = AGY_HOME / "skills"
    if not is_reparse_point(skills):
        assert_no_symlinks(skills)
        return
    target = Path(os.readlink(skills))
    if not target.is_absolute():
        target = skills.parent / target
    if not any(
        _same_path(target.resolve(), expected.resolve())
        for expected in (AGY_CANONICAL_SKILLS, AGY_LEGACY_SKILLS)
    ):
        raise RuntimeError(
            f"Refusing reparse point Antigravity skills target mismatch: {skills}"
        )


def _assert_expected_legacy_path(
    legacy: Path,
    canonical: Path,
    tool_label: str,
) -> None:
    if not is_reparse_point(legacy):
        assert_no_symlinks(legacy)
        return
    try:
        target = Path(os.readlink(legacy))
    except OSError as exc:
        raise RuntimeError(
            f"Cannot read legacy {tool_label} skills target: {legacy}"
        ) from exc
    if not target.is_absolute():
        target = legacy.parent / target
    if not _same_path(target.resolve(), canonical.resolve()):
        raise RuntimeError(
            f"Refusing reparse point legacy {tool_label} skills target mismatch: "
            f"{legacy}"
        )


def assert_tool_destinations_safe(
    tools: list[str],
    stages: "Mapping[str, Path] | None" = None,
    *,
    category: str = "all",
) -> None:
    settings = includes(category, "settings")
    skills = includes(category, "skills")
    for tool in tools:
        if tool == "claude":
            assert_managed_paths_safe(
                CLAUDE_HOME,
                tuple(selected_paths(
                    ("CLAUDE.md", "mcp.json", "settings.json", "statusline.sh"),
                    category,
                )),
                tuple(selected_paths(("rules", "agents", "commands", "skills"), category)),
            )
        elif tool == "codex":
            assert_managed_paths_safe(
                CODEX_HOME,
                ("config.toml",) if settings else (),
                ("rules",) if settings else (),
            )
            if settings:
                shared_target = codex_agents_shared_target()
                if shared_target is not None and (SCRIPT_DIR / "codex/AGENTS.md").is_file():
                    raise RuntimeError(
                        "Refusing to apply Codex-specific AGENTS.md through the "
                        "shared Claude instructions link"
                    )
            if skills:
                assert_root_not_reparse(CODEX_CANONICAL_SKILLS.parent)
                assert_no_symlinks(CODEX_CANONICAL_SKILLS)
                _assert_expected_legacy_path(
                    CODEX_LEGACY_SKILLS, CODEX_CANONICAL_SKILLS, "Codex"
                )
        elif tool == "agy":
            assert_root_not_reparse(AGY_HOME, "Antigravity CLI root")
            assert_root_not_reparse(AGY_HOME.parent, "Antigravity root")
            if settings:
                for name in ("mcp_config.json", "settings.json"):
                    assert_safe_write_target(AGY_HOME / name)
                if stages is None or (stages[tool] / "plugins").is_dir():
                    assert_internal_symlinks(AGY_HOME / "plugins")
            if skills:
                assert_root_not_reparse(AGY_CANONICAL_SKILLS.parent)
                assert_root_not_reparse(AGY_LEGACY_SKILLS.parent)
                assert_no_symlinks(AGY_CANONICAL_SKILLS)
                _assert_expected_legacy_path(
                    AGY_LEGACY_SKILLS, AGY_CANONICAL_SKILLS, "Antigravity"
                )
                if not WINDOWS_MODE:
                    _assert_expected_agy_link()


_SECRET_KEYS = (
    rb"[\"']?(?:password|secret|token|api[_-]?key|api[_-]?secret|"
    rb"auth[_-]?token|access[_-]?token|private[_-]?key|database_url|"
    rb"github_token|aws_(?:access_key_id|secret_access_key|session_token)|"
    rb"stripe_(?:secret_key|api_key))[\"']?\s*[:=]"
    # 值是 shell 的變數或指令替換($(...)、${...}、$NAME)或成對的短 <佔位符> 時不是
    # 寫死的憑證:交接裡的 GH_TOKEN=$(gh auth token --user X)、日誌裡的
    # OPENAI_API_KEY=<金鑰> 都曾擋下一整晚的自動上傳。
    # 只提到參數名、後面沒有值的也不是:日誌寫「`?token=` 網址參數會外洩」擋了兩晚。
    # 只認 URL/shell 寫法(沒加引號的 key 緊接著 =):= 後面直接收尾,或空白後接著
    # 中文說明(shell 裡 `token= x` 本來就是空值)。用 : 的 JSON、YAML 一律照舊檢查,
    # 值寫在下一行或是 | 區塊都可能是真的憑證
    # 明擺著的佔位值也不是:交接裡的 ARWIN_BRAIN_TOKEN=unused 讓一份壓測交接留在本機兩天。
    # 只認這張清單,不放過「全小寫」:真的密碼也可能全是小寫字。none、null、changeme、
    # xxx、*** 不在清單裡:它們也常是真的預設密碼或被遮住一半的真值
    # 值是行內程式碼包著的取得指令(token: `gh auth token -u X`)也不是:日誌記的是怎麼拿,
    # 不是拿到的值。只認這個指令與 shell 替換,`abc123` 這種反引號裡的真值照樣抓
    # 程式碼段要在值結束前收尾:`gh auth token` 後面再接一串字,那串字照樣當值檢查
    rb"(?!\s*`(?:gh\s+auth\s+token\b|\$[({A-Za-z_])[^`\n]*`"
    rb"(?=[ \t]*(?:\r?\n|$|[)\],;]|[\x80-\xff])))"
    rb"(?!\s*[\"']?(?:\$[({A-Za-z_]|<[^<>\s][^<>\n]{0,39}>|"
    rb"(?:unused|dummy|example|placeholder|redacted)"
    # 佔位詞後面要是值真的結束了(行尾、引號、右括號或中文);空白、逗號後面可能還接著
    # 真值(token=none abc123),example.com.key9 也不算
    rb"[\"']?(?=\r?\n|$|[\"'`)\]]|[\x80-\xff])))"
    rb"(?!(?<=[A-Za-z0-9_]=)(?:[`&)\],;]|\r?\n|$|[ \t]+[\x80-\xff]))"
)
# 整段包在行內程式碼裡的 key(`token:`)是在講這個 key:日誌講憑證規則本身時被
# 當成憑證。前後都要有反引號才算,`token:`secret`` 的值照樣要抓
_IN_CODE_SPAN = rb"(?:(?<=`)" + _SECRET_KEYS + rb"(?!(?<=:)`))"
# 中文句子裡提到 key、後面接的也是中文,是在講這個東西,不是設定值:交接寫
# 「確認日誌的 token:真的就刪值」被當成憑證,整份交接留在本機。行首的
# password: 中文密碼 前面沒有中文,照舊算憑證
_IN_PROSE = rb"(?:(?<=[\x80-\xff])|(?<=[\x80-\xff][ \t]))"

# token 本體在第一個非 token 字元之前要出現大寫或數字;整段比對不分大小寫,這裡要分
_RANDOM = rb"(?-i:(?=[a-z_-]*[A-Z0-9]))"

# 憑證樣式:push 的最後一道關卡與記憶寫入的第一道關卡共用同一份定義,
# 兩邊分頭維護遲早會漂移
SECRET_PATTERN = re.compile(
    rb"(?:(?<![\x80-\xff])(?<![\x80-\xff][ \t])(?<!`)" + _SECRET_KEYS + rb")|"
    + _IN_CODE_SPAN + rb"|"
    rb"(?:" + _IN_PROSE + _SECRET_KEYS + rb"(?![ \t]*[\x80-\xff]))|"
    rb"(?:authorization\s*[:=]\s*[\"']?bearer\s+\S+)|"
    rb"(?:-----BEGIN (?:[A-Z]+ ){0,2}PRIVATE KEY(?: BLOCK)?-----)|"
    # 真的 token 本體是隨機字元,一定混有大寫或數字;全是小寫加連字號的是英文:
    # 記憶檔名 ask-peer-session-for-windows 裡的 sk-peer-session-for-windows 曾把
    # 一整份交接留在本機。前面接什麼字不管,黏在單字後面的真 token 照樣要抓
    rb"(?:github_pat_" + _RANDOM + rb"[A-Za-z0-9_]{20,}|gh[pousr]_" + _RANDOM
    + rb"[A-Za-z0-9]{20,}|"
    rb"AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    rb"sk-(?:proj-)?" + _RANDOM + rb"[A-Za-z0-9_-]{20,})",
    re.IGNORECASE,
)


# 使用者讀過、確認是誤判的整行(--allow-secret-path):只存雜湊，不存內容。
# 只認一字不差的整行：片段會只剩 key(`password =`),放行一次就連之後的真值也放過
REVIEWED_FILE = "memory/.secret-reviewed"
_KEY = re.compile(r"[0-9a-f]{64}")
# 筆記裡用行內程式碼寫的 shell 預設值寫法，值是公開的預設或佔位詞:在講 compose 的寫法，
# 不是憑證(openVman 12/07 的 `GRAFANA_PASSWORD:-admin` 被之後每天的日誌引用、每天擋)
_SHELL_DEFAULT = re.compile(
    rb"`[A-Za-z_][A-Za-z0-9_]*:-(?:admin|unused|dummy|example|placeholder|redacted)?`"
)


def _line_key(line: bytes) -> str:
    return hashlib.sha256(line.strip()).hexdigest()


def _note_view(data: bytes) -> bytes:
    def mask_default(match: re.Match[bytes]) -> bytes:
        # The default is public, but the variable name can itself contain a token.
        name = match.group()[1:].partition(b":")[0]
        return match.group() if SECRET_PATTERN.search(name) else b"``"

    return _SHELL_DEFAULT.sub(mask_default, data)


def reviewed_keys_of(contents: "list[bytes]") -> "frozenset[str]":
    """The keys of every whole line the check flags in these contents."""
    return frozenset(
        _line_key(line) for data in contents for line in _note_view(data).splitlines()
        if SECRET_PATTERN.search(line)
    )


def reviewed_keys(root: Path) -> "frozenset[str]":
    path = root / REVIEWED_FILE
    try:
        # 一份清單決定哪些行不擋:連結指到別處的不算
        if path.is_symlink() or is_reparse_point(path):
            return frozenset()
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return frozenset()
    return frozenset(line.strip() for line in text.splitlines() if _KEY.fullmatch(line.strip()))


# 這些在 key 後面時，值其實從下一行開始:YAML 區塊(| >)、註解、續行、還沒收尾的結構
_NOT_A_VALUE = re.compile(rb"[|>][-+0-9]*(?:\s+#.*)?|#.*|.*\\|[\[{(]")


def _value_on_line(rest: bytes) -> bool:
    """Whether the text after a key on its own line is the value itself, not a pointer to the next line."""
    # Quoted values can continue at column zero, including TOML multiline strings.
    value = rest.strip(b" \t\r")
    # YAML aliases refer to an anchor whose value is outside the reviewed line.
    if b"*" in value:
        return False
    quote = value[:1]
    if quote in (b'"', b"'") and (
        value.startswith(quote * 3) or not value.endswith(quote) or value.endswith(b"\\" + quote)
    ):
        return False
    core = rest.strip(b" \t\r`'\"")
    return bool(core) and not _NOT_A_VALUE.fullmatch(core) and any(c.isalnum() for c in core.decode("utf-8", "replace"))


def carries_unreviewed_secret(data: bytes, reviewed: "frozenset[str]") -> bool:
    """Whether a note holds a credential-looking match nobody has reviewed.

    Every match over the whole note is judged on its own. It is exempt only
    when it lies inside one line whose exact text was reviewed and that line
    also holds what follows the key. A key at the end of a line, whose value
    may be on the next one, a private-key header, whose body follows, and a
    match that crosses lines are always held (second review, 1.0.181).
    """
    view = _note_view(data)
    for match in SECRET_PATTERN.finditer(view):
        line_start = view.rfind(b"\n", 0, match.start()) + 1
        newline = view.find(b"\n", match.start())
        line_end = len(view) if newline < 0 else newline
        line = view[line_start:line_end]
        if match.end() > line_end or b"PRIVATE KEY" in match.group().upper():
            return True
        if not _value_on_line(view[match.end():line_end]):
            return True
        if _continues(view, line, line_end):
            return True
        if _line_key(line) not in reviewed:
            return True
    return False


def _continues(view: bytes, line: bytes, line_end: int) -> bool:
    """Whether the next line is indented deeper: then the value may go on there.

    YAML alone has block markers, tags (!!str), anchors (&pw) and more ways
    to start a value on this line and carry it on the next; recognizing each
    one missed the next one (third review, 1.0.181), so any deeper line counts.
    """
    indent = len(line) - len(line.lstrip(b" \t"))
    while line_end < len(view):
        start = line_end + 1
        newline = view.find(b"\n", start)
        line_end = len(view) if newline < 0 else newline
        following = view[start:line_end]
        if not following.strip():
            continue
        # An indented '#' can be literal YAML block content, even on its own.
        if len(following) - len(following.lstrip(b" \t")) > indent:
            return True
        if not following.lstrip().startswith(b"#"):
            return False
    return False


def looks_like_secret(text: str) -> bool:
    """Whether text carries something that must never reach the repository."""
    return bool(SECRET_PATTERN.search(text.encode("utf-8", "surrogatepass")))
