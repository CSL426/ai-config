"""What the agent-facing docs say about pane lifecycle matches what the code does."""

import re

from data_repo_helpers import REPO_ROOT

from ai_config.guide import render_guide


def _skill(name: str) -> str:
    return (REPO_ROOT / "plugin" / "skills" / name / "SKILL.md").read_text(encoding="utf-8")


def _usage(capsys) -> str:
    from ai_config.__main__ import usage

    usage()
    return capsys.readouterr().out


def test_handoff_skill_says_rename_reaches_codex_too() -> None:
    # session_naming.rename_now 對 Claude 與 Codex 都會打 /rename
    text = _skill("handoff")
    assert "限 Claude Code" not in text
    line = next(line for line in text.splitlines() if "/rename" in line and "herdr" in line)
    assert "Codex" in line


def test_msg_fallback_reaches_guide_and_help(capsys) -> None:
    """An unlisted agent is reached through herdr, opening Remote Control if needed."""
    guide = render_guide()
    help_text = _usage(capsys)
    for name, text in {"guide": guide, "--help": help_text}.items():
        # agents rc 那段本來就提到 /remote-control;要看的是「替對方開」這個做法
        assert 'agents send <pane> "/remote-control"' in text, name
        assert "msg list" in text, name


def test_pickup_and_handoff_carry_the_manual_pane_driving_caveats() -> None:
    for name in ("handoff", "pickup"):
        text = _skill(name)
        assert "claude --resume" in text, name
        assert "MSYS_NO_PATHCONV=1" in text, name
        assert re.search(r"--timeout.*--wait", text), name
        assert "交接檔" in text and "/clear" in text, name
