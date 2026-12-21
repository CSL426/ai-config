"""Stop labelled experiment containers before the machine runs out of memory.

Every project used to carry its own copy of this loop, matching containers by a
name prefix. A prefix that was too wide stopped another project's containers
(2026-12-08) and a project that forgot to write one was never watched. Here the
contract is a docker label: a container with `acg.memguard` is watched, and
nothing without it is ever touched, production services included.

`acg.memguard.min-gib=<n>` on a container raises the point at which it is
stopped (earlier, while more memory is still free); it can never lower it below
the machine's own threshold.

The heartbeat file is a contract other tools read (a PreToolUse rule checks it
before a heavy job starts), so its keys stay as they are: `ts` (epoch seconds),
`avail_kib`, `threshold_kib`, `mode` (`dry-run` or `live`), `targets` (names of
the watched containers), `docker` (`ok` or why not), `notice`, `last_action`,
plus `interval`, `pid` and `problems`. It is fresh while `ts` is younger than
three intervals.

Settings, heartbeat and log stay on this machine: the right threshold depends on
what else runs here, and syncing one machine's answer would overwrite another's.
"""

import json
import math
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .paths import HOME
from .subproc import UTF8

LABEL = "acg.memguard"
THRESHOLD_LABEL = "acg.memguard.min-gib"
GIB_KIB = 1024 * 1024
# 百分比算出來太小的小機器也要留這麼多,否則門檻低到來不及停
MIN_PCT_THRESHOLD_GIB = 2.0
DEFAULT_PCT = 12.0
DEFAULT_INTERVAL = 5
DEFAULT_CONSECUTIVE = 2
COOLDOWN_SECONDS = 30
STOP_TIMEOUT = 10
NOTICE_INTERVAL = 300
NOTICE_TOP = 5
LOG_LIMIT = 1_000_000
STALE_AFTER_INTERVALS = 3
MAX_INTERVAL = 600
MAX_CONSECUTIVE = 60
UNIT_NAME = "acg-memguard"

# cgroup v1 是 /docker/<id>,v2 是 docker-<id>.scope
_CONTAINER_ID = re.compile(r"docker[-/]([0-9a-f]{64})")
_SIZE = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*([A-Za-z]*)\s*$")
_UNITS = {
    "": 1 / 1024, "b": 1 / 1024,
    "kb": 1000 / 1024, "kib": 1.0,
    "mb": 1000**2 / 1024, "mib": 1024.0,
    "gb": 1000**3 / 1024, "gib": 1024.0**2,
    "tb": 1000**4 / 1024, "tib": 1024.0**3,
}


class DockerError(Exception):
    """docker is missing, unreachable or too slow; the next tick tries again."""


@dataclass
class Settings:
    threshold_gib: float = 0.0
    threshold_pct: float = DEFAULT_PCT
    interval: int = DEFAULT_INTERVAL
    consecutive: int = DEFAULT_CONSECUTIVE
    live: bool = False
    # 統一記憶體的機器(GB10)上,CUDA 佔的記憶體 docker stats 算不到;獨立顯存的機器不能加
    gpu_memory: bool = False


def _state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(HOME / ".local" / "state")
    return Path(base) / "acg"


def config_path() -> Path:
    return _state_dir() / "memguard.json"


def heartbeat_path() -> Path:
    return _state_dir() / "memguard.heartbeat"


def log_path() -> Path:
    return _state_dir() / "memguard.log"


def validate(settings: Settings) -> list[str]:
    """Why these settings cannot be used; empty when they can."""
    problems = []
    if not _number(settings.threshold_gib) or settings.threshold_gib < 0:
        problems.append("threshold_gib 要是不小於 0 的數字")
    if not _number(settings.threshold_pct) or not 0 < settings.threshold_pct < 100:
        problems.append("threshold_pct 要在 0 到 100 之間")
    if not isinstance(settings.interval, int) or isinstance(settings.interval, bool) \
            or not 1 <= settings.interval <= MAX_INTERVAL:
        problems.append(f"interval 要是 1 到 {MAX_INTERVAL} 的整數秒")
    if not isinstance(settings.consecutive, int) or isinstance(settings.consecutive, bool) \
            or not 1 <= settings.consecutive <= MAX_CONSECUTIVE:
        problems.append(f"consecutive 要是 1 到 {MAX_CONSECUTIVE} 的整數")
    if not isinstance(settings.live, bool):
        problems.append("live 要是 true 或 false")
    if not isinstance(settings.gpu_memory, bool):
        problems.append("gpu_memory 要是 true 或 false")
    return problems


def _number(value: object) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value)
    )


def load() -> "tuple[Settings, list[str]]":
    """This machine's settings, and what is wrong with the file.

    No file is not a problem. A broken one falls back to the defaults with live
    switched off: a service that cannot read its own settings must not be the
    one that decides to stop containers.
    """
    try:
        raw = json.loads(config_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Settings(), []
    except (OSError, ValueError) as exc:
        return Settings(), [f"{config_path()} 讀不了,先用預設值乾跑:{exc}"]
    if not isinstance(raw, dict):
        return Settings(), [f"{config_path()} 不是 JSON 物件,先用預設值乾跑"]
    known = {name: raw[name] for name in Settings.__dataclass_fields__ if name in raw}
    settings = Settings(**known)
    problems = validate(settings)
    if problems:
        return Settings(), [f"{config_path()}:{problem}" for problem in problems] + [
            "先用預設值乾跑"
        ]
    return settings, []


def save(settings: Settings) -> None:
    problems = validate(settings)
    if problems:
        raise ValueError(";".join(problems))
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(settings.__dict__, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )


def parse_meminfo(text: str) -> dict[str, int]:
    values = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        fields = rest.split()
        if fields and fields[0].isdigit():
            values[name.strip()] = int(fields[0])
    return values


def read_meminfo(path: str = "/proc/meminfo") -> "tuple[int, int]":
    """(MemAvailable, MemTotal) in KiB."""
    values = parse_meminfo(Path(path).read_text(encoding="utf-8"))
    return values["MemAvailable"], values["MemTotal"]


def threshold_kib(settings: Settings, total_kib: int) -> int:
    if settings.threshold_gib > 0:
        return int(settings.threshold_gib * GIB_KIB)
    return int(max(total_kib * settings.threshold_pct / 100, MIN_PCT_THRESHOLD_GIB * GIB_KIB))


def parse_size(text: str) -> int:
    """`1.5GiB` or `300MB` as KiB; 0 when it cannot be read."""
    match = _SIZE.match(text)
    factor = _UNITS.get(match[2].lower()) if match else None
    return int(float(match[1]) * factor) if match and factor is not None else 0


@dataclass(frozen=True)
class Row:
    """One watched container as docker lists it."""

    id: str
    name: str
    min_gib: str = ""


@dataclass(frozen=True)
class Target:
    id: str
    name: str
    threshold_kib: int


class Docker(Protocol):
    def labelled(self) -> list[Row]: ...
    def usage(self) -> dict[str, "tuple[str, int]"]: ...
    def names(self) -> dict[str, str]: ...
    def stop(self, container: str) -> None: ...


class DockerCli:
    def _run(self, *args: str, timeout: float = 20) -> str:
        try:
            done = subprocess.run(
                ["docker", *args], capture_output=True, text=True, **UTF8,
                timeout=timeout, check=False,
            )
        except FileNotFoundError as exc:
            raise DockerError("找不到 docker") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DockerError(f"docker {args[0]} 失敗:{exc}") from exc
        if done.returncode != 0:
            raise DockerError(f"docker {args[0]} 失敗:{(done.stderr or '').strip()[:200]}")
        return done.stdout

    def labelled(self) -> list[Row]:
        out = self._run(
            "ps", "--filter", f"label={LABEL}", "--format",
            '{{.ID}}\t{{.Names}}\t{{.Label "' + THRESHOLD_LABEL + '"}}',
        )
        rows = []
        for line in out.splitlines():
            fields = line.split("\t")
            if len(fields) >= 2 and fields[0]:
                rows.append(Row(fields[0], fields[1], fields[2] if len(fields) > 2 else ""))
        return rows

    def usage(self) -> dict[str, "tuple[str, int]"]:
        out = self._run(
            "stats", "--no-stream", "--format", "{{.ID}}\t{{.Name}}\t{{.MemUsage}}", timeout=40,
        )
        usage = {}
        for line in out.splitlines():
            fields = line.split("\t")
            if len(fields) == 3:
                usage[fields[0]] = (fields[1], parse_size(fields[2].split("/")[0]))
        return usage

    def names(self) -> dict[str, str]:
        out = self._run("ps", "--format", "{{.ID}}\t{{.Names}}")
        found = {}
        for line in out.splitlines():
            fields = line.split("\t")
            if len(fields) == 2 and fields[0]:
                found[fields[0]] = fields[1]
        return found

    def stop(self, container: str) -> None:
        self._run("stop", "-t", str(STOP_TIMEOUT), container, timeout=STOP_TIMEOUT + 30)


def read_gpu_memory(
    run: Callable = subprocess.run, proc: str = "/proc",
) -> dict[str, int]:
    """KiB of GPU memory per container (full id), from nvidia-smi and each process's cgroup.

    Anything that cannot be read leaves that process out; no nvidia-smi at all
    gives an empty answer, never an error: the watchdog must not stop watching
    because a driver tool is missing.
    """
    try:
        done = run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, **UTF8, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if done.returncode != 0:
        return {}
    totals: dict[str, int] = {}
    for line in done.stdout.splitlines():
        pid, _, used = line.partition(",")
        pid = pid.strip()
        try:
            kib = int(float(used) * 1024)
        except ValueError:
            continue  # [N/A] 之類
        if not pid.isdigit():
            continue
        try:
            cgroup = Path(proc, pid, "cgroup").read_text(encoding="utf-8")
        except OSError:
            continue
        found = _CONTAINER_ID.search(cgroup)
        if found:
            totals[found[1]] = totals.get(found[1], 0) + kib
    return totals


def add_gpu(
    usage: dict[str, "tuple[str, int]"], gpu: dict[str, int], names: dict[str, str],
) -> dict[str, "tuple[str, int]"]:
    """Add each container's GPU memory to what docker stats measured.

    docker ids are short in `ps` and `stats` and full in a cgroup path, so a full
    id is matched by prefix. A container docker stats did not list is added by name.
    """
    merged = dict(usage)
    for full, kib in gpu.items():
        key = next((short for short in (*merged, *names) if full.startswith(short)), full[:12])
        name, base = merged.get(key, (names.get(key, key), 0))
        merged[key] = (name, base + kib)
    return merged


def effective_threshold(
    label: str, machine_kib: int,
) -> "tuple[int, str]":
    """(threshold in KiB, warning). A label can only make the threshold higher."""
    if not label.strip():
        return machine_kib, ""
    try:
        gib = float(label)
    except ValueError:
        gib = math.nan
    if not math.isfinite(gib) or gib <= 0:
        return machine_kib, f"{THRESHOLD_LABEL}={label!r} 不是正數,忽略"
    return max(machine_kib, int(gib * GIB_KIB)), ""


def order_candidates(
    candidates: list[Target], usage: dict[str, "tuple[str, int]"],
) -> list[Target]:
    """Highest threshold first, then the biggest user: the likeliest cause goes first."""
    return sorted(
        candidates,
        key=lambda t: (-t.threshold_kib, -usage.get(t.id, ("", 0))[1], t.name),
    )


def _fmt(kib: int) -> str:
    return f"{kib / GIB_KIB:.1f} GiB"


@dataclass
class Guard:
    settings: Settings
    docker: Docker
    meminfo: Callable[[], "tuple[int, int]"] = read_meminfo
    clock: Callable[[], float] = time.time
    log: Callable[[str], None] = print
    gpu: Callable[[], dict[str, int]] = read_gpu_memory
    problems: list = field(default_factory=list)
    strikes: int = 0
    cooldown_until: float = 0.0
    last_notice: float = -NOTICE_INTERVAL
    notice: "list | None" = None
    last_action: "dict | None" = None
    _warned: set = field(default_factory=set)

    @property
    def mode(self) -> str:
        return "live" if self.settings.live else "dry-run"

    def sizes(self) -> dict[str, "tuple[str, int]"]:
        """What each container uses; docker stats, plus the GPU's share on unified memory."""
        usage = self.docker.usage()
        if not self.settings.gpu_memory:
            return usage
        try:
            return add_gpu(usage, self.gpu(), self.docker.names())
        except (DockerError, OSError, ValueError):
            return usage

    def targets(self, machine_kib: int) -> list[Target]:
        found = []
        for row in self.docker.labelled():
            kib, warning = effective_threshold(row.min_gib, machine_kib)
            if warning and (row.id, warning) not in self._warned:
                self._warned.add((row.id, warning))
                self.log(f"{row.name}:{warning}")
            found.append(Target(row.id, row.name, kib))
        return found

    def plan(self, avail_kib: int, targets: list[Target]) -> list[Target]:
        """Who would be stopped, in order, at this much free memory."""
        candidates = [t for t in targets if t.threshold_kib > avail_kib]
        if not candidates:
            return []
        try:
            usage = self.sizes()
        except DockerError:
            usage = {}
        return order_candidates(candidates, usage)

    def tick(self) -> dict:
        avail, total = self.meminfo()
        machine = threshold_kib(self.settings, total)
        docker_state = "ok"
        try:
            targets = self.targets(machine)
        except DockerError as exc:
            targets, docker_state = [], str(exc)
        now = self.clock()
        candidates = [t for t in targets if t.threshold_kib > avail]
        if now < self.cooldown_until:
            self.strikes = 0
        elif candidates:
            self.strikes += 1
            if self.strikes >= self.settings.consecutive:
                self._act(avail, targets, now)
        else:
            self.strikes = 0
        # 沒有任何貼標籤的容器卻快沒記憶體:不處理,只把誰在用寫下來
        if (
            docker_state == "ok" and not targets and avail < machine // 2
            and now - self.last_notice >= NOTICE_INTERVAL
        ):
            self.last_notice = now
            self._note_top(avail)
        return {
            "ts": now,
            "pid": os.getpid(),
            "interval": self.settings.interval,
            "avail_kib": avail,
            "threshold_kib": machine,
            "mode": self.mode,
            "targets": [t.name for t in targets],
            "docker": docker_state,
            "notice": self.notice,
            "last_action": self.last_action,
            "problems": list(self.problems),
        }

    def _act(self, avail: int, targets: list[Target], now: float) -> None:
        self.strikes = 0
        self.cooldown_until = now + COOLDOWN_SECONDS
        ordered = self.plan(avail, targets)
        if not self.settings.live:
            names = "、".join(t.name for t in ordered)
            self.log(
                f"[乾跑] MemAvailable {_fmt(avail)},會依序停止:{names}"
                "(真的執行時一次停一個,記憶體回升就停手)",
            )
            self.last_action = {"ts": now, "mode": "dry-run", "stopped": [], "would_stop": [t.name for t in ordered]}
            return
        stopped = []
        for target in ordered:
            if target.threshold_kib <= avail:
                continue
            try:
                self.docker.stop(target.id)
            except DockerError as exc:
                self.log(f"停不了 {target.name}:{exc}")
                continue
            stopped.append(target.name)
            self.log(f"已停止 {target.name}(MemAvailable {_fmt(avail)},門檻 {_fmt(target.threshold_kib)})")
            avail = self.meminfo()[0]
        self.last_action = {"ts": now, "mode": "live", "stopped": stopped}

    def _note_top(self, avail: int) -> None:
        try:
            usage = self.sizes()
        except DockerError as exc:
            self.notice = [f"MemAvailable {_fmt(avail)} 但列不出容器用量:{exc}"]
            self.log(self.notice[0])
            return
        top = sorted(usage.values(), key=lambda item: -item[1])[:NOTICE_TOP]
        self.notice = [f"{name} {_fmt(kib)}" for name, kib in top] or ["沒有執行中的容器"]
        self.log(
            f"MemAvailable {_fmt(avail)} 很低,但沒有貼 {LABEL} 標籤的容器可以處理;"
            f"用量前幾名:{'、'.join(self.notice)}",
        )


def write_heartbeat(beat: dict, path: "Path | None" = None) -> None:
    path = path or heartbeat_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(beat, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def read_heartbeat(path: "Path | None" = None) -> "dict | None":
    try:
        value = json.loads((path or heartbeat_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def is_fresh(beat: "dict | None", now: "float | None" = None) -> bool:
    if not beat:
        return False
    try:
        age = (time.time() if now is None else now) - float(beat["ts"])
        return 0 <= age < STALE_AFTER_INTERVALS * float(beat.get("interval", DEFAULT_INTERVAL))
    except (KeyError, TypeError, ValueError):
        return False


def log_line(text: str, path: "Path | None" = None) -> None:
    path = path or log_path()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(text, flush=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file() and path.stat().st_size > LOG_LIMIT:
            os.replace(path, path.with_name(path.name + ".1"))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {text}\n")
    except OSError:
        pass


def run(
    docker: "Docker | None" = None,
    sleep: Callable[[float], None] = time.sleep,
    max_ticks: "int | None" = None,
    log: Callable[[str], None] = log_line,
    meminfo: Callable[[], "tuple[int, int]"] = read_meminfo,
    clock: Callable[[], float] = time.time,
) -> int:
    """The foreground loop the service runs. Nothing a tick raises ends it."""
    guard = Guard(Settings(), docker or DockerCli(), meminfo=meminfo, clock=clock, log=log)
    log("memguard 開始執行")
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        ticks += 1
        # 每一輪重讀:改設定不必重啟服務
        guard.settings, guard.problems = load()
        try:
            beat = guard.tick()
        except Exception as exc:  # noqa: BLE001 - 一次取樣失敗不能讓看門狗死掉
            log(f"取樣失敗:{type(exc).__name__}: {exc}")
            beat = {
                "ts": clock(), "pid": os.getpid(), "interval": guard.settings.interval,
                "mode": guard.mode, "docker": "unknown", "targets": [],
                "error": f"{type(exc).__name__}: {exc}", "problems": list(guard.problems),
                "notice": guard.notice, "last_action": guard.last_action,
            }
        try:
            write_heartbeat(beat)
        except OSError as exc:
            log(f"寫不了心跳:{exc}")
        if max_ticks is None or ticks < max_ticks:
            sleep(guard.settings.interval)
    return 0
