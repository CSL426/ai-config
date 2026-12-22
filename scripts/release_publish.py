"""Publish a release from CI without waiting for macOS runners, and retry the wait.

GitHub sometimes has no macOS arm64 machine to give: after 15 minutes such a
job ends as "cancelled" without having run a single step. That says nothing
about the code, so Linux and Windows are published without it and the macOS
files are added to the same release once a retry gets a machine.

A job cancelled by a person, or refused for a wrong runner name, looks the
same in every field but the annotation GitHub attaches. Only that annotation
counts here; anything else that did not pass still blocks the release.
"""

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

NO_MACHINE = "was not acquired by Runner"
MACOS_TESTS = "Test / macos"
MACOS_BUILDS = frozenset({"ai-config-macos-arm64", "ai-config-macos-x86_64"})
WORKFLOW = "standalone-release.yml"
RETRY_FOR = timedelta(days=3)
MAX_ATTEMPTS = 60


def gh(*args: str, check: bool = True) -> "subprocess.CompletedProcess[str]":
    done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", check=False)
    if check and done.returncode != 0:
        raise SystemExit(f"gh {' '.join(args[:3])}: {done.stderr.strip()}")
    return done


def _lines(*args: str) -> list:
    return [json.loads(line) for line in gh("api", "--paginate", *args).stdout.splitlines() if line]


def unsuccessful(repo: str, run_id: str) -> "tuple[list[str], list[str], set[str]]":
    """(names that only lacked a machine, names that failed otherwise, every job name)."""
    jobs = _lines(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100", "--jq", ".jobs[]")
    starved, failed = [], []
    for job in jobs:
        # 還沒有結論的是發佈這個 job 自己
        if job["conclusion"] in (None, "success", "skipped"):
            continue
        lacked = job["conclusion"] == "cancelled" and not job.get("steps") and any(
            NO_MACHINE in str(message)
            for message in _lines(f"repos/{repo}/check-runs/{job['id']}/annotations", "--jq", ".[].message|tojson")
        )
        (starved if lacked else failed).append(job["name"])
    return starved, failed, {job["name"] for job in jobs}


def _refusal(repo: str, tag: str, run_id: str, commit: str) -> str:
    """Why this run must not publish; '' when it may."""
    tagged = gh("api", f"repos/{repo}/commits/{tag}", "--jq", ".sha").stdout.strip()
    if tagged != commit:
        # 手動觸發時建的是所選分支,不是 tag:混進別的 commit 建出來的檔案就對不上版本
        return f"this run built {commit}, but {tag} is {tagged}; run the workflow from the tag"
    starved, failed, names = unsuccessful(repo, run_id)
    if failed:
        return f"these did not pass: {', '.join(failed)}"
    if not any(name.startswith(MACOS_TESTS) for name in names):
        return "found no macOS test job in this run"
    if not starved and (missing := MACOS_BUILDS - names):
        return f"macOS builds are missing without a reason: {', '.join(sorted(missing))}"
    return ""


def publish(repo: str, tag: str, run_id: str, commit: str, assets: Path) -> int:
    refusal = _refusal(repo, tag, run_id, commit)
    if refusal:
        print(f"::error::not publishing: {refusal}")
        return 1
    files = sorted(path for path in assets.iterdir() if path.is_file())
    existing = gh("release", "view", tag, "--repo", repo, "--json", "assets", check=False)
    if existing.returncode == 0:
        # 重跑只補缺的檔案:已發佈的不覆蓋,有人可能正在下載或已經對過校驗碼
        have = {asset["name"] for asset in json.loads(existing.stdout)["assets"]}
        files = [path for path in files if path.name not in have]
        # 校驗檔先上:看得到執行檔的時候,安裝一定驗得過
        for batch in (
            [path for path in files if path.suffix == ".sha256"],
            [path for path in files if path.suffix != ".sha256"],
        ):
            if batch:
                gh("release", "upload", tag, *map(str, batch), "--repo", repo)
    elif "release not found" in existing.stderr:
        gh(
            "release", "create", tag, *map(str, files), "--repo", repo,
            "--generate-notes", "--verify-tag", "--prerelease",
        )
    else:
        raise SystemExit(f"cannot tell whether {tag} is published: {existing.stderr.strip()}")
    print(f"published {len(files)} file(s) to {tag}")
    if not any(path.name.startswith("ai-config-macos-") for path in assets.iterdir()):
        print("::warning::GitHub had no macOS machine; release-retry.yml adds its files later")
    return 0


def retry(repo: str) -> int:
    """Rerun recent tag builds whose every unsuccessful job only lacked a machine."""
    runs = json.loads(gh(
        "run", "list", "--repo", repo, "--workflow", WORKFLOW, "--event", "push", "--limit", "10",
        "--json", "databaseId,headBranch,status,conclusion,attempt,createdAt",
    ).stdout)
    for run in runs:
        age = datetime.now(UTC) - datetime.fromisoformat(run["createdAt"])
        if (
            run["status"] != "completed" or run["conclusion"] == "success"
            or run["attempt"] >= MAX_ATTEMPTS or age > RETRY_FOR
        ):
            continue
        run_id = str(run["databaseId"])
        starved, failed, _ = unsuccessful(repo, run_id)
        if failed or not starved:
            print(f"{run['headBranch']}: not retrying, {', '.join(failed) or 'nothing lacked a machine'}")
            continue
        gh("run", "rerun", run_id, "--repo", repo, "--failed")
        print(f"{run['headBranch']}: rerunning {', '.join(starved)}")
    return 0


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    publishing = commands.add_parser("publish")
    publishing.add_argument("--run-id", required=True)
    publishing.add_argument("--tag", required=True)
    publishing.add_argument("--commit", required=True)
    publishing.add_argument("--assets", type=Path, required=True)
    commands.add_parser("retry")
    args = parser.parse_args(argv)
    if args.command == "retry":
        return retry(args.repo)
    return publish(args.repo, args.tag, args.run_id, args.commit, args.assets)


if __name__ == "__main__":
    sys.exit(main())
