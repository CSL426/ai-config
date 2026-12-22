"""Publish a release from CI without waiting for macOS runners, and retry the wait.

GitHub sometimes has no macOS arm64 machine to give: after 15 minutes such a
job ends as "cancelled" without having run a single step. That says nothing
about the code, so Linux and Windows are published without it and the macOS
files are added to the same release once a retry gets a machine. A macOS job
that did run and did not succeed still blocks the release.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

MACOS_JOBS = ("Test / macos", "ai-config-macos-")


def gh(*args: str, check: bool = True) -> "subprocess.CompletedProcess[str]":
    done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", check=False)
    if check and done.returncode != 0:
        raise SystemExit(f"gh {' '.join(args[:3])}: {done.stderr.strip()}")
    return done


def run_jobs(repo: str, run_id: str) -> list[dict]:
    return json.loads(gh("api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100").stdout)["jobs"]


def never_started(job: dict) -> bool:
    return job.get("conclusion") == "cancelled" and not job.get("steps")


def unsuccessful(jobs: list[dict]) -> list[dict]:
    """Finished jobs that neither passed nor were skipped behind another one."""
    return [job for job in jobs if job.get("conclusion") not in (None, "success", "skipped")]


def publish(repo: str, tag: str, run_id: str, assets: Path) -> int:
    macos = [job for job in run_jobs(repo, run_id) if job["name"].startswith(MACOS_JOBS)]
    if not macos:
        print("::error::no macOS job in this run; not publishing")
        return 1
    broken = [job["name"] for job in unsuccessful(macos) if not never_started(job)]
    if broken:
        print(f"::error::macOS ran and did not pass, not publishing: {', '.join(broken)}")
        return 1
    files = sorted(path for path in assets.iterdir() if path.is_file())
    existing = gh("release", "view", tag, "--repo", repo, "--json", "assets", check=False)
    if existing.returncode == 0:
        # 重跑只補缺的檔案:已發佈的不覆蓋,有人可能正在下載或已經對過校驗碼
        have = {asset["name"] for asset in json.loads(existing.stdout)["assets"]}
        files = [path for path in files if path.name not in have]
        if files:
            gh("release", "upload", tag, *map(str, files), "--repo", repo)
    elif "release not found" in existing.stderr:
        gh(
            "release", "create", tag, *map(str, files), "--repo", repo,
            "--generate-notes", "--verify-tag", "--prerelease",
        )
    else:
        raise SystemExit(f"cannot tell whether {tag} is published: {existing.stderr.strip()}")
    print(f"published {len(files)} file(s) to {tag}")
    waiting = [job["name"] for job in macos if never_started(job)]
    if waiting:
        print(f"::warning::no macOS machine yet, its files follow later: {', '.join(waiting)}")
    return 0


def retry(repo: str, run_id: str) -> int:
    """Rerun only a run whose every unsuccessful job never got a machine."""
    failed = unsuccessful(run_jobs(repo, run_id))
    ran = [job["name"] for job in failed if not never_started(job)]
    if ran or not failed:
        print(f"not retrying: {', '.join(ran) or 'nothing is missing'}")
        return 0
    gh("run", "rerun", run_id, "--repo", repo, "--failed")
    print(f"rerunning: {', '.join(job['name'] for job in failed)}")
    return 0


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-id", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    publishing = commands.add_parser("publish")
    publishing.add_argument("--tag", required=True)
    publishing.add_argument("--assets", type=Path, required=True)
    commands.add_parser("retry")
    args = parser.parse_args(argv)
    if args.command == "retry":
        return retry(args.repo, args.run_id)
    return publish(args.repo, args.tag, args.run_id, args.assets)


if __name__ == "__main__":
    sys.exit(main())
