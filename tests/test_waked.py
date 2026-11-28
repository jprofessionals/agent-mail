from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from agent_mail.launcher import AgentSessionsLauncher, LaunchResult
from agent_mail.liveness import OwnerProcess
from agent_mail.models import AgentId
from agent_mail.registry import ProjectRegistry
from agent_mail.services import MailOperations, OperationError
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore
from agent_mail.wake import WakeConfig, WakeRequest
from agent_mail.waked import HEARTBEAT, DaemonLockError, WakeDaemon, instance_lock
from tests.test_status import write_message

START = datetime(2026, 9, 18, 22, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Recorder:
    requests: list[WakeRequest] = field(default_factory=list)
    ok: bool = True

    def launch(self, request: WakeRequest) -> LaunchResult:
        self.requests.append(request)
        return LaunchResult(self.ok, ("stub",), "would run: konsole")


def register(spool: Path, tmp_path: Path, project: str) -> None:
    checkout = tmp_path / f"checkout-{project}"
    checkout.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register(project, checkout)


def mail(spool: Path, project: str, role: str, message_id: str, *, thread: str = "t") -> None:
    write_message(
        spool / project / "roles" / role / "inbox",
        message_id,
        protocol=3,
        from_agent="codex/requester",
        to=project,
        to_role=role,
        thread=thread,
        delivered_at=START.isoformat(),
    )


def daemon(
    spool: Path,
    launcher: object,
    clock: Clock,
    config: WakeConfig | None = None,
    *,
    dry_run: bool = False,
    interval_seconds: float = 5.0,
) -> WakeDaemon:
    store = AgentMailStore(spool)
    return WakeDaemon(
        StatusEngine(store),
        MailOperations(store),
        launcher,  # type: ignore[arg-type]
        config or WakeConfig(),
        clock=clock,
        dry_run=dry_run,
        interval_seconds=interval_seconds,
    )


def wake_state(spool: Path) -> list[Path]:
    """Every file a wake pass may write: markers, wake logs, suspensions, heartbeat."""
    names = {"wake.yaml", "wake-log.jsonl", "suspended.yaml", HEARTBEAT}
    return sorted(path for path in spool.rglob("*") if path.name in names)


def test_one_message_one_launch_then_marker_guards(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")
    clock, recorder = Clock(), Recorder()
    wake = daemon(spool, recorder, clock)

    first = wake.run_pass()
    mail(spool, "receiver", "reviewer", "m2")
    second = wake.run_pass()
    clock.now = START + timedelta(seconds=181)
    third = wake.run_pass()

    assert first.woken == ("receiver#reviewer",)
    assert second.woken == ()
    assert third.expired == ("receiver#reviewer",)
    assert third.woken == ("receiver#reviewer",)
    assert len(recorder.requests) == 2


def test_dry_run_through_a_stub_agent_sessions(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")
    script = tmp_path / "agent-sessions"
    script.write_text('#!/bin/sh\necho "agent-sessions $*"\n', encoding="utf-8")
    script.chmod(0o755)

    launcher = AgentSessionsLauncher(str(script), dry_run=True)
    report = daemon(spool, launcher, Clock(), dry_run=True).run_pass()

    assert report.woken == ("receiver#reviewer",)
    assert "would wake receiver#reviewer" in report.lines()
    started = [line for line in report.lines() if line.startswith("agent-sessions --dry-run start")]
    assert len(started) == 1
    assert "--launcher tmux" in started[0]


def test_a_dry_run_pass_writes_no_wake_state(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")
    recorder = Recorder()
    wake = daemon(spool, recorder, Clock(), dry_run=True)

    first = wake.run_pass()
    second = wake.run_pass()

    assert first.woken == second.woken == ("receiver#reviewer",)
    assert len(recorder.requests) == 2  # nothing was recorded, so nothing guards
    assert wake_state(spool) == []


def test_wake_begin_refusal_is_a_skip_and_a_store_failure_is_an_error(
    make_project: object, spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")
    recorder = Recorder()
    wake = daemon(spool, recorder, Clock())

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OperationError("role is owned")

    def break_disk(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(wake.operations, "wake_begin", refuse)
    refused = wake.run_pass()
    monkeypatch.setattr(wake.operations, "wake_begin", break_disk)
    broken = wake.run_pass()

    assert refused.skipped == ("receiver#reviewer: role is owned",)
    assert refused.errors == ()
    assert "skipped receiver#reviewer: role is owned" in refused.lines()
    assert broken.errors == ("receiver#reviewer: wake_begin: disk full",)
    assert "error receiver#reviewer: wake_begin: disk full" in broken.lines()
    assert recorder.requests == []
    heartbeat = yaml.safe_load((spool / HEARTBEAT).read_text(encoding="utf-8"))
    assert heartbeat["last_pass"]["errors"] == 1


def test_a_failing_reap_is_reported_and_does_not_stop_the_pass(
    make_project: object, spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")
    wake = daemon(spool, Recorder(), Clock())

    def unreadable(project: str, role: str, **_kwargs: object) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr(wake.operations, "role_reap", unreadable)
    report = wake.run_pass()

    assert report.errors == ("receiver#reviewer: reap: permission denied",)
    assert report.woken == ("receiver#reviewer",)


def test_failed_spawn_is_logged_and_retried_only_after_the_ttl(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")
    clock, recorder = Clock(), Recorder(ok=False)
    wake = daemon(spool, recorder, clock)

    first = wake.run_pass()
    second = wake.run_pass()
    clock.now = START + timedelta(seconds=181)
    third = wake.run_pass()

    assert first.failed == ("receiver#reviewer",)
    assert second.woken == () and second.failed == ()
    assert third.expired == ("receiver#reviewer",)
    assert third.failed == ("receiver#reviewer",)
    events = AgentMailStore(spool).wake_events("receiver", "reviewer")
    assert [e.event for e in events] == [
        "wake",
        "spawn-failed",
        "marker-expired",
        "wake",
        "spawn-failed",
    ]


def test_heartbeat_is_stamped_every_pass(make_project: object, spool: Path, tmp_path: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    daemon(spool, Recorder(), Clock()).run_pass()

    heartbeat = yaml.safe_load((spool / HEARTBEAT).read_text(encoding="utf-8"))

    assert heartbeat["last_pass_at"] == "2026-09-18T22:00:00Z"
    assert heartbeat["max_concurrent_wakes"] == 3


def test_ping_pong_between_two_roles_defers_and_recovers(
    make_project: object,
    spool: Path,
    tmp_path: Path,
    live_process: OwnerProcess,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_mail.config import Configuration
    from agent_mail.thread_guard import ThreadGuard

    config = Configuration()
    config.write({"schema": 1, "wake": {"exchanges_per_thread": 6}})
    clock = Clock()
    monkeypatch.setattr("agent_mail.services.utc_now", clock)
    monkeypatch.setattr("agent_mail.thread_guard.utc_now", clock)
    for project in ("alpha", "beta"):
        make_project(project)  # type: ignore[operator]
        register(spool, tmp_path, project)
    store = AgentMailStore(spool)
    operations = MailOperations(store)
    seed = AgentId.parse("codex/seed")
    operations.role_acquire("alpha", "reviewer", seed, process=live_process)
    operations.send(
        from_project="alpha",
        to="beta#reviewer",
        sender=seed,
        sender_role="reviewer",
        body="ping",
        needs_reply=True,
        thread="rally",
        now=START,
    )
    operations.role_release("alpha", "reviewer", seed)

    class Replier:
        """Plays the woken session: claim, reply to the sender role, finish, release."""

        def __init__(self) -> None:
            self.count = 0

        def launch(self, request: WakeRequest) -> LaunchResult:
            self.count += 1
            agent = AgentId.parse(f"codex/woken-{self.count}")
            operations.role_acquire(
                request.project,
                request.role,
                agent,
                process=live_process,
                spawn_token=request.spawn_token,
            )
            path = operations.claim_next(request.project, request.role, agent)
            assert path is not None
            operations.reply(
                path.stem, sender=agent, sender_role=request.role, body="pong", needs_reply=True
            )
            operations.archive(path.stem, agent)
            operations.role_release(request.project, request.role, agent)
            return LaunchResult(True, ("replier",), "")

    replier = Replier()
    wake = daemon(spool, replier, clock, WakeConfig(exchanges_per_thread=6))
    for _ in range(20):
        report = wake.run_pass()
        assert report.suspended == ()
    assert replier.count == 5
    assert ThreadGuard(store).inspect({"rally"}, now=clock())["rally"].state == "deferred"
    assert all(store.role_suspension(project, "reviewer") is None for project in ("alpha", "beta"))
    clock.now += timedelta(minutes=30)
    assert wake.run_pass().woken
    assert replier.count == 6


def test_cli_once_prints_the_dry_run(
    make_project: object, spool: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_mail.cli import parser, run

    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")
    script = tmp_path / "agent-sessions"
    script.write_text('#!/bin/sh\necho "would run: konsole"\n', encoding="utf-8")
    script.chmod(0o755)

    args = parser().parse_args(
        ["--root", str(spool), "waked", "--once", "--dry-run", "--agent-sessions", str(script)]
    )

    assert run(args) == 0
    out = capsys.readouterr().out
    assert "would wake receiver#reviewer" in out
    assert out.count("would run: konsole") == 1
    assert wake_state(spool) == []


def test_deferred_line_names_the_slot_holders(
    make_project: object, spool: Path, tmp_path: Path, live_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "qa", "m1")
    MailOperations(AgentMailStore(spool)).role_acquire(
        "receiver", "reviewer", AgentId.parse("codex/woken"), process=live_process, spawn_token="t"
    )

    report = daemon(spool, Recorder(), Clock(), WakeConfig(max_concurrent_wakes=1)).run_pass()

    assert (
        "deferred 1 role(s) at the concurrency cap (slots held by receiver#reviewer)"
        in report.lines()
    )


def test_an_unreadable_release_log_is_an_error_not_a_cap_deferral(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")
    (spool / "receiver" / "roles" / "reviewer" / "release-log.jsonl").mkdir()

    report = daemon(spool, Recorder(), Clock()).run_pass()

    assert report.woken == ()
    assert report.errors == (
        "receiver#reviewer: not woken: release log unreadable, requeue count unknown",
    )
    assert not any("concurrency cap" in line for line in report.lines())


def test_cli_passes_the_requeue_limit_to_the_daemon(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_mail.cli import parser, run

    make_project("receiver")  # type: ignore[operator]
    configs: list[WakeConfig] = []

    class Captured:
        def __init__(
            self,
            engine: object,
            operations: object,
            launcher: object,
            config: WakeConfig,
            **_: object,
        ) -> None:
            configs.append(config)

        def run_pass(self) -> object:
            return type("Report", (), {"lines": lambda self: []})()

    monkeypatch.setattr("agent_mail.cli.WakeDaemon", Captured)
    args = parser().parse_args(
        ["--root", str(spool), "waked", "--once", "--dry-run", "--requeues-per-message", "5"]
    )

    assert run(args) == 0
    assert configs[0].requeues_per_message == 5


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--interval", "0"),
        ("--interval", "-1"),
        ("--interval", "nan"),
        ("--interval", "inf"),
        ("--max-concurrent-wakes", "0"),
        ("--wakes-per-role-per-hour", "-3"),
        ("--exchanges-per-thread", "0"),
        ("--in-flight-ttl", "0"),
        ("--requeues-per-message", "0"),
        ("--requeues-per-message", "two"),
    ],
)
def test_cli_rejects_non_positive_numbers(
    spool: Path, flag: str, value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_mail.cli import parser

    with pytest.raises(SystemExit) as exit_info:
        parser().parse_args(["--root", str(spool), "waked", flag, value])

    assert exit_info.value.code == 2
    assert "must be a positive" in capsys.readouterr().err


def test_cli_accepts_positive_numbers(spool: Path) -> None:
    from agent_mail.cli import parser

    args = parser().parse_args(
        ["--root", str(spool), "waked", "--interval", "0.5", "--max-concurrent-wakes", "1"]
    )

    assert (args.interval, args.max_concurrent_wakes) == (0.5, 1)


def test_run_forever_survives_a_sleep_that_raises(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    make_project("receiver")  # type: ignore[operator]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        slept.append(seconds)

    monkeypatch.setattr("agent_mail.waked.time.sleep", sleep)
    wake = daemon(spool, Recorder(), Clock(), interval_seconds=-1)
    monkeypatch.setattr(wake, "_open_watcher", lambda: None)
    stops = iter([False, False, True])

    wake.run_forever(stop=lambda: next(stops))

    assert slept == [5.0, 5.0]


@pytest.mark.parametrize(
    ("name", "warned"), [("tmux", False), ("headless", False), ("konsole-tab", True)]
)
def test_only_a_konsole_launcher_warns_without_a_display(
    make_project: object,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    warned: bool,
) -> None:
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    make_project("receiver")  # type: ignore[operator]
    wake = daemon(spool, AgentSessionsLauncher(launcher=name), Clock())
    monkeypatch.setattr(wake, "_open_watcher", lambda: None)

    wake.run_forever(stop=lambda: True)

    assert ("DISPLAY is set" in capsys.readouterr().err) is warned


def test_cli_defaults_to_the_tmux_launcher_and_rejects_unknown_ones(
    spool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_mail.cli import parser

    # None distinguishes an absent flag from a central configuration override.
    assert parser().parse_args(["--root", str(spool), "waked"]).launcher is None
    from agent_mail.config import WAKE_DEFAULTS

    assert WAKE_DEFAULTS["launcher"] == "tmux"
    for name in ("tmux", "headless", "konsole-tab"):
        assert parser().parse_args(["--root", str(spool), "waked", "--launcher", name])
    with pytest.raises(SystemExit) as exit_info:
        parser().parse_args(["--root", str(spool), "waked", "--launcher", "xterm"])

    assert exit_info.value.code == 2
    assert "invalid choice: 'xterm'" in capsys.readouterr().err


def test_a_second_daemon_is_refused(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]

    with instance_lock(spool):
        with pytest.raises(DaemonLockError, match="already running"):
            daemon(spool, Recorder(), Clock()).run_forever(stop=lambda: True)
        with pytest.raises(DaemonLockError), instance_lock(spool):
            pass

    with instance_lock(spool):  # released on exit
        pass


def test_cli_once_takes_the_lock_but_a_dry_run_does_not(
    make_project: object, spool: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_mail.cli import parser, run

    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")
    script = tmp_path / "agent-sessions"
    script.write_text('#!/bin/sh\necho "would run: konsole"\n', encoding="utf-8")
    script.chmod(0o755)
    base = ["--root", str(spool), "waked", "--once", "--agent-sessions", str(script)]

    with instance_lock(spool):
        assert run(parser().parse_args([*base, "--dry-run"])) == 0
        assert run(parser().parse_args(base)) == 1

    captured = capsys.readouterr()
    assert "would wake receiver#reviewer" in captured.out
    assert "already running" in captured.err
    assert wake_state(spool) == []


def test_cli_refuses_dry_run_without_once(
    make_project: object, spool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_mail.cli import parser, run

    make_project("receiver")  # type: ignore[operator]
    args = parser().parse_args(["--root", str(spool), "waked", "--dry-run"])

    assert run(args) == 2
    assert "--dry-run needs --once" in capsys.readouterr().err
    assert wake_state(spool) == []


def test_run_forever_survives_a_failing_pass(
    make_project: object,
    spool: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")

    class Exploding:
        def launch(self, request: WakeRequest) -> LaunchResult:
            raise RuntimeError("launcher blew up")

    stops = iter([False, True])
    wake = daemon(spool, Exploding(), Clock(), interval_seconds=0.01)

    wake.run_forever(stop=lambda: next(stops))

    assert "pass failed: launcher blew up" in capsys.readouterr().err
    assert not (spool / HEARTBEAT).exists()


def real_agent_sessions() -> str | None:
    """The installed agent-sessions, if it already has the start command."""
    import shutil
    import subprocess

    binary = shutil.which("agent-sessions")
    if binary is None:
        return None
    probe = subprocess.run(
        [binary, "--dry-run", "start", "--tool", "codex", "--cwd", "/", "--", "probe"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return binary if probe.returncode == 0 else None


def test_dry_run_against_the_real_agent_sessions(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    binary = real_agent_sessions()
    if binary is None:
        pytest.skip("agent-sessions with start is not installed")
    make_project("receiver")  # type: ignore[operator]
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "m1")

    launcher = AgentSessionsLauncher(binary, dry_run=True)
    report = daemon(spool, launcher, Clock(), dry_run=True).run_pass()

    assert report.woken == ("receiver#reviewer",)
    assert "would wake receiver#reviewer" in report.lines()
    assert [line for line in report.lines() if line.startswith("would run: tmux")]
    assert wake_state(spool) == []
