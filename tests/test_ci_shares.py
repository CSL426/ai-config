"""CI splits the suite over machines: no test file may fall between the shares."""

import importlib.util
import re
from collections import Counter

import pytest
import yaml
from data_repo_helpers import REPO_ROOT

WORKFLOWS = ("python-cli.yml", "standalone-release.yml")


def _script():
    spec = importlib.util.spec_from_file_location("ci_tests", REPO_ROOT / "scripts/ci_tests.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("count", [1, 3])
def test_every_file_is_in_exactly_one_share(count: int) -> None:
    script = _script()
    dealt = Counter(path.name for index in range(1, count + 1) for path in script.share(index, count))
    assert dealt == Counter(path.name for path in (REPO_ROOT / "tests").glob("test_*.py"))


@pytest.mark.parametrize("name", WORKFLOWS)
def test_a_workflow_runs_all_of_its_shares(name: str) -> None:
    jobs = yaml.safe_load((REPO_ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))["jobs"]
    checked = 0
    for job in jobs.values():
        if not any("ci_tests.py" in str(step.get("run")) for step in job.get("steps", [])):
            continue
        checked += 1
        machines: dict[tuple, list[str]] = {}
        for row in job["strategy"]["matrix"].get("include", []):
            machines.setdefault((row["os"], row.get("python-version")), []).append(row.get("share", "1/1"))
        for shares in machines.values():
            total = int(re.fullmatch(r"\d+/(\d+)", shares[0]).group(1))  # type: ignore[union-attr]
            assert sorted(shares) == [f"{index}/{total}" for index in range(1, total + 1)]
    assert checked


def test_a_failing_file_fails_the_share(tmp_path, monkeypatch) -> None:
    script = _script()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_good.py").write_text("def test_a(): pass\n", encoding="utf-8")
    monkeypatch.setattr(script, "ROOT", tmp_path)
    assert script.main() == 0
    (tmp_path / "tests/test_bad.py").write_text("def test_b(): assert 0\n", encoding="utf-8")
    assert script.main() == 1


def test_a_file_that_hangs_is_stopped_and_named(tmp_path, monkeypatch, capsys) -> None:
    script = _script()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_hangs.py").write_text(
        "import time\nprint('got this far', flush=True)\ndef test_a(): time.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(script, "ROOT", tmp_path)
    monkeypatch.setattr(script, "LIMIT_SECONDS", 5)
    assert script.main() == 1
    printed = capsys.readouterr().out
    assert "FAIL" in printed and "test_hangs.py" in printed and "stopped after 5 seconds" in printed
