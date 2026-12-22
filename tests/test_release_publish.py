"""Releasing without a macOS machine: publish the rest, retry, never hide a real failure."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime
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
SHA = "a" * 40
# GitHub 真實的註記:2026-12-22 v1.0.190 沒分配到機器;2026-11-10 機型名稱寫錯,其他欄位一模一樣
NO_MACHINE = "The job was not acquired by Runner of type hosted even after multiple attempts"
BAD_RUNNER = "The configuration 'macos-14-arm64-us-default' is not supported"


def job(name: str, conclusion: "str | None" = "success", note: str = "") -> dict:
    never_ran = conclusion == "skipped" or bool(note)
    return {"name": name, "conclusion": conclusion, "steps": [] if never_ran else STEP, "note": note}


REST = [
    job("Test / ubuntu-latest"), job("Test / windows-latest"),
    job("ai-config-linux-x86_64"), job("Publish GitHub Release", None),
]
PASSED = [job("Test / macos-latest"), job("ai-config-macos-arm64"), job("ai-config-macos-x86_64")]
TESTS_STARVED = [job("Test / macos-latest", "cancelled", NO_MACHINE), job("matrix.asset", "skipped")]
BUILD_STARVED = [
    job("Test / macos-latest"), job("ai-config-macos-x86_64"),
    job("ai-config-macos-arm64", "cancelled", NO_MACHINE),
]
NOT_OURS = [
    [job("Test / macos-latest", "failure")],
    [job("Test / macos-latest", "cancelled")],                              # 跑到一半逾時
    [{**job("Test / macos-latest", "cancelled"), "steps": []}],             # 有人手動取消
    [job("Test / macos-latest", "cancelled", BAD_RUNNER)],
    [job("Test / macos-latest"), job("ai-config-macos-arm64", "failure"), job("ai-config-macos-x86_64")],
    [job("Test / macos-latest"), {**job("matrix.asset", "failure"), "steps": []}],   # matrix 沒展開就失敗
]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    state = SimpleNamespace(
        jobs=[], released=None, view_error="release not found", calls=[], dir=tmp_path / "a", tagged=SHA,
        run={"databaseId": 7, "headBranch": "v1", "status": "completed", "conclusion": "failure",
             "attempt": 1, "createdAt": datetime.now(UTC).isoformat()},
    )
    state.dir.mkdir()
    for name in ("ai-config-linux-x86_64.tar.gz", "install.sh"):
        (state.dir / name).write_text("x", encoding="utf-8")

    def gh(*args: str, check: bool = True) -> SimpleNamespace:
        def answer(text: str = "", code: int = 0, error: str = "") -> SimpleNamespace:
            return SimpleNamespace(returncode=code, stdout=text, stderr=error)

        path = next((arg for arg in args if arg.startswith("repos/")), "")
        if "/commits/" in path:
            return answer(state.tagged + "\n")
        if "/jobs?" in path:
            return answer("".join(json.dumps({**row, "id": n}) + "\n" for n, row in enumerate(state.jobs)))
        if path.endswith("/annotations"):
            note = state.jobs[int(path.split("/")[-2])]["note"]
            return answer(json.dumps(note) + "\n" if note else "")
        if args[:2] == ("run", "list"):
            return answer(json.dumps([state.run]))
        if args[:2] == ("release", "view"):
            if state.released is None:
                return answer(code=1, error=state.view_error)
            return answer(json.dumps({"assets": [{"name": name} for name in state.released]}))
        assert args[:2] in {("release", "create"), ("release", "upload"), ("run", "rerun")}
        state.calls.append(list(args))
        return answer()

    monkeypatch.setattr(rp, "gh", gh)
    state.publish = lambda: rp.publish("o/r", "v1", "7", SHA, state.dir)
    return state


def _uploaded(call: list[str]) -> list[str]:
    return [Path(arg).name for arg in call[3:] if Path(arg).name.startswith(("ai-config-", "install"))]


@pytest.mark.parametrize("macos", [PASSED, TESTS_STARVED, BUILD_STARVED])
def test_the_rest_is_published_when_macos_passed_or_only_lacked_a_machine(github, macos: list) -> None:
    github.jobs = REST + macos
    assert github.publish() == 0
    assert [call[:3] for call in github.calls] == [["release", "create", "v1"]]
    assert "--prerelease" in github.calls[0]
    assert "--verify-tag" in github.calls[0]


@pytest.mark.parametrize("macos", [
    *NOT_OURS,
    [],                                              # job 改名後對不上:不能當成沒問題
    [job("Test / macos-latest"), job("ai-config-macos-x86_64")],
    [job("Test / macos-latest"), job("matrix.asset", "skipped")],
])
def test_any_other_macos_outcome_blocks_the_release(github, macos: list) -> None:
    github.jobs = REST + macos
    assert github.publish() == 1
    assert github.calls == []


def test_files_built_from_another_commit_never_join_a_tag(github) -> None:
    github.jobs = REST + PASSED
    github.tagged = "b" * 40
    assert github.publish() == 1
    assert github.calls == []


def test_a_rerun_adds_only_the_missing_files_checksums_first(github) -> None:
    github.jobs = REST + PASSED
    github.released = ["ai-config-linux-x86_64.tar.gz", "install.sh"]
    assert github.publish() == 0
    assert github.calls == []

    for name in ("ai-config-macos-arm64.tar.gz", "ai-config-macos-arm64.tar.gz.sha256"):
        (github.dir / name).write_text("x", encoding="utf-8")
    assert github.publish() == 0
    assert [call[:3] for call in github.calls] == [["release", "upload", "v1"]] * 2
    assert [_uploaded(call) for call in github.calls] == [
        ["ai-config-macos-arm64.tar.gz.sha256"], ["ai-config-macos-arm64.tar.gz"],
    ]
    assert all("--clobber" not in call for call in github.calls)


def test_an_unclear_release_lookup_publishes_nothing(github) -> None:
    github.jobs = REST + PASSED
    github.view_error = "HTTP 502"
    with pytest.raises(SystemExit, match="502"):
        github.publish()
    assert github.calls == []


@pytest.mark.parametrize("macos", [TESTS_STARVED, BUILD_STARVED])
def test_a_run_that_only_lacked_a_machine_is_retried(github, macos: list) -> None:
    github.jobs = REST + macos
    assert rp.retry("o/r") == 0
    assert github.calls == [["run", "rerun", "7", "--repo", "o/r", "--failed"]]


@pytest.mark.parametrize("jobs", [
    *[REST + macos for macos in NOT_OURS],
    [*REST, *TESTS_STARVED, job("Test / windows-latest", "failure")],
    [{**job("Test / ubuntu-latest", "cancelled"), "steps": []}],
    REST + PASSED,
])
def test_a_run_that_failed_or_was_cancelled_by_hand_is_left_alone(github, jobs: list) -> None:
    github.jobs = jobs
    assert rp.retry("o/r") == 0
    assert github.calls == []


@pytest.mark.parametrize("change", [
    {"status": "in_progress", "conclusion": ""}, {"conclusion": "success"},
    {"attempt": rp.MAX_ATTEMPTS}, {"createdAt": "2026-01-01T00:00:00Z"},
])
def test_a_running_finished_or_old_run_is_not_retried(github, change: dict) -> None:
    github.jobs = REST + TESTS_STARVED
    github.run.update(change)
    assert rp.retry("o/r") == 0
    assert github.calls == []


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


def test_a_release_without_macos_asks_for_the_retry_itself() -> None:
    """2026-12-22: the schedule alone ran 6 to 19 hours late, so v1.0.191 waited for its macOS files."""
    jobs = _workflow("standalone-release.yml")["jobs"]
    ask = jobs["ask-for-macos"]
    # 相依於 macOS 的 job:gh run rerun --failed 才會連它一起重跑,接力才不會斷
    assert set(ask["needs"]) == {"release", "test-macos", "build-macos"}
    assert "always()" in ask["if"]
    assert "github.event_name == 'push'" in ask["if"]
    assert "needs.release.result == 'success'" in ask["if"]
    assert ask["permissions"] == {"actions": "write"}
    command = ask["steps"][0]["run"]
    assert "gh workflow run release-retry.yml" in command
    assert "-f after_release=true" in command
    assert "|| echo" in command
    retry = _workflow("release-retry.yml")
    assert retry[True]["workflow_dispatch"]["inputs"]["after_release"]["type"] == "boolean"
    [wait] = [step for step in retry["jobs"]["retry"]["steps"] if "sleep" in step.get("run", "")]
    assert wait["if"] == "inputs.after_release"
    assert not any(ask["name"].startswith(prefix) for prefix in (rp.MACOS_TESTS, *rp.MACOS_BUILDS))


def test_job_names_match_what_the_publisher_looks_for() -> None:
    jobs = _workflow("standalone-release.yml")["jobs"]
    names = [f"Test / {name}" for name in jobs["test-macos"]["strategy"]["matrix"]["os"]]
    names += [row["asset"] for row in jobs["build-macos"]["strategy"]["matrix"]["include"]]
    assert jobs["test-macos"]["name"] == "Test / ${{ matrix.os }}"
    assert jobs["build-macos"]["name"] == "${{ matrix.asset }}"
    assert names[0].startswith(rp.MACOS_TESTS)
    assert set(names[1:]) == rp.MACOS_BUILDS
    assert (WORKFLOWS / rp.WORKFLOW).is_file()


@pytest.mark.skipif(
    sys.platform != "linux" or not (shutil.which("bash") and shutil.which("jq")),
    reason="the maintenance script runs on Linux only (GNU date and sort)",
)
def test_a_release_without_its_macos_files_is_not_promoted(tmp_path: Path) -> None:
    script = _workflow("release-maintenance.yml")["jobs"]["maintain"]["steps"][0]["run"]
    old, now = "2026-01-01T00:00:00Z", datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def macos(at: str) -> list[dict]:
        return [
            {"name": f"ai-config-macos-{arch}.tar.gz{end}", "updated_at": at}
            for arch in ("arm64", "x86_64") for end in ("", ".sha256")
        ]

    def release(tag: str, assets: list, prerelease: bool = True) -> dict:
        return {"tag_name": tag, "draft": False, "prerelease": prerelease, "published_at": old, "assets": assets}

    releases = [
        release("v1.0.6", []),
        release("v1.0.5", [row for row in macos(old) if not row["name"].endswith(".sha256")]),
        release("v1.0.4", macos(old)[:2]),
        release("v1.0.3", macos(now)),   # 檔案今天才補上:觀察期重新算
        release("v1.0.2", macos(old)),
        release("v1.0.1", [], prerelease=False),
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
