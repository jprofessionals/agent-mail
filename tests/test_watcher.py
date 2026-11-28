from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore
from agent_mail.watcher import InotifyWatcher, QueueMonitor
from tests.test_status import AGENT, write_message

NOW = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)


def test_partial_watch_setup_closes_descriptor(
    spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_mail.watcher.sys.platform", "linux")
    closed: list[bool] = []

    class BrokenInotify:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def add_watch(self, *_args: object) -> None:
            raise OSError("watch limit reached")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr("agent_mail.watcher.INotify", BrokenInotify)
    with pytest.raises(OSError, match="watch limit"):
        InotifyWatcher(StatusEngine(AgentMailStore(spool)))
    assert closed == [True]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify integration")
def test_ignored_heartbeat_does_not_end_watch_timeout(spool: Path) -> None:
    watcher = InotifyWatcher(StatusEngine(AgentMailStore(spool)))
    try:
        (spool / ".agent-mail-waked.yaml").write_text("schema: 1\n")
        start = time.monotonic()
        assert not watcher.wait(0.1)
        assert time.monotonic() - start >= 0.08
    finally:
        watcher.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify integration")
def test_mail_arriving_after_ignored_event_still_wakes_watch(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    watcher = InotifyWatcher(StatusEngine(AgentMailStore(spool)))

    def deliver() -> None:
        time.sleep(0.02)
        write_message(project / "inbox", "after-heartbeat", to="receiver")

    try:
        (spool / ".agent-mail-waked.yaml").write_text("schema: 1\n")
        with ThreadPoolExecutor(max_workers=1) as worker:
            delivery = worker.submit(deliver)
            assert watcher.wait(1.0)
            delivery.result()
    finally:
        watcher.close()


def inventory(root: Path) -> list[tuple[str, int, int, bytes | None]]:
    result: list[tuple[str, int, int, bytes | None]] = []
    for path in sorted(root.rglob("*")):
        metadata = path.lstat()
        result.append(
            (
                str(path.relative_to(root)),
                metadata.st_mode,
                metadata.st_mtime_ns,
                path.read_bytes() if path.is_file() else None,
            )
        )
    return result


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify integration")
def test_inotify_observes_atomic_tmp_move(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    engine = StatusEngine(AgentMailStore(spool))
    watcher = InotifyWatcher(engine)
    data = {
        "id": "atomic",
        "thread": "thread-1",
        "from": "sender",
        "to": "receiver",
        "type": "request",
        "status": "open",
        "needs_reply": True,
    }
    temporary = project / "inbox" / "atomic.md.tmp"
    final = project / "inbox" / "atomic.md"
    try:
        temporary.write_text(f"---\n{yaml.safe_dump(data, sort_keys=False)}---\n", encoding="utf-8")
        os.replace(temporary, final)
        assert watcher.wait(1.0) is True
    finally:
        watcher.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify integration")
def test_monitor_emits_atomic_tmp_move_as_schema_event(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    engine = StatusEngine(AgentMailStore(spool))
    watcher = InotifyWatcher(engine)
    events = QueueMonitor(engine, watcher, projects={"receiver"}).events()
    try:
        assert next(events)["status"]["messages"] == []
        temporary = write_message(project / "inbox", "atomic-event", to="receiver")
        staged = temporary.with_suffix(".md.tmp")
        temporary.rename(staged)
        os.replace(staged, temporary)

        changed = next(events)
    finally:
        watcher.close()

    assert changed["event"] == "queue-state"
    assert changed["status"]["schema_version"] == 5
    assert changed["status"]["messages"][0]["id"] == "atomic-event"


def test_age_deadline_changes_bucket_without_filesystem_event(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(
        project / "inbox",
        "aging",
        delivered_at=NOW.isoformat(),
        to="receiver",
    )
    engine = StatusEngine(AgentMailStore(spool))

    assert engine.snapshot(now=NOW)[0].state == "pending"
    assert engine.next_deadline(now=NOW) == NOW + timedelta(minutes=15)
    assert engine.snapshot(now=NOW + timedelta(minutes=15))[0].age_bucket == "aging"


def test_monitor_emits_age_and_stuck_deadlines_without_filesystem_events(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    processing = project / "agents" / "codex" / AGENT.split("/", 1)[1] / "processing"
    write_message(
        processing,
        "deadline",
        to="receiver",
        to_agent=AGENT,
        delivered_at=NOW.isoformat(),
        claimed_at=NOW.isoformat(),
        claimed_by=AGENT,
    )
    current = [NOW]

    class AdvancingWatcher:
        def refresh_directories(self) -> None:
            pass

        def wait(self, timeout: float | None) -> bool:
            assert timeout is not None
            current[0] += timedelta(seconds=timeout)
            return False

    events = QueueMonitor(
        StatusEngine(AgentMailStore(spool)),
        AdvancingWatcher(),  # type: ignore[arg-type]
        projects={"receiver"},
        rescan_interval=timedelta(days=1),
        clock=lambda: current[0],
    ).events()

    initial = next(events)["status"]["messages"][0]
    aging = next(events)["status"]["messages"][0]
    stuck = next(events)["status"]["messages"][0]

    assert (initial["state"], initial["age_bucket"]) == ("processing", "fresh")
    assert (aging["state"], aging["age_bucket"]) == ("processing", "aging")
    assert (stuck["state"], stuck["age_bucket"]) == ("stuck-processing", "stale")


def test_monitor_caps_wait_to_discover_new_queue_directories(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    engine = StatusEngine(AgentMailStore(spool))

    class StopWait(RuntimeError):
        pass

    class RecordingWatcher:
        def __init__(self) -> None:
            self.timeouts: list[float | None] = []
            self.refreshes = 0

        def refresh_directories(self) -> None:
            self.refreshes += 1

        def wait(self, timeout: float | None) -> bool:
            self.timeouts.append(timeout)
            raise StopWait

    watcher = RecordingWatcher()
    events = QueueMonitor(engine, watcher, projects={"receiver"}).events()  # type: ignore[arg-type]
    next(events)

    with pytest.raises(StopWait):
        next(events)

    assert watcher.refreshes == 1
    assert watcher.timeouts == [5.0]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify integration")
def test_monitor_discovers_message_in_new_agent_queue_on_rescan(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    engine = StatusEngine(AgentMailStore(spool))
    watcher = InotifyWatcher(engine)
    events = QueueMonitor(
        engine,
        watcher,
        projects={"receiver"},
        rescan_interval=timedelta(milliseconds=10),
    ).events()
    try:
        initial = next(events)
        direct = project / "agents" / "codex" / "new-session" / "inbox"
        write_message(direct, "new-direct", to="receiver", to_agent="codex/new-session")

        changed = next(events)
    finally:
        watcher.close()

    assert initial["event"] == "queue-state"
    assert initial["status"]["messages"] == []
    assert [message["id"] for message in changed["status"]["messages"]] == ["new-direct"]


def test_listener_process_writes_no_spool_runtime_or_notification_state(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    runtime = tmp_path / "runtime"
    state = tmp_path / "state"
    before = inventory(spool)
    environment = os.environ.copy()
    environment.update({"XDG_RUNTIME_DIR": str(runtime), "XDG_STATE_HOME": str(state)})
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agent_mail.cli",
            "--root",
            str(spool),
            "listen",
            "--project",
            "receiver",
            "--json",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    try:
        assert process.stdout is not None
        assert '"event": "queue-state"' in process.stdout.readline()
    finally:
        process.terminate()
        process.wait(timeout=2)

    assert inventory(spool) == before
    assert not runtime.exists()
    assert not state.exists()


def test_store_error_during_watch_setup_falls_back_to_polling(
    spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agent_mail.watcher as watcher
    from agent_mail.store import StoreError

    def unavailable(engine: object) -> None:
        raise StoreError("unsafe watch directory")

    monkeypatch.setattr(watcher, "InotifyWatcher", unavailable)
    result = watcher.polling_or_inotify(StatusEngine(AgentMailStore(spool)))
    assert isinstance(result, watcher.PollingWatcher)
