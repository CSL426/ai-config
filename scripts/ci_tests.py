"""Run the test files side by side, or one share of them.

One process per file, like scripts/check.sh. `pytest tests/` took 26 minutes
on a Windows runner because the files queued behind each other.
Usage: ci_tests.py [share/shares]   (no argument: every file)
"""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 一份比對整個原始碼資料夾,會看到別的測試寫出來的快取;一份掃真的家目錄
ALONE = ("test_windows_apply_skills.py", "test_memory_rekey.py")
NOTHING_COLLECTED = 5


def share(index: int, count: int) -> list[Path]:
    """Every file lands in exactly one share; large files are dealt out first."""
    files = sorted((ROOT / "tests").glob("test_*.py"), key=lambda path: (-path.stat().st_size, path.name))
    return files[index - 1::count]


def run(path: Path) -> tuple[Path, int, str, float]:
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(path)],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", check=False,
    )
    return path, done.returncode, done.stdout, time.monotonic() - started


def main(argument: str = "1/1") -> int:
    index, count = (int(part) for part in argument.split("/"))
    if not 1 <= index <= count:
        raise SystemExit(f"no such share: {argument}")
    files = share(index, count)
    together = [path for path in files if path.name not in ALONE]
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        results = list(pool.map(run, together))
    results += [run(path) for path in files if path.name in ALONE]
    failed = [row for row in results if row[1] not in (0, NOTHING_COLLECTED)]
    for path, _code, output, _took in failed:
        print(f"\n{'=' * 20} {path.name}\n{output}")
    for path, _code, _output, took in sorted(results, key=lambda row: -row[3])[:5]:
        print(f"{took:6.0f}s  {path.name}")
    print(f"share {argument}: {len(results)} files, {len(failed)} failed")
    return 1 if failed or not results else 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
