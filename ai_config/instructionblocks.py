"""Keep memory enablement local when applying shared instruction files."""

from collections.abc import Mapping
from pathlib import Path

from .categories import includes
from .paths import tool_home
from .safety import codex_agents_shared_target

_BEGIN = b"<!-- acg:memory:begin -->"
_END = b"<!-- acg:memory:end -->"


def _block_span(content: bytes) -> tuple[int, int] | None:
    starts, ends = content.count(_BEGIN), content.count(_END)
    if starts == ends == 0:
        return None
    if starts != 1 or ends != 1:
        raise ValueError("Malformed or duplicate acg memory management markers")
    begin, end = content.index(_BEGIN), content.index(_END)
    if begin >= end:
        raise ValueError("Malformed acg memory management marker order")
    return begin, end + len(_END)


def _newline_around(content: bytes, span: "tuple[int, int] | None") -> bytes:
    """The line ending of the text the block goes into, never the block's own.

    Taking it from the block kept a CRLF block CRLF forever once a Windows
    machine had written one, inside a file whose other lines are LF.
    """
    outside = content[:span[0]] + content[span[1]:] if span else content
    return b"\r\n" if b"\r\n" in outside else b"\n"


def preserve_memory_block(source: bytes, live: bytes) -> bytes:
    """Use source rules, with the memory block only where the machine has one.

    Whether memory is enabled is this machine's choice, so presence comes
    from live. The words do not: keeping live's copy verbatim meant no
    change to the rules ever reached a machine that already had them, so
    the block is always the current one.
    """
    from .memory_paths import RULES_BLOCK

    source_span, live_span = _block_span(source), _block_span(live)
    block = RULES_BLOCK.strip().encode("utf-8") if live_span else b""
    # 區塊跟著它要放進去的文字換行(source 那一份),檔案才不會混兩種換行
    newline = _newline_around(source, source_span)
    block = block.replace(b"\n", newline)
    if source_span:
        return source[:source_span[0]] + block + source[source_span[1]:]
    if not block:
        return source
    separator = b"" if not source or source.endswith(b"\n") else newline
    return source + separator + block + newline


def gather_memory_block(live: bytes, stored: bytes) -> bytes:
    """What gather writes back: live's rules, with the database's block text.

    The block is acg's own text, never edited by hand. A machine that has
    not applied the latest release yet still carries the previous wording,
    and copying it back reverted the database for every other machine.
    Presence stays this machine's choice; the words come from the
    database, or from this release when the database has none yet.
    """
    from .memory_paths import RULES_BLOCK

    live_span, stored_span = _block_span(live), _block_span(stored)
    if not live_span:
        return live
    if stored_span:
        block = stored[stored_span[0]:stored_span[1]].replace(b"\r\n", b"\n")
    else:
        block = RULES_BLOCK.strip().encode("utf-8")
    block = block.replace(b"\n", _newline_around(live, live_span))
    return live[:live_span[0]] + block + live[live_span[1]:]


def prepare_instruction_blocks(
    stages: Mapping[str, Path], *, category: str = "all"
) -> None:
    """Called after destination preflight, before any backup or live mutation."""
    if not includes(category, "settings"):
        return
    if "agy" in stages:
        from . import memory_paths

        live = memory_paths.rules_target(memory_paths.live_rules_path())
        if live.is_file() or memory_paths.source_rules_path().is_file():
            memory_paths.preflight_agy_rules()
            if memory_paths.live_memory_enabled():
                memory_paths.rules_target(memory_paths.legacy_agy_rules_path())
            # The preview worker has no data repo. Stage the decision alongside settings.
            (stages["agy"] / memory_paths.AGY_RULES_NAME).write_bytes(memory_paths.AGY_RULES.encode())
    for tool, name in (("claude", "CLAUDE.md"), ("codex", "AGENTS.md")):
        if tool not in stages:
            continue
        staged = stages[tool] / name
        live = tool_home(tool) / name
        if tool == "codex":
            live = codex_agents_shared_target(live) or live
        live_bytes = live.read_bytes() if live.is_file() else b""
        _block_span(live_bytes)
        if staged.is_file():
            source = staged.read_bytes()
            merged = preserve_memory_block(source, live_bytes)
            if merged != source:
                staged.write_bytes(merged)
