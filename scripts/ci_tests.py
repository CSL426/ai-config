"""Run the test files side by side, or one share of them.

One process per file, like scripts/check.sh. `pytest tests/` took 26 minutes
on a Windows runner because the files queued behind each other.
Usage: ci_tests.py [share/shares]   (no argument: every file)
"""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 一份比對整個原始碼資料夾,會看到別的測試寫出來的快取;一份掃真的家目錄
ALONE = ("test_windows_apply_skills.py", "test_memory_rekey.py")
NOTHING_COLLECTED = 5
# 比 workflow 的 30 分鐘短:卡住時由這裡停掉,記錄裡才留得下是哪一支、停在哪一行
LIMIT_SECONDS = 15 * 60


def share(index: int, count: int) -> list[Path]:
    """Every file lands in exactly one share; large files are dealt out first."""
    files = sorted((ROOT / "tests").glob("test_*.py"), key=lambda path: (-path.stat().st_size, path.name))
    return files[index - 1::count]


def run(path: Path) -> tuple[Path, int, str, float]:
    started = time.monotonic()
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(path)]
    try:
        done = subprocess.run(
            command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False, timeout=LIMIT_SECONDS,
        )
        code, output = done.returncode, done.stdout
    except subprocess.TimeoutExpired as exc:
        code, output = 1, (exc.stdout or b"") + f"\nstopped after {LIMIT_SECONDS} seconds".encode()
    return path, code, output.decode("utf-8", "replace"), time.monotonic() - started


def report(result: tuple[Path, int, str, float]) -> bool:
    """Say how the file went as soon as it is done; whether it passed."""
    path, code, output, took = result
    passed = code in (0, NOTHING_COLLECTED)
    print(f"{'ok  ' if passed else 'FAIL'} {took:4.0f}s  {path.name}", flush=True)
    if not passed:
        print(f"{output}\n{'=' * 60}", flush=True)
    return passed


def main(argument: str = "1/1") -> int:
    index, count = (int(part) for part in argument.split("/"))
    if not 1 <= index <= count:
        raise SystemExit(f"no such share: {argument}")
    files = share(index, count)
    # 有些測試複製整個 ai_config 再比對資料夾:先把快取寫齊,才不會剛好看到別的行程正在寫
    subprocess.run([sys.executable, "-m", "compileall", "-q", "ai_config"], cwd=ROOT, check=False)
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
        waiting = [pool.submit(run, path) for path in files if path.name not in ALONE]
        passed = [report(done.result()) for done in as_completed(waiting)]
    passed += [report(run(path)) for path in files if path.name in ALONE]
    print(f"share {argument}: {len(passed)} files, {passed.count(False)} failed")
    return 0 if passed and all(passed) else 1


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
