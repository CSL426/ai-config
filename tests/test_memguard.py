"""The memory watchdog: decisions, loop, heartbeat and the command around it."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_config import memguard
from ai_config.commands import memguard as command

GIB = memguard.GIB_KIB


class FakeDocker:
    def __init__(self, rows=(), usage=None, error=""):
        self.rows = list(rows)
        self.sizes = dict(usage or {})
        self.error = error
        self.stopped = []

    def labelled(self):
        if self.error:
            raise memguard.DockerError(self.error)
        return list(self.rows)

    def usage(self):
        if self.error:
            raise memguard.DockerError(self.error)
        return dict(self.sizes)

    def names(self):
        return {row.id: row.name for row in self.rows}

    def stop(self, container):
        self.stopped.append(container)
        self.rows = [row for row in self.rows if row.id != container]


class Memory:
    """MemAvailable readings in order; the last one repeats."""

    def __init__(self, *available_gib, total_gib=100):
        self.values = [int(value * GIB) for value in available_gib]
        self.total = total_gib * GIB
        self.reads = 0

    def __call__(self):
        value = self.values[min(self.reads, len(self.values) - 1)]
        self.reads += 1
        return value, self.total


def make_guard(docker, memory, *, live=False, consecutive=2, clock=None, log=None):
    settings = memguard.Settings(threshold_gib=10.0, consecutive=consecutive, live=live)
    now = {"t": 1000.0}
    return memguard.Guard(
        settings, docker, meminfo=memory, clock=clock or (lambda: now["t"]),
        log=log if log is not None else (lambda text: None),
    ), now


def row(name, min_gib=""):
    return memguard.Row(f"id-{name}", name, min_gib)


# ── 解析與門檻 ───────────────────────────────────────────────

def test_meminfo_and_thresholds():
    values = memguard.parse_meminfo("MemTotal:  1048576 kB\nMemAvailable:   524288 kB\nHugePages_Total:  0\n")

    assert values["MemAvailable"] == 524288
    # 百分比:總量的 12%,但小機器至少 2 GiB
    assert memguard.threshold_kib(memguard.Settings(), 100 * GIB) == 12 * GIB
    assert memguard.threshold_kib(memguard.Settings(), 8 * GIB) == 2 * GIB
    # 明確給的 GiB 照給,不被下限改掉
    assert memguard.threshold_kib(memguard.Settings(threshold_gib=1.0), 8 * GIB) == GIB


@pytest.mark.parametrize(("text", "kib"), [
    ("1.5GiB", int(1.5 * GIB)), ("300MiB", 300 * 1024), ("2kB", int(2000 / 1024)),
    ("1GB", int(1000**3 / 1024)), ("nonsense", 0), ("", 0),
])
def test_docker_sizes(text, kib):
    assert memguard.parse_size(text) == kib


def test_a_label_only_raises_the_threshold():
    machine = 10 * GIB

    assert memguard.effective_threshold("", machine) == (machine, "")
    assert memguard.effective_threshold("16", machine)[0] == 16 * GIB
    # 比機器門檻低的 label 不算數:容器不能替自己放寬
    assert memguard.effective_threshold("4", machine)[0] == machine
    for bad in ("abc", "-3", "0", "nan", "inf"):
        kib, warning = memguard.effective_threshold(bad, machine)
        assert kib == machine
        assert warning


# ── 決定 ────────────────────────────────────────────────────

def test_one_low_reading_does_nothing_and_a_recovery_resets_the_count():
    docker = FakeDocker([row("a")])
    guard, _ = make_guard(docker, Memory(5, 50, 5, 50, 5), live=True)

    for _ in range(5):
        guard.tick()

    assert docker.stopped == []


def test_consecutive_low_readings_stop_in_live_mode_only():
    docker = FakeDocker([row("a")])
    guard, _ = make_guard(docker, Memory(5, 5, 50), live=True)

    guard.tick()
    assert docker.stopped == []
    beat = guard.tick()

    assert docker.stopped == ["id-a"]
    assert beat["last_action"]["stopped"] == ["a"]
    assert beat["mode"] == "live"


def test_dry_run_never_calls_stop():
    docker = FakeDocker([row("a"), row("b")])
    lines = []
    guard, _ = make_guard(docker, Memory(5), live=False, log=lines.append)

    guard.tick()
    beat = guard.tick()

    assert docker.stopped == []
    assert beat["mode"] == "dry-run"
    assert beat["last_action"]["would_stop"]
    assert any("乾跑" in line for line in lines)


def test_highest_threshold_then_biggest_user_goes_first_and_it_stops_when_memory_recovers():
    docker = FakeDocker(
        [row("small"), row("big"), row("picky", "20")],
        usage={"id-small": ("small", 1 * GIB), "id-big": ("big", 8 * GIB), "id-picky": ("picky", 1 * GIB)},
    )
    # 第三個數字是第一個容器停掉之後重新量到的
    guard, _ = make_guard(docker, Memory(5, 5, 30), live=True)

    guard.tick()
    guard.tick()

    # picky 的門檻 20 GiB 最高,先停;之後 30 GiB 已經高於其他兩個的 10 GiB,不再停
    assert docker.stopped == ["id-picky"]


def test_biggest_user_breaks_a_tie_and_each_stop_is_remeasured():
    docker = FakeDocker(
        [row("small"), row("big")],
        usage={"id-small": ("small", 1 * GIB), "id-big": ("big", 8 * GIB)},
    )
    guard, _ = make_guard(docker, Memory(5, 5, 6, 50), live=True)

    guard.tick()
    guard.tick()

    assert docker.stopped == ["id-big", "id-small"]


def test_cooldown_after_acting():
    docker = FakeDocker([row("a"), row("b")])
    guard, now = make_guard(docker, Memory(5), live=True, consecutive=1)

    guard.tick()
    after_first = list(docker.stopped)
    now["t"] += memguard.COOLDOWN_SECONDS - 1
    guard.tick()

    assert after_first and docker.stopped == after_first


def test_containers_without_the_label_cannot_become_candidates():
    # DockerCli 只回報 --filter label=acg.memguard 的結果;guard 只認那份名單
    docker = FakeDocker([])
    guard, _ = make_guard(docker, Memory(1), live=True, consecutive=1)

    beat = guard.tick()

    assert docker.stopped == [] and beat["targets"] == []


def test_danger_line_without_labelled_containers_notes_the_top_users_once():
    docker = FakeDocker([], usage={"1": ("prod-a", 9 * GIB), "2": ("prod-b", 3 * GIB)})
    lines = []
    guard, now = make_guard(docker, Memory(2), live=True, log=lines.append)

    first = guard.tick()
    now["t"] += 10
    guard.tick()
    now["t"] += memguard.NOTICE_INTERVAL
    guard.tick()

    assert first["notice"][0].startswith("prod-a")
    assert docker.stopped == []
    assert sum("用量前幾名" in line for line in lines) == 2


def test_docker_being_unavailable_does_not_break_a_tick():
    guard, _ = make_guard(FakeDocker(error="找不到 docker"), Memory(5), live=True)

    beat = guard.tick()

    assert beat["docker"] == "找不到 docker"
    assert beat["targets"] == []


def test_a_bad_label_warns_once_per_container():
    lines = []
    docker = FakeDocker([row("a", "abc")])
    guard, _ = make_guard(docker, Memory(50), log=lines.append)

    for _ in range(3):
        guard.tick()

    assert sum("不是正數" in line for line in lines) == 1


# ── 迴圈、心跳、設定 ──────────────────────────────────────────

def test_the_loop_survives_a_failing_sample_and_writes_a_heartbeat(tmp_path):
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("no /proc")
        return 50 * GIB, 100 * GIB

    lines = []
    memguard.run(
        FakeDocker([]), sleep=lambda seconds: None, max_ticks=3, log=lines.append, meminfo=flaky,
    )

    beat = memguard.read_heartbeat()
    assert beat and beat["avail_kib"] == 50 * GIB and beat["mode"] == "dry-run"
    assert any("取樣失敗" in line for line in lines)
    assert not memguard.heartbeat_path().with_name("memguard.heartbeat.tmp").exists()


def test_the_loop_rereads_settings_each_round():
    docker = FakeDocker([row("a")])
    memguard.save(memguard.Settings(threshold_gib=10, consecutive=1, live=False))
    seen = []

    def sleep(seconds):
        memguard.save(memguard.Settings(threshold_gib=10, consecutive=1, live=True))

    memguard.run(
        docker, sleep=sleep, max_ticks=3, log=seen.append,
        meminfo=Memory(5), clock=iter(range(1000, 9999, 100)).__next__,
    )

    assert docker.stopped  # 第二輪起設定變成 live


def test_heartbeat_freshness():
    beat = {"ts": 1000.0, "interval": 5}

    assert memguard.is_fresh(beat, now=1010)
    assert not memguard.is_fresh(beat, now=1016)
    assert not memguard.is_fresh(beat, now=900)
    assert not memguard.is_fresh(None)
    assert not memguard.is_fresh({"interval": 5})


def test_settings_round_trip_and_a_broken_file_never_goes_live():
    assert memguard.load() == (memguard.Settings(), [])
    memguard.save(memguard.Settings(threshold_gib=12, live=True))
    assert memguard.load()[0].live is True

    memguard.config_path().write_text('{"interval": 0, "live": true}', encoding="utf-8")
    settings, problems = memguard.load()
    assert settings.live is False and problems

    memguard.config_path().write_text("{", encoding="utf-8")
    settings, problems = memguard.load()
    assert settings.live is False and problems

    with pytest.raises(ValueError):
        memguard.save(memguard.Settings(interval=0))


def test_docker_cli_asks_only_for_labelled_containers_and_stops_with_a_timeout(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        out = "abc123\tjob-1\t16\ndef456\tjob-2\t\n" if argv[1] == "ps" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(memguard.subprocess, "run", fake_run)
    cli = memguard.DockerCli()

    rows = cli.labelled()
    cli.stop("abc123")

    assert rows == [memguard.Row("abc123", "job-1", "16"), memguard.Row("def456", "job-2", "")]
    assert f"label={memguard.LABEL}" in calls[0]
    assert calls[1] == ["docker", "stop", "-t", str(memguard.STOP_TIMEOUT), "abc123"]


def test_docker_cli_reports_a_missing_docker(monkeypatch):
    def missing(argv, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(memguard.subprocess, "run", missing)

    with pytest.raises(memguard.DockerError):
        memguard.DockerCli().labelled()


# ── 指令 ────────────────────────────────────────────────────

@pytest.fixture
def systemd(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(command, "platform_name", lambda: "linux")
    monkeypatch.setattr(command, "systemd_dir", lambda: tmp_path / "units")
    monkeypatch.setattr(command, "_linger", lambda: True)

    def fake(*args):
        calls.append(args)
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(command, "_systemctl", fake)
    return calls


def test_the_unit_restarts_itself_and_does_not_ask_for_a_negative_oom_score():
    text = command.unit_text()

    assert "Restart=always" in text and "Type=simple" in text
    assert "memguard run" in text
    assert "OOMScoreAdjust" not in text


def test_enable_starts_in_dry_run_and_installs_the_unit(systemd, capsys):
    assert command.run_memguard(["enable", "--threshold-gib", "14"]) == 0

    settings, problems = memguard.load()
    assert (settings.threshold_gib, settings.live, problems) == (14.0, False, [])
    assert command.unit_path().is_file()
    assert ("enable", "--now", "acg-memguard.service") in systemd
    assert "乾跑" in capsys.readouterr().out


def test_enable_keeps_unmentioned_settings_and_switches_mode(systemd):
    command.run_memguard(["enable", "--interval", "9", "--consecutive", "3"])
    command.run_memguard(["enable", "--live"])
    settings, _ = memguard.load()

    assert (settings.interval, settings.consecutive, settings.live) == (9, 3, True)

    command.run_memguard(["enable", "--dry-run"])
    assert memguard.load()[0].live is False


def test_a_percentage_replaces_a_gib_threshold(systemd):
    command.run_memguard(["enable", "--threshold-gib", "14"])
    command.run_memguard(["enable", "--threshold-pct", "20"])
    settings, _ = memguard.load()

    assert (settings.threshold_gib, settings.threshold_pct) == (0.0, 20.0)


@pytest.mark.parametrize("args", [
    ["--live", "--dry-run"], ["--threshold-gib", "5", "--threshold-pct", "10"],
    ["--interval", "0"], ["--interval", "x"], ["--bogus"], ["--threshold-pct", "150"],
])
def test_bad_enable_flags_install_nothing(systemd, args):
    assert command.run_memguard(["enable", *args]) == 1
    assert not command.unit_path().exists()
    assert not systemd


def test_other_platforms_are_refused(monkeypatch, capsys):
    monkeypatch.setattr(command, "platform_name", lambda: "macos")

    assert command.run_memguard(["enable"]) == 1
    assert command.run_memguard(["status"]) == 0
    assert "不適用" in capsys.readouterr().out


def test_disable_removes_the_unit_and_the_heartbeat(systemd):
    command.run_memguard(["enable"])
    memguard.write_heartbeat({"ts": 1.0})

    assert command.run_memguard(["disable"]) == 0

    assert not command.unit_path().exists()
    assert memguard.read_heartbeat() is None
    assert memguard.config_path().is_file()


def test_disable_that_fails_keeps_the_unit_and_says_so(systemd, monkeypatch, capsys):
    command.run_memguard(["enable"])
    monkeypatch.setattr(
        command, "_systemctl",
        lambda *args: SimpleNamespace(returncode=1, stderr="Failed to disable", stdout=""),
    )

    assert command.run_memguard(["disable"]) == 1

    assert command.unit_path().is_file()
    shown = capsys.readouterr()
    assert "停用服務失敗" in shown.out + shown.err


def test_a_failed_install_never_switches_a_running_service_to_live(systemd, monkeypatch):
    command.run_memguard(["enable"])
    monkeypatch.setattr(
        command, "_systemctl",
        lambda *args: SimpleNamespace(returncode=1, stderr="boom", stdout=""),
    )

    assert command.run_memguard(["enable", "--live"]) == 1

    # 服務每一輪重讀設定檔,失敗時檔案裡不能已經是 live
    assert memguard.load()[0].live is False


def test_disable_reports_a_failed_reload(systemd, monkeypatch, capsys):
    command.run_memguard(["enable"])

    def fake(*args):
        failed = args[0] == "daemon-reload"
        return SimpleNamespace(returncode=int(failed), stderr="", stdout="")

    monkeypatch.setattr(command, "_systemctl", fake)

    assert command.run_memguard(["disable"]) == 1
    shown = capsys.readouterr()
    assert "daemon-reload" in shown.out + shown.err


def test_disable_when_never_enabled_is_a_no_op(systemd):
    assert command.run_memguard(["disable"]) == 0
    assert not systemd


def test_status_reports_a_stale_heartbeat(systemd, capsys):
    command.run_memguard(["enable"])
    memguard.write_heartbeat({
        "ts": 1.0, "interval": 5, "avail_kib": 8 * GIB, "targets": ["a"], "docker": "ok",
        "mode": "dry-run", "notice": None, "last_action": None,
    })

    assert command.run_memguard(["status"]) == 0
    shown = capsys.readouterr()

    assert "心跳已過期" in shown.out + shown.err


def test_check_lists_who_would_be_stopped_without_stopping(monkeypatch, capsys):
    docker = FakeDocker([row("a", "20")], usage={"id-a": ("a", GIB)})
    monkeypatch.setattr(command, "platform_name", lambda: "linux")
    monkeypatch.setattr(command.memguard, "DockerCli", lambda: docker)
    monkeypatch.setattr(command.memguard, "read_meminfo", lambda: (5 * GIB, 100 * GIB))

    assert command.run_memguard(["check"]) == 0

    shown = capsys.readouterr()
    assert "a" in shown.out + shown.err and docker.stopped == []


def test_usage_error(capsys):
    assert command.run_memguard(["bogus"]) == 1


def test_heartbeat_file_is_valid_json(tmp_path):
    path = tmp_path / "beat"

    memguard.write_heartbeat({"ts": 1.5, "targets": ["中文"]}, path)

    assert json.loads(path.read_text(encoding="utf-8"))["targets"] == ["中文"]
    assert not Path(str(path) + ".tmp").exists()


# ── GPU 記憶體(統一記憶體的機器) ─────────────────────────────

FULL_A = "a" * 64
FULL_B = "b" * 64


def fake_proc(tmp_path, cgroups):
    for pid, text in cgroups.items():
        folder = tmp_path / str(pid)
        folder.mkdir()
        (folder / "cgroup").write_text(text, encoding="utf-8")
    return str(tmp_path)


def smi(output, code=0):
    def run(argv, **kwargs):
        assert argv[0] == "nvidia-smi"
        return subprocess.CompletedProcess(argv, code, stdout=output, stderr="")

    return run


def test_gpu_memory_is_summed_per_container_from_the_cgroup(tmp_path):
    proc = fake_proc(tmp_path, {
        101: f"0::/system.slice/docker-{FULL_A}.scope\n",
        102: f"12:memory:/docker/{FULL_A}\n",
        103: f"0::/system.slice/docker-{FULL_B}.scope\n",
        104: "0::/user.slice/user-1000.slice/session-3.scope\n",
    })

    found = memguard.read_gpu_memory(
        smi("101, 1000\n102, 500\n103, 2000\n104, 4000\n105, 700\n106, [N/A]\n"), proc,
    )

    # 104 不在容器裡、105 的 /proc 不見了、106 沒有數字:都略過
    assert found == {FULL_A: 1500 * 1024, FULL_B: 2000 * 1024}


@pytest.mark.parametrize("run", [
    smi("", code=9),
    lambda argv, **kwargs: (_ for _ in ()).throw(FileNotFoundError()),
    lambda argv, **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, 15)),
])
def test_a_missing_or_failing_nvidia_smi_gives_nothing_not_an_error(tmp_path, run):
    assert memguard.read_gpu_memory(run, str(tmp_path)) == {}


def test_gpu_memory_is_added_by_id_prefix_and_names_a_container_stats_missed():
    usage = {"aaaaaaaaaaaa": ("trainer", 4 * GIB)}
    gpu = {FULL_A: 6 * GIB, FULL_B: 9 * GIB}
    names = {"aaaaaaaaaaaa": "trainer", "bbbbbbbbbbbb": "voice-zh"}

    merged = memguard.add_gpu(usage, gpu, names)

    assert merged == {"aaaaaaaaaaaa": ("trainer", 10 * GIB), "bbbbbbbbbbbb": ("voice-zh", 9 * GIB)}


def gpu_guard(gpu_memory, gpu):
    docker = FakeDocker(
        [memguard.Row("aaaaaaaaaaaa", "a"), memguard.Row("bbbbbbbbbbbb", "b")],
        usage={"aaaaaaaaaaaa": ("a", 4 * GIB), "bbbbbbbbbbbb": ("b", 1 * GIB)},
    )
    settings = memguard.Settings(threshold_gib=10.0, live=True, consecutive=1, gpu_memory=gpu_memory)
    guard = memguard.Guard(settings, docker, meminfo=Memory(5), clock=lambda: 1000.0,
                           log=lambda text: None, gpu=gpu)
    return guard, docker


def test_the_gpu_share_changes_who_is_stopped_first_only_when_enabled():
    gpu = lambda: {"b" * 64: 20 * GIB}  # noqa: E731

    on, docker_on = gpu_guard(True, gpu)
    off, docker_off = gpu_guard(False, gpu)
    on.tick()
    off.tick()

    assert docker_on.stopped[0] == "bbbbbbbbbbbb"
    assert docker_off.stopped[0] == "aaaaaaaaaaaa"


def test_a_failing_gpu_reader_falls_back_to_docker_stats():
    def broken():
        raise OSError("nvidia-smi exploded")

    guard, docker = gpu_guard(True, broken)

    guard.tick()

    assert docker.stopped[0] == "aaaaaaaaaaaa"


def test_gpu_memory_setting_is_validated_and_set_from_the_command(systemd):
    assert memguard.validate(memguard.Settings(gpu_memory="yes"))

    assert command.run_memguard(["enable", "--gpu-memory", "on"]) == 0
    assert memguard.load()[0].gpu_memory is True
    assert command.run_memguard(["enable", "--gpu-memory", "off"]) == 0
    assert memguard.load()[0].gpu_memory is False
    assert command.run_memguard(["enable", "--gpu-memory", "maybe"]) == 1
