"""Run the test files side by side, or one share of them.

One process per file, like scripts/check.sh. `pytest tests/` took 26 minutes
on a Windows runner because the files queued behind each other.
A long file runs in parts beside each other too, or the whole suite waits for it.
Usage: ci_tests.py [share/shares | test file ...]   (no argument: every file)
ACG_CHECK_JOBS limits how many run at once (default: one per core, at most 16).
"""

import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NOTHING_COLLECTED = 5
# 比 workflow 的 30 分鐘短:卡住時由這裡停掉,記錄裡才留得下是哪一支、停在哪一行
LIMIT_SECONDS = 15 * 60
# 每這麼多位元組拆一份;檔案大小只是粗估時間,夠用
PART_BYTES = 25_000
# 核心少的時候大家都在排 CPU,拆開只是多付啟動的時間(4 核實測慢 14 秒)
PARTS_NEED_JOBS = 8

Unit = tuple[Path, str]


def units(split: bool = True) -> list[Unit]:
    """(file, part) for everything there is to run, the largest pieces first."""
    found = []
    for path in (ROOT / "tests").glob("test_*.py"):
        size = path.stat().st_size
        parts = 1 + size // PART_BYTES if split else 1
        found += [(-size // parts, path.name, path, f"{index}/{parts}") for index in range(1, parts + 1)]
    return [(path, part) for _size, _name, path, part in sorted(found)]


def jobs() -> int:
    return int(os.environ.get("ACG_CHECK_JOBS") or min(os.cpu_count() or 2, 16))


def share(index: int, count: int) -> list[Unit]:
    """Every part of every file lands in exactly one share; a long file is spread over the machines."""
    return units(split=count > 1 or jobs() >= PARTS_NEED_JOBS)[index - 1::count]


def run(unit: Unit) -> tuple[Unit, int, str, float]:
    started = time.monotonic()
    path, part = unit
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(path)]
    try:
        done = subprocess.run(
            command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False, timeout=LIMIT_SECONDS,
            # 快取在 main() 已經寫齊:大家只讀,比對整個資料夾的測試就不會看到別人正在寫
            env={**os.environ, "ACG_TEST_PART": part, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        code, output = done.returncode, done.stdout
    except subprocess.TimeoutExpired as exc:
        code, output = 1, (exc.stdout or b"") + f"\nstopped after {LIMIT_SECONDS} seconds".encode()
    return unit, code, output.decode("utf-8", "replace"), time.monotonic() - started


def report(result: tuple[Unit, int, str, float]) -> bool:
    """Say how the file went as soon as it is done; whether it passed."""
    (path, part), code, output, took = result
    passed = code in (0, NOTHING_COLLECTED)
    print(f"{'ok  ' if passed else 'FAIL'} {took:4.0f}s  {path.name} {part}", flush=True)
    if not passed:
        print(f"{output}\n{'=' * 60}", flush=True)
    return passed


def choose(arguments: "tuple[str, ...]") -> list[Unit]:
    if arguments and arguments[0].endswith(".py"):
        wanted = {(ROOT / name).resolve() for name in arguments}
        if missing := [path.name for path in wanted if not path.is_file()]:
            raise SystemExit(f"no such test file: {', '.join(missing)}")
        return [unit for unit in units() if unit[0].resolve() in wanted]
    index, count = (int(part) for part in (arguments or ("1/1",))[0].split("/"))
    if not 1 <= index <= count:
        raise SystemExit(f"no such share: {arguments[0]}")
    return share(index, count)


def main(*arguments: str) -> int:
    chosen = choose(arguments)
    # 有些測試複製整個 ai_config 再比對資料夾:先把快取寫齊,才不會剛好看到別的行程正在寫
    subprocess.run([sys.executable, "-m", "compileall", "-q", "ai_config"], cwd=ROOT, check=False)
    passed: list[bool] = []
    tests = 0
    with ThreadPoolExecutor(max_workers=jobs()) as pool:
        waiting = [pool.submit(run, unit) for unit in chosen]
        for done in as_completed(waiting):
            passed.append(report(done.result()))
            tests += sum(int(number) for number in re.findall(r"(\d+) passed", done.result()[2][-300:]))
    files = len({path for path, _part in chosen})
    print(f"{len(passed)} parts of {files} test files, {passed.count(False)} failed, {tests} tests passed")
    return 0 if passed and all(passed) else 1


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
