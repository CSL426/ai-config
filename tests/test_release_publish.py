"""Releasing without a macOS machine: publish the rest, retry, never hide a real failure."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"

_spec = importlib.util.spec_from_file_location("release_publish", ROOT / "scripts/release_publish.py")
assert _spec is not None and _spec.loader is not None
rp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rp)

STEP = [{"name": "Run tests"}]


def job(name: str, conclusion: "str | None" = "success", steps: "list | None" = None) -> dict:
    return {"name": name, "conclusion": conclusion, "steps": STEP if steps is None else steps}


LINUX = [job("Test / ubuntu-latest"), job("ai-config-linux-x86_64"), job("Publish GitHub Release", None)]
PASSED = [job("Test / macos-latest"), job("ai-config-macos-arm64"), job("ai-config-macos-x86_64")]
# 沒分配到機器時 GitHub 回的樣子(2026-12-22 v1.0.190):cancelled、一步都沒有;後面的 job 沒展開 matrix
NO_MACHINE = [job("Test / macos-latest", "cancelled", []), job("${{ matrix.asset }}", "skipped", [])]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    state = SimpleNamespace(jobs=[], released=None, view_error="release not found", calls=[], dir=tmp_path / "a")
    state.dir.mkdir()
    for name in ("ai-config-linux-x86_64.tar.gz", "install.sh"):
        (state.dir / name).write_text("x", encoding="utf-8")

    def gh(*args: str, check: bool = True) -> SimpleNamespace:
        if args[0] == "api":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"jobs": state.jobs}), stderr="")
        if args[:2] == ("release", "view"):
            if state.released is None:
                return SimpleNamespace(returncode=1, stdout="", stderr=state.view_error)
            shown = {"assets": [{"name": name} for name in state.released]}
            return SimpleNamespace(returncode=0, stdout=json.dumps(shown), stderr="")
        state.calls.append(list(args))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(rp, "gh", gh)
    state.publish = lambda: rp.publish("o/r", "v1", "7", state.dir)
    return state


def _uploaded(call: list[str]) -> list[str]:
    return [Path(arg).name for arg in call[3:] if Path(arg).name.startswith(("ai-config-", "install"))]


@pytest.mark.parametrize("macos", [
    PASSED, NO_MACHINE,
    [job("Test / macos-latest"), job("ai-config-macos-x86_64"), job("ai-config-macos-arm64", "cancelled", [])],
])
def test_the_rest_is_published_when_macos_passed_or_never_started(github, macos: list) -> None:
    github.jobs = LINUX + macos
    assert github.publish() == 0
    assert [call[:3] for call in github.calls] == [["release", "create", "v1"]]
    assert "--prerelease" in github.calls[0]
    assert "--verify-tag" in github.calls[0]


@pytest.mark.parametrize("macos", [
    [job("Test / macos-latest", "failure")],
    [job("Test / macos-latest", "cancelled")],      # 跑到一半逾時
    [job("Test / macos-latest", "timed_out")],
    [job("Test / macos-latest"), job("ai-config-macos-arm64", "failure"), job("ai-config-macos-x86_64")],
    [],                                             # job 改名後對不上:不能當成沒問題
])
def test_a_macos_job_that_ran_and_did_not_pass_blocks_the_release(github, macos: list) -> None:
    github.jobs = LINUX + macos
    assert github.publish() == 1
    assert github.calls == []


def test_a_rerun_adds_only_the_missing_files(github) -> None:
    github.jobs = LINUX + PASSED
    github.released = ["ai-config-linux-x86_64.tar.gz", "install.sh"]
    assert github.publish() == 0
    assert github.calls == []

    (github.dir / "ai-config-macos-arm64.tar.gz").write_text("x", encoding="utf-8")
    assert github.publish() == 0
    assert github.calls[0][:3] == ["release", "upload", "v1"]
    assert _uploaded(github.calls[0]) == ["ai-config-macos-arm64.tar.gz"]
    assert "--clobber" not in github.calls[0]


def test_an_unclear_release_lookup_publishes_nothing(github) -> None:
    github.jobs = LINUX + PASSED
    github.view_error = "HTTP 502"
    with pytest.raises(SystemExit, match="502"):
        github.publish()
    assert github.calls == []


@pytest.mark.parametrize(("jobs", "reruns"), [
    (LINUX + NO_MACHINE, 1),
    (LINUX + PASSED, 0),
    ([*LINUX, *NO_MACHINE, job("Test / windows-latest", "failure")], 0),
    ([*LINUX, job("Test / macos-latest", "failure")], 0),
])
def test_only_a_run_that_lacked_a_machine_is_retried(github, jobs: list, reruns: int) -> None:
    github.jobs = jobs
    assert rp.retry("o/r", "7") == 0
    assert github.calls == [["run", "rerun", "7", "--repo", "o/r", "--failed"]] * reruns


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def test_linux_and_windows_do_not_wait_behind_macos() -> None:
    jobs = _workflow("standalone-release.yml")["jobs"]
    systems = {
        name: [*matrix.get("os", []), *(row["os"] for row in matrix.get("include", []))]
        for name in ("test", "build", "test-macos", "build-macos")
        for matrix in [jobs[name]["strategy"]["matrix"]]
    }
    assert not any(os_.startswith("macos") for os_ in systems["test"] + systems["build"])
    assert all(os_.startswith("macos") for os_ in systems["test-macos"] + systems["build-macos"])
    assert jobs["build"]["needs"] == "test"
    assert jobs["build-macos"]["needs"] == "test-macos"
    # 兩條線跑同一份步驟,不會改了一邊漏一邊
    assert jobs["test"]["steps"] == jobs["test-macos"]["steps"]
    assert jobs["build"]["steps"] == jobs["build-macos"]["steps"]


def test_the_release_job_runs_without_macos_but_not_without_the_others() -> None:
    release = _workflow("standalone-release.yml")["jobs"]["release"]
    assert set(release["needs"]) == {"test", "build", "test-macos", "build-macos"}
    assert "always()" in release["if"]
    assert "needs.test.result == 'success' && needs.build.result == 'success'" in release["if"]
    assert "macos" not in release["if"]


def test_job_names_match_what_the_publisher_looks_for() -> None:
    jobs = _workflow("standalone-release.yml")["jobs"]
    names = [f"Test / {name}" for name in jobs["test-macos"]["strategy"]["matrix"]["os"]]
    names += [row["asset"] for row in jobs["build-macos"]["strategy"]["matrix"]["include"]]
    assert jobs["test-macos"]["name"] == "Test / ${{ matrix.os }}"
    assert jobs["build-macos"]["name"] == "${{ matrix.asset }}"
    assert all(name.startswith(rp.MACOS_JOBS) for name in names)
    assert _workflow("release-retry.yml")[True]["workflow_run"]["workflows"] == [
        _workflow("standalone-release.yml")["name"]
    ]


@pytest.mark.skipif(
    sys.platform != "linux" or not (shutil.which("bash") and shutil.which("jq")),
    reason="the maintenance script runs on Linux only (GNU date and sort)",
)
def test_a_release_without_its_macos_files_is_not_promoted(tmp_path: Path) -> None:
    script = _workflow("release-maintenance.yml")["jobs"]["maintain"]["steps"][0]["run"]
    macos = [{"name": f"ai-config-macos-{arch}.tar.gz{end}"} for arch in ("arm64", "x86_64") for end in ("", ".sha256")]
    old = "2026-01-01T00:00:00Z"
    releases = [
        {"tag_name": "v1.0.3", "draft": False, "prerelease": True, "published_at": old, "assets": macos[:2]},
        {"tag_name": "v1.0.2", "draft": False, "prerelease": True, "published_at": old, "assets": macos},
        {"tag_name": "v1.0.1", "draft": False, "prerelease": False, "published_at": old, "assets": macos},
    ]
    (tmp_path / "releases.json").write_text(json.dumps(releases), encoding="utf-8")
    fake = tmp_path / "gh"
    fake.write_text(
        '#!/bin/bash\n'
        'if [ "$1" = api ]; then\n'
        '  case "$2" in */latest) echo v1.0.1;; *) for a in "$@"; do last=$a; done; '
        f'jq -r "$last" {tmp_path}/releases.json;; esac\n'
        f'else echo "$@" >> {tmp_path}/calls; fi\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
           "GITHUB_REPOSITORY": "o/r", "PROMOTE_AFTER_DAYS": "7", "KEEP": "20"}
    subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True, timeout=30)
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert re.findall(r"release edit (\S+)", calls) == ["v1.0.2"]
