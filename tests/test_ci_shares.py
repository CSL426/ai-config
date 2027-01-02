"""CI splits the suite over machines: no test file may fall between the shares."""

import importlib.util
import os
import re
import subprocess
import sys
from collections import Counter

import pytest
import yaml
from data_repo_helpers import REPO_ROOT

SYSTEMS = ("ubuntu-latest", "windows-latest", "macos-latest")
WORKFLOWS = {
    "python-cli.yml": {(system, version) for system in SYSTEMS for version in ("3.11", "3.12")},
    "standalone-release.yml": {(system, None) for system in SYSTEMS},
}


def _script():
    spec = importlib.util.spec_from_file_location("ci_tests", REPO_ROOT / "scripts/ci_tests.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("cores", ["4", "16"])
@pytest.mark.parametrize("count", [1, 3])
def test_every_part_of_every_file_is_in_exactly_one_share(count: int, cores: str, monkeypatch) -> None:
    script = _script()
    monkeypatch.setenv("ACG_CHECK_JOBS", cores)
    dealt = Counter((path.name, part) for index in range(1, count + 1) for path, part in script.share(index, count))
    assert set(dealt.values()) == {1}
    parts: dict[str, list[str]] = {}
    for name, part in dealt:
        parts.setdefault(name, []).append(part)
    assert set(parts) == {path.name for path in (REPO_ROOT / "tests").glob("test_*.py")}
    for name, found in parts.items():
        assert sorted(found) == sorted(f"{index}/{len(found)}" for index in range(1, len(found) + 1)), name


def test_the_parts_of_a_file_run_every_test_once(tmp_path) -> None:
    body = "import pytest\n@pytest.mark.parametrize('n', range(7))\ndef test_a(n): pass\n"
    (tmp_path / "test_parts.py").write_text(body, encoding="utf-8")
    (tmp_path / "conftest.py").write_bytes((REPO_ROOT / "tests/conftest.py").read_bytes())
    ran: list[str] = []
    for part in ("1/3", "2/3", "3/3"):
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider", "test_parts.py"], cwd=tmp_path,
            env={**os.environ, "ACG_TEST_PART": part, "PYTHONPATH": str(REPO_ROOT)},
            capture_output=True, encoding="utf-8", errors="replace", check=True,
        )
        ran += re.findall(r"test_a\[\d\]", done.stdout)
    assert sorted(ran) == [f"test_a[{n}]" for n in range(7)]


@pytest.mark.parametrize("name", WORKFLOWS)
def test_a_workflow_runs_all_of_its_shares(name: str) -> None:
    jobs = yaml.safe_load((REPO_ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))["jobs"]
    seen = set()
    for job in jobs.values():
        if not any("ci_tests.py" in str(step.get("run")) for step in job.get("steps", [])):
            continue
        matrix = job["strategy"]["matrix"]
        versions = matrix.get("python-version", [None])
        seen |= {(system, version) for system in matrix.get("os", []) for version in versions}
        machines: dict[tuple, list[str]] = {}
        for row in matrix.get("include", []):
            machines.setdefault((row["os"], row.get("python-version")), []).append(row.get("share", "1/1"))
        seen |= set(machines)
        for shares in machines.values():
            total = int(re.fullmatch(r"\d+/(\d+)", shares[0]).group(1))  # type: ignore[union-attr]
            assert sorted(shares) == [f"{index}/{total}" for index in range(1, total + 1)]
    assert seen == WORKFLOWS[name]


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


def test_named_files_run_alone_and_a_wrong_name_is_not_a_pass() -> None:
    script = _script()
    assert {path.name for path, _part in script.choose(("tests/test_version.py",))} == {"test_version.py"}
    with pytest.raises(SystemExit, match="no_such"):
        script.choose(("tests/test_no_such.py",))
