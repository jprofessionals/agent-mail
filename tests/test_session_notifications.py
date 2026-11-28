from __future__ import annotations

import asyncio
import json
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import anyio
import pytest

from agent_mail.codex_app_server import DeliveryError
from agent_mail.mcp_server import Binding
from agent_mail.models import AgentId
from agent_mail.processing import set_processing_paused
from agent_mail.services import MailOperations
from agent_mail.session_notifications import (
    NOTIFICATIONS_PER_HOUR,
    SessionNotifier,
    notification_state,
    pending_hints,
)
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore, StoreError
from agent_mail.watcher import InotifyWatcher
from tests.test_status import write_message

NOW = datetime(2026, 10, 5, tzinfo=UTC)


def test_a_notifier_scan_leaves_the_event_loop_free_for_tool_calls(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")
    released = threading.Event()

    def slow_hints(*_args: Any) -> dict[str, dict[str, Any]]:
        released.wait(5)
        return {}

    monkeypatch.setattr("agent_mail.session_notifications.pending_hints", slow_hints)
    notifier = SessionNotifier(spool, Binding("receiver", AgentId.parse("codex/busy")), {})
    notifier.session = cast(Any, object())

    async def scenario() -> None:
        scan = asyncio.create_task(notifier.run_pass())
        await asyncio.sleep(0.05)
        assert not scan.done()
        released.set()
        await scan

    asyncio.run(scenario())


def test_native_fallback_scans_never_wake_model_for_idle_or_unchanged_mail(
    setup: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operations, agent, now, deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    sleeps: list[float] = []

    class StopScans(Exception):
        pass

    def unavailable(_engine: Any) -> None:
        raise OSError("inotify instance limit reached")

    async def native_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds
        if len(sleeps) == 60:
            assert deliveries == []  # five minutes of idle checks, no model call
            mail("one-new-message")
        if len(sleeps) == 120:
            raise StopScans

    monkeypatch.setattr("agent_mail.session_notifications.InotifyWatcher", unavailable)
    monkeypatch.setattr("agent_mail.session_notifications.anyio.sleep", native_sleep)
    with pytest.raises(StopScans):
        asyncio.run(connect().run())
    assert sum(sleeps) == 600
    assert len(deliveries) == 1  # five more minutes of unchanged backlog
    asyncio.run(connect().run_pass())  # reconnect retains the notification reservation
    assert len(deliveries) == 1
    now[0] += 20
    mail("second-new-message")
    asyncio.run(connect().run_pass())
    assert len(deliveries) == 2
    assert [item["message_id"] for item in deliveries[1][1]["messages"]] == ["second-new-message"]


@pytest.mark.parametrize("failure", ["startup", "refresh"])
def test_watch_store_failure_keeps_listener_alive_with_periodic_scans(
    spool: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr("agent_mail.session_notifications.RESCAN_SECONDS", 0.01)
    closed: list[bool] = []

    class BrokenWatcher:
        def __init__(self, _engine: Any) -> None:
            if failure == "startup":
                raise StoreError("temporarily unreadable queue directories")

        def refresh_directories(self) -> None:
            raise StoreError("temporarily unreadable queue directories")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr("agent_mail.session_notifications.InotifyWatcher", BrokenWatcher)
    notifier = SessionNotifier(spool, Binding(None, None), {})
    passes: list[bool] = []

    async def run_pass() -> None:
        passes.append(True)

    monkeypatch.setattr(notifier, "run_pass", run_pass)

    async def scenario() -> None:
        task = asyncio.create_task(notifier.run())
        try:
            with anyio.fail_after(0.5):
                while len(passes) < 2:
                    if task.done():
                        await task
                    await asyncio.sleep(0.005)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    assert closed == ([True] if failure == "refresh" else [])


@pytest.mark.parametrize("wake_with_mail", [False, True])
def test_notifier_ignores_heartbeat_until_mail_or_rescan(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch, wake_with_mail: bool
) -> None:
    project = make_project("receiver")
    monkeypatch.setattr("agent_mail.session_notifications.RESCAN_SECONDS", 0.15)
    notifier = SessionNotifier(spool, Binding(None, None), {})
    passes: list[float] = []

    async def run_pass() -> None:
        passes.append(asyncio.get_running_loop().time())

    monkeypatch.setattr(notifier, "run_pass", run_pass)

    async def scenario() -> None:
        task = asyncio.create_task(notifier.run())
        try:
            while not passes:
                await asyncio.sleep(0)
            (spool / ".agent-mail-waked.yaml").write_text("schema: 1\n")
            await asyncio.sleep(0.04)
            assert len(passes) == 1
            if wake_with_mail:
                write_message(project / "inbox", "notify-after-heartbeat", to="receiver")
            with anyio.fail_after(0.5):
                while len(passes) < 2:
                    await asyncio.sleep(0.005)
            if not wake_with_mail:
                assert passes[1] - passes[0] >= 0.13
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_paused_notifications_preserve_unsent_backlog_and_dedup(setup: Any) -> None:
    operations, agent, now, deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    mail("before-pause")
    notifier = connect()
    asyncio.run(notifier.run_pass())
    assert len(deliveries) == 1
    set_processing_paused(operations.store.root, True)
    mail("during-pause")
    now[0] += 20
    asyncio.run(notifier.run_pass())
    assert notifier.payload()["state"] == "paused"
    assert len(deliveries) == 1
    set_processing_paused(operations.store.root, False)
    asyncio.run(connect().run_pass())
    assert len(deliveries) == 2
    assert [item["message_id"] for item in deliveries[1][1]["messages"]] == ["during-pause"]


class ChannelSession:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_notification(self, notice: Any) -> None:
        self.sent.append(notice.model_dump(by_alias=True, mode="json", exclude_none=True))


@pytest.fixture
def setup(make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    project = make_project("receiver")
    agent = AgentId.parse("codex/native-thread")
    operations = MailOperations(AgentMailStore(spool))
    now = [10_000.0]
    deliveries: list[tuple[str, dict[str, Any]]] = []

    def notify(_self: Any, thread: str, output: str, still_current: Any) -> bool:
        if not still_current():
            return False
        deliveries.append((thread, json.loads(output.split("\n", 1)[1])))
        return True

    monkeypatch.setattr("agent_mail.session_notifications.CodexAppServer.notify", notify)

    def connect(identity: AgentId = agent) -> SessionNotifier:
        notifier = SessionNotifier(spool, Binding("receiver", identity), {}, clock=lambda: now[0])
        notifier.session = ChannelSession()  # type: ignore[assignment]
        return notifier

    def mail(message_id: str, role: str = "reviewer") -> Path:
        return write_message(
            project / "roles" / role / "inbox", message_id, to="receiver", to_role=role
        )

    return operations, agent, now, deliveries, connect, mail


def test_claim_subscribes_backlog_and_coalesces_all_owned_roles(setup: Any) -> None:
    operations, agent, _now, deliveries, connect, mail = setup
    mail("backlog")
    notifier = connect()
    asyncio.run(notifier.run_pass())
    assert deliveries == []
    for role in ("reviewer", "architect"):
        operations.role_acquire("receiver", role, agent)
    mail("second", "architect")

    asyncio.run(notifier.run_pass())

    assert deliveries[0][0] == agent.native_id
    assert {item["address"] for item in deliveries[0][1]["messages"]} == {
        "receiver#reviewer",
        "receiver#architect",
    }
    assert len(deliveries) == 1
    assert all(message.state == "pending" for message in notifier.engine.snapshot())
    assert operations.store.role_owner("receiver", "reviewer").agent == agent


def test_idle_queue_does_not_claim_transport_health_and_preserves_last_failure(
    setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations, agent, _now, _deliveries, connect, mail = setup
    notifier = connect()
    asyncio.run(notifier.run_pass())
    assert notifier.payload()["state"] == "idle"
    assert notifier.payload()["transport_health"] == {"state": "unchecked"}
    operations.role_acquire("receiver", "reviewer", agent)
    path = mail("pending")

    def unavailable(*args: Any) -> bool:
        raise DeliveryError("runtime unavailable")

    monkeypatch.setattr("agent_mail.session_notifications.CodexAppServer.notify", unavailable)
    asyncio.run(notifier.run_pass())
    path.unlink()
    asyncio.run(notifier.run_pass())
    assert notifier.payload()["state"] == "idle"
    assert notifier.payload()["transport_health"] == {
        "state": "unavailable",
        "reason": "runtime unavailable",
    }


def test_t3_delivery_uses_bound_conversation_and_keeps_native_identity_and_dedup(
    setup: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operations, agent, _now, codex_deliveries, connect, mail = setup
    thread = "00000000-0000-4000-8000-000000000001"
    delivered = []

    def notify(adapter: Any, output: str, still_current: Any) -> bool:
        assert still_current()
        delivered.append((adapter.thread_id, json.loads(output.split("\n", 1)[1])))
        return True

    monkeypatch.setattr("agent_mail.session_notifications.T3Code.notify", notify)
    notifier = connect()
    notifier.t3_thread_id = thread
    mail("backlog")
    asyncio.run(notifier.run_pass())
    assert delivered == []  # Binding a transport never authorizes role work.
    operations.role_acquire("receiver", "reviewer", agent)
    asyncio.run(notifier.run_pass())
    assert delivered[0][0] == thread
    assert delivered[0][1]["agent"] == str(agent)
    assert delivered[0][1]["messages"] == [
        {"address": "receiver#reviewer", "message_id": "backlog"}
    ]
    assert codex_deliveries == []
    assert notifier.payload()["transport"] == "t3-cli"
    assert notifier.payload()["state"] == "accepted"
    assert notifier.payload()["transport_health"] == {"state": "accepted"}
    reconnected = connect()
    reconnected.t3_thread_id = thread
    asyncio.run(reconnected.run_pass())
    assert len(delivered) == 1
    assert operations.store.role_owner("receiver", "reviewer").agent == agent
    assert all(message.state == "pending" for message in notifier.engine.snapshot())


def test_uncertain_t3_delivery_is_reserved_on_reconnect(
    setup: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operations, agent, now, codex_deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    mail("pending")
    calls = []

    def notify(*args: Any) -> bool:
        calls.append(True)
        raise DeliveryError("T3 acceptance unknown", uncertain=True, attempted=True)

    monkeypatch.setattr("agent_mail.session_notifications.T3Code.notify", notify)
    for _ in range(2):
        notifier = connect()
        notifier.t3_thread_id = "00000000-0000-4000-8000-000000000001"
        asyncio.run(notifier.run_pass())
        assert notifier.payload()["state"] == "uncertain"
        now[0] += 20
    assert calls == [True]
    assert codex_deliveries == []


def test_release_transfer_and_transfer_back_follow_current_owner(setup: Any) -> None:
    operations, codex, now, deliveries, connect, mail = setup
    claude = AgentId.parse("claude/session")
    operations.role_acquire("receiver", "reviewer", codex, now=NOW)
    mail("pending")
    old = connect()
    asyncio.run(old.run_pass())
    operations.role_transfer("receiver", "reviewer", codex, claude, now=NOW + timedelta(seconds=1))
    now[0] += 10
    asyncio.run(old.run_pass())
    successor = connect(claude)
    asyncio.run(successor.run_pass())
    notice = successor.session.sent[0]
    assert notice["method"] == "notifications/claude/channel"
    assert notice["params"]["meta"] == {"project": "receiver", "agent": str(claude)}
    assert "_meta" not in notice["params"]
    assert len(deliveries) == 1
    operations.role_transfer("receiver", "reviewer", claude, codex, now=NOW + timedelta(seconds=2))
    asyncio.run(old.run_pass())
    assert len(deliveries) == 2
    operations.role_release("receiver", "reviewer", codex)
    mail("after-release")
    now[0] += 10
    asyncio.run(old.run_pass())
    assert len(deliveries) == 2


def test_reconnect_and_overlapping_connections_do_not_repeat_hints(setup: Any) -> None:
    operations, agent, now, deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    mail("pending")
    asyncio.run(connect().run_pass())
    now[0] += 20
    reconnected = connect()
    asyncio.run(reconnected.run_pass())
    assert reconnected.status == {"state": "accepted"}
    mail("new")
    with notification_state(operations.store, "receiver", agent):
        asyncio.run(reconnected.run_pass())
    assert len(deliveries) == 1
    asyncio.run(reconnected.run_pass())
    assert len(deliveries) == 2
    assert deliveries[1][1]["pending_count"] == 1


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify integration")
def test_idle_notification_pass_does_not_wake_spool_watchers(setup: Any) -> None:
    operations, agent, _now, _deliveries, connect, _mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    notifier = connect()
    asyncio.run(notifier.run_pass())
    watcher = InotifyWatcher(StatusEngine(operations.store))
    try:
        asyncio.run(notifier.run_pass())
        assert watcher.wait(0) is False
    finally:
        watcher.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify integration")
def test_capped_notification_pass_does_not_rewrite_unchanged_state(setup: Any) -> None:
    operations, agent, now, _deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    with notification_state(operations.store, "receiver", agent) as locked:
        path, state = locked
        state["attempts"] = [now[0]] * NOTIFICATIONS_PER_HOUR
        path.write_text(json.dumps(state), encoding="utf-8")
    mail("pending")
    notifier = connect()
    asyncio.run(notifier.run_pass())
    watcher = InotifyWatcher(StatusEngine(operations.store))
    try:
        asyncio.run(notifier.run_pass())
        assert notifier.status["state"] == "capped"
        assert watcher.wait(0) is False
    finally:
        watcher.close()


def test_recheck_before_dispatch_blocks_released_authority(
    setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations, agent, _now, deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    mail("pending")

    def release_during_connect(_self: Any, _thread: str, _output: str, still_current: Any) -> bool:
        operations.role_release("receiver", "reviewer", agent)
        assert not still_current()
        return False

    monkeypatch.setattr(
        "agent_mail.session_notifications.CodexAppServer.notify", release_during_connect
    )
    notifier = connect()
    asyncio.run(notifier.run_pass())
    assert deliveries == []
    assert notifier.status["state"] == "idle"


def test_exact_mail_is_included_only_while_session_owns_a_role(setup: Any) -> None:
    operations, agent, _now, deliveries, connect, _mail = setup
    exact = operations.store.root / "receiver" / "agents" / "codex" / agent.native_id / "inbox"
    write_message(exact, "exact", to="receiver", to_agent=str(agent))
    notifier = connect()
    asyncio.run(notifier.run_pass())
    assert deliveries == []
    operations.role_acquire("receiver", "reviewer", agent)
    asyncio.run(notifier.run_pass())
    assert deliveries[0][1]["messages"] == [{"address": f"receiver@{agent}", "message_id": "exact"}]


def test_only_pending_valid_mail_for_live_unsuspended_owned_roles(setup: Any) -> None:
    operations, agent, _now, _deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    operations.role_acquire("receiver", "other", AgentId.parse("claude/other"))
    operations.role_acquire("receiver", "suspended", agent)
    operations.role_acquire("receiver", "corrupt", agent)
    mail("claimed")
    operations.claim_next("receiver", "reviewer", agent)
    mail("other", "other")
    mail("suspended", "suspended")
    operations.role_suspend("receiver", "suspended", reason="operator", detail="paused")
    (operations.store.root / "receiver" / "roles" / "corrupt" / "owner.yaml").write_text(
        "{bad: [yaml", encoding="utf-8"
    )
    mail("valid")
    broken = mail("broken")
    broken.write_text("not a message", encoding="utf-8")
    hints = pending_hints(connect().engine, "receiver", agent)
    assert [hint["message_id"] for hint in hints.values()] == ["valid"]


@pytest.mark.parametrize("uncertain", [False, True])
def test_known_failures_retry_but_ambiguous_dispatch_does_not(
    setup: Any, monkeypatch: pytest.MonkeyPatch, uncertain: bool
) -> None:
    operations, agent, now, _deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    mail("pending")
    attempts = []

    def fail(*_args: Any) -> bool:
        attempts.append(True)
        raise DeliveryError("transport failure", uncertain=uncertain, attempted=True)

    monkeypatch.setattr("agent_mail.session_notifications.CodexAppServer.notify", fail)
    notifier = connect()
    asyncio.run(notifier.run_pass())
    now[0] += 20
    reconnected = connect()
    asyncio.run(reconnected.run_pass())
    assert len(attempts) == (1 if uncertain else 2)
    assert reconnected.status["state"] == ("uncertain" if uncertain else "unavailable")
    assert notifier.engine.snapshot()[0].state == "pending"


def test_unavailable_socket_does_not_exhaust_model_turn_budget(
    setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    operations, agent, now, _deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    mail("pending")

    def offline(*_args: Any) -> bool:
        raise DeliveryError("socket unavailable")

    monkeypatch.setattr("agent_mail.session_notifications.CodexAppServer.notify", offline)
    notifier = connect()
    for _ in range(NOTIFICATIONS_PER_HOUR + 1):
        asyncio.run(notifier.run_pass())
        now[0] += 10
    with notification_state(operations.store, "receiver", agent) as locked:
        assert locked[1]["attempts"] == []
        assert locked[1]["keys"] == []


def test_rate_limit_coalescing_and_hourly_reset(setup: Any) -> None:
    operations, agent, now, deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    notifier = connect()
    mail("first")
    asyncio.run(notifier.run_pass())
    for index in range(25):
        mail(f"burst-{index}")
    asyncio.run(notifier.run_pass())
    assert len(deliveries) == 1
    now[0] += 10
    asyncio.run(notifier.run_pass())
    assert deliveries[1][1]["pending_count"] == 25
    assert len(deliveries[1][1]["messages"]) == 20
    assert deliveries[1][1]["truncated"]
    for index in range(NOTIFICATIONS_PER_HOUR - 2):
        now[0] += 10
        mail(f"later-{index}")
        asyncio.run(notifier.run_pass())
    mail("capped")
    now[0] += 10
    asyncio.run(notifier.run_pass())
    assert len(deliveries) == NOTIFICATIONS_PER_HOUR
    assert notifier.status["state"] == "capped"
    now[0] += 3600
    asyncio.run(notifier.run_pass())
    assert len(deliveries) == NOTIFICATIONS_PER_HOUR + 1


def test_corrupt_ledger_fails_closed_without_losing_mail(setup: Any) -> None:
    operations, agent, _now, deliveries, connect, mail = setup
    operations.role_acquire("receiver", "reviewer", agent)
    mail("pending")
    with notification_state(operations.store, "receiver", agent) as locked:
        ledger = locked[0]
    ledger.write_text("garbage", encoding="utf-8")
    notifier = connect()
    asyncio.run(notifier.run_pass())
    assert deliveries == []
    assert notifier.status["state"] == "error"
    assert ledger.read_text() == "garbage"
    assert notifier.engine.snapshot()[0].state == "pending"


def test_worker_closes_watcher_on_transport_shutdown(
    setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    *_unused, connect, _mail = setup
    closed = []
    started = asyncio.Event()

    class Watcher:
        def __init__(self, _engine: Any) -> None:
            self.inotify = type("FD", (), {"fd": 42})()

        def refresh_directories(self) -> None:
            pass

        def close(self) -> None:
            closed.append(True)

    async def wait_readable(_fd: int) -> None:
        started.set()
        await anyio.sleep_forever()

    monkeypatch.setattr("agent_mail.session_notifications.InotifyWatcher", Watcher)
    monkeypatch.setattr("agent_mail.session_notifications.anyio.wait_readable", wait_readable)

    async def scenario() -> None:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(connect().run)
            await started.wait()
            tasks.cancel_scope.cancel()

    asyncio.run(scenario())
    assert closed == [True]
