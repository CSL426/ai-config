"""Ctrl+C at any prompt cancels cleanly instead of re-asking or crashing."""

import builtins

import pytest

from ai_config import console, push_review
from ai_config.commands import maintenance, setup


def _interrupt_on_input(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def interrupt(prompt: str = "") -> str:
        seen.append(prompt)
        raise KeyboardInterrupt

    monkeypatch.setattr(builtins, "input", interrupt)
    return seen


def _eof_on_input(monkeypatch: pytest.MonkeyPatch) -> None:
    def eof(prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr(builtins, "input", eof)


def test_ask_returns_none_on_double_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _interrupt_on_input(monkeypatch)
    assert console.ask("pick? ") is None
    # 第一次是提醒,第二次才真的取消
    assert seen == ["pick? ", "pick? "]


def test_single_interrupt_re_reads_the_prompt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = [KeyboardInterrupt, "yes"]

    def once_then_answer(prompt: str = "") -> str:
        value = answers.pop(0)
        if value is KeyboardInterrupt:
            raise KeyboardInterrupt
        return str(value)

    monkeypatch.setattr(builtins, "input", once_then_answer)

    assert console.ask("continue? ") == "yes"
    assert "再按一次" in capsys.readouterr().err


def test_interrupts_outside_the_window_do_not_accumulate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([1000.0, 1100.0, 1200.0])
    seen: list[str] = []
    answers = [KeyboardInterrupt, KeyboardInterrupt, "ok"]

    def spaced(prompt: str = "") -> str:
        seen.append(prompt)
        value = answers.pop(0)
        if value is KeyboardInterrupt:
            raise KeyboardInterrupt
        return str(value)

    monkeypatch.setattr(builtins, "input", spaced)
    monkeypatch.setattr(console.time, "monotonic", lambda: next(clock))

    # 兩次相隔很久的誤觸各自獨立,不該合併成一次取消
    assert console.ask("continue? ") == "ok"
    assert len(seen) == 3


def test_ask_returns_none_on_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    _eof_on_input(monkeypatch)
    assert console.ask("pick? ") is None


def test_confirm_declines_on_double_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _interrupt_on_input(monkeypatch)
    assert console.confirm("sure? [y/N] ") is False


@pytest.mark.parametrize("answer", ["y", "Y", "yes", " yes "])
def test_confirm_accepts_yes(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    monkeypatch.setattr(builtins, "input", lambda prompt="": answer)
    assert console.confirm("sure? [y/N] ") is True


@pytest.mark.parametrize("answer", ["", "n", "N", "no", "maybe"])
def test_confirm_rejects_anything_else(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    monkeypatch.setattr(builtins, "input", lambda prompt="": answer)
    assert console.confirm("sure? [y/N] ") is False


def test_push_confirmation_stops_after_double_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _interrupt_on_input(monkeypatch)
    assert push_review._review_and_confirm_push("pending", "diff", "message") is False
    assert len(seen) == 2


def test_reset_cancels_on_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _interrupt_on_input(monkeypatch)

    def unexpected(*args: object, **kwargs: object) -> None:
        raise AssertionError("reset must not touch the filesystem when cancelled")

    monkeypatch.setattr(maintenance, "reset_tool", unexpected, raising=False)

    assert maintenance.do_reset() is False
    assert len(seen) == 2


def test_setup_prompt_raises_cancelled_on_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _interrupt_on_input(monkeypatch)
    with pytest.raises(setup.SetupCancelled):
        setup._prompt("Data repository directory", "/tmp/x")


def test_setup_prompt_keeps_default_on_empty_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(builtins, "input", lambda prompt="": "")
    assert setup._prompt("Directory", "/tmp/default") == "/tmp/default"


def test_interactive_setup_exits_quietly_on_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _interrupt_on_input(monkeypatch)
    monkeypatch.setattr(setup.sys.stdin, "isatty", lambda: True, raising=False)

    assert setup.run_setup([]) == 130
    # 兩次中斷取消掉第一個提示後,不會再往下追問 provider 或 URL
    assert len(seen) == 2


def test_no_one_can_press_enter_without_a_terminal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """排程給的 stdin 讀不到東西也不拋 EOFError,input() 會永遠等下去。"""
    import io

    from ai_config import cli

    class Unreadable(io.StringIO):
        def isatty(self) -> bool:
            return False

        def readline(self, *args: object) -> str:
            raise AssertionError("沒有人可以回答時不該去讀 stdin")

    monkeypatch.setattr(cli.sys, "stdin", Unreadable())

    cli._pause_before_closing()

    assert capsys.readouterr().err == ""


def test_a_real_terminal_still_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    from ai_config import cli

    class Interactive(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(cli.sys, "stdin", Interactive())
    # 假的 stdin 沒有主控台 handle;Windows 上那一關另外判斷
    monkeypatch.setattr(cli, "_windows_console", lambda stream: True)
    asked = []
    monkeypatch.setattr("builtins.input", lambda *a: asked.append(1) or "")

    cli._pause_before_closing()

    assert asked == [1]


def test_a_confirmation_nobody_can_answer_says_how_to_skip_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two Windows agents saw only "Cancelled" from memory push: no terminal to answer y."""
    _eof_on_input(monkeypatch)
    monkeypatch.setattr(console.sys.stdin, "isatty", lambda: False, raising=False)

    assert console.confirm("Commit and push these changes? [y/N] ", force_hint=True) is False
    assert "--yes" in capsys.readouterr().out


@pytest.mark.parametrize("forceable", [True, False])
def test_only_a_push_confirmation_suggests_force(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], forceable: bool
) -> None:
    """An agent follows the hint: skill remove must not be told to add --force."""
    _eof_on_input(monkeypatch)
    monkeypatch.setattr(console.sys.stdin, "isatty", lambda: False, raising=False)

    assert console.confirm("Remove these skill copies permanently? [y/N] ", forceable=forceable) is False
    out = capsys.readouterr().out
    assert "--force" not in out and "沒有終端機" in out and "--yes" not in out
