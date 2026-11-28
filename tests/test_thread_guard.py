from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_mail.store import AgentMailStore, StoreError
from agent_mail.thread_guard import GuardPolicy, ThreadGuard
from tests.test_status import write_message

NOW = datetime(2026, 10, 18, 20, tzinfo=UTC)


def add(spool: Path, identifier: str, at: datetime, *, thread: str = "review") -> None:
    (spool / "receiver" / "inbox").mkdir(parents=True, exist_ok=True)
    write_message(
        spool / "receiver" / "archive",
        identifier,
        thread=thread,
        to="receiver",
        delivered_at=at.isoformat(),
        status="done",
    )


def test_long_running_review_is_not_a_loop(spool: Path) -> None:
    for n in range(200):
        add(spool, f"round-{n}", NOW - timedelta(hours=n))
    result = ThreadGuard(AgentMailStore(spool)).inspect({"review"}, now=NOW)["review"]
    assert result.state == "ready"
    assert result.count == 1


def test_burst_recovers_at_the_exact_window_boundary_after_restart(spool: Path) -> None:
    for n in range(20):
        add(spool, f"burst-{n}", NOW - timedelta(minutes=5))
    guard = ThreadGuard(AgentMailStore(spool))
    first = guard.inspect({"review", "unrelated"}, now=NOW, persist=True)
    assert first["review"].state == "deferred"
    assert first["review"].retry_at == (NOW + timedelta(minutes=25)).isoformat()
    assert first["unrelated"].state == "ready"
    for _ in range(3):
        assert guard.inspect({"review"}, now=NOW, persist=True)["review"].incident_count == 1
    restarted = ThreadGuard(AgentMailStore(spool))
    assert restarted.inspect({"review"}, now=NOW + timedelta(minutes=25))["review"].state == "ready"


def test_repeated_bursts_hold_only_the_thread_until_operator_resume(spool: Path) -> None:
    policy = GuardPolicy(limit=2)
    for burst in range(3):
        at = NOW + timedelta(hours=burst)
        for n in range(2):
            add(spool, f"burst-{burst}-{n}", at)
        result = ThreadGuard(AgentMailStore(spool), policy).inspect(
            {"review"}, now=at, persist=True
        )["review"]
        assert result.incident_count == burst + 1
        assert result.state == ("held" if burst == 2 else "deferred")
    guard = ThreadGuard(AgentMailStore(spool), policy)
    later = NOW + timedelta(days=7)
    assert guard.inspect({"review"}, now=later)["review"].state == "held"
    guard.resume("review", now=later)
    assert guard.inspect({"review"}, now=later)["review"].state == "ready"


def test_old_incidents_age_out_and_read_only_checks_do_not_write(spool: Path) -> None:
    guard = ThreadGuard(AgentMailStore(spool), GuardPolicy(limit=2))
    for burst in range(4):
        at = NOW + timedelta(days=burst)
        for n in range(2):
            add(spool, f"burst-{burst}-{n}", at)
        assert guard.inspect({"review"}, now=at, persist=True)["review"].incident_count == 1
    files = {p: p.read_bytes() for p in spool.rglob("*.json")}
    guard.inspect({"review"}, now=NOW + timedelta(days=4))
    assert files == {p: p.read_bytes() for p in spool.rglob("*.json")}


def test_incomplete_scan_fails_closed(spool: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = AgentMailStore(spool)

    def broken(**kwargs: object) -> object:
        raise OSError("unreadable archive")

    monkeypatch.setattr(store, "iter_message_paths", broken)
    with pytest.raises(StoreError, match="thread scan"):
        ThreadGuard(store).inspect({"review"}, now=NOW)


def test_owned_role_skips_deferred_thread_but_can_finish_current_work(
    spool: Path, live_process: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_mail.models import AgentId
    from agent_mail.services import MailOperations, OperationError
    from agent_mail.session_notifications import pending_hints
    from agent_mail.status import StatusEngine

    monkeypatch.setattr("agent_mail.services.utc_now", lambda: NOW)
    monkeypatch.setattr("agent_mail.status.utc_now", lambda: NOW)
    monkeypatch.setattr("agent_mail.thread_guard.utc_now", lambda: NOW)
    operations = MailOperations(AgentMailStore(spool))
    agent = AgentId.parse("codex/reviewer")
    (spool / "receiver" / "inbox").mkdir(parents=True)
    operations.role_acquire("receiver", "reviewer", agent, process=live_process)
    inbox = spool / "receiver" / "roles" / "reviewer" / "inbox"
    write_message(
        inbox,
        "current",
        to="receiver",
        to_role="reviewer",
        thread="review",
        delivered_at=(NOW - timedelta(minutes=1)).isoformat(),
    )
    operations.claim("current", agent, now=NOW)
    for n in range(19):
        add(spool, f"archived-{n}", NOW)
    write_message(
        inbox,
        "blocked",
        to="receiver",
        to_role="reviewer",
        thread="review",
        delivered_at=NOW.isoformat(),
    )
    write_message(
        inbox,
        "independent",
        to="receiver",
        to_role="reviewer",
        thread="fresh",
        delivered_at=NOW.isoformat(),
    )
    with pytest.raises(OperationError, match=r"thread.*deferred"):
        operations.claim("blocked", agent, now=NOW)
    hints = pending_hints(StatusEngine(operations.store), "receiver", agent)
    assert [hint["message_id"] for hint in hints.values()] == ["independent"]
    assert operations.claim_next("receiver", "reviewer", agent).stem == "independent"
    assert operations.claim_next("receiver", "reviewer", agent) is None
    deferred = operations.deferred_threads("receiver", "reviewer")
    assert list(deferred) == ["review"]
    assert deferred["review"]["state"] == "deferred"
    operations.archive("current", agent)
    assert operations.store.find_message("current").status == "done"


def test_delivery_receipt_and_status_expose_the_same_deferral(
    spool: Path, live_process: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_mail.cli import delivery_payload
    from agent_mail.config import Configuration
    from agent_mail.mcp_server import message_payload
    from agent_mail.models import AgentId
    from agent_mail.services import MailOperations
    from agent_mail.status import StatusEngine

    Configuration().write({"schema": 1, "wake": {"exchanges_per_thread": 2}})
    monkeypatch.setattr("agent_mail.thread_guard.utc_now", lambda: NOW)
    (spool / "receiver" / "inbox").mkdir(parents=True)
    operations = MailOperations(AgentMailStore(spool))
    sender = AgentId.parse("codex/sender")
    operations.role_acquire("receiver", "default", sender, process=live_process)
    for _ in range(2):
        path = operations.send(
            from_project="receiver",
            to="receiver#default",
            sender=sender,
            sender_role="default",
            body="review",
            thread="review",
            now=NOW,
        )
    cli = delivery_payload(operations.store, path)
    mcp = message_payload(operations.store, path.stem, event="delivered")
    assert cli["delivery"] == mcp["delivery"]
    assert cli["delivery"]["state"] == "deferred"
    assert cli["delivery"]["retry_at"] == (NOW + timedelta(minutes=30)).isoformat()
    statuses = StatusEngine(operations.store).snapshot(now=NOW)
    assert all(item.disposition == "deferred" for item in statuses)
    assert all(item.thread_guard["incident_count"] == 1 for item in statuses)


def test_legacy_migration_preserves_crash_and_manual_holds(spool: Path) -> None:
    from agent_mail.services import MailOperations

    (spool / "receiver" / "inbox").mkdir(parents=True)
    operations = MailOperations(AgentMailStore(spool))
    for role, reason in (
        ("reviewer", "exchanges-per-thread"),
        ("qa", "wakes-per-role-per-hour"),
        ("default", "message-requeued"),
        ("po", "operator"),
    ):
        (spool / "receiver" / "roles" / role).mkdir(parents=True)
        operations.role_suspend("receiver", role, reason=reason, detail="existing", now=NOW)
    assert operations.migrate_loop_suspensions(now=NOW) == ["receiver#qa", "receiver#reviewer"]
    assert operations.store.role_suspension("receiver", "default").reason == "message-requeued"
    assert operations.store.role_suspension("receiver", "po").reason == "operator"
    assert operations.migrate_loop_suspensions(now=NOW) == []
    assert [event.event for event in operations.store.wake_events("receiver", "reviewer")] == [
        "suspended",
        "guard-migrated",
    ]


def test_corrupt_thread_state_does_not_block_independent_work(spool: Path) -> None:
    guard = ThreadGuard(AgentMailStore(spool))
    guard.resume("review", now=NOW)
    guard._path("review").write_text(
        '{"schema":1,"thread":"review","held":false,"incidents":[null],'
        '"retry_at":null,"resumed_at":null}',
        encoding="utf-8",
    )
    result = guard.inspect({"review", "independent"}, now=NOW, persist=True)
    assert result["review"].state == "held"
    assert "unreadable" in result["review"].reason
    assert result["independent"].state == "ready"


def test_archive_cache_reuses_unchanged_mail_and_detects_changes(
    spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add(spool, "old", NOW - timedelta(days=1))
    store = AgentMailStore(spool)
    guard = ThreadGuard(store, GuardPolicy(limit=1))
    assert guard.inspect({"review"}, now=NOW)["review"].state == "ready"
    parsed = []
    original = store.parse_message

    def recording(*args: object, **kwargs: object) -> object:
        parsed.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "parse_message", recording)
    assert guard.inspect({"review"}, now=NOW)["review"].state == "ready"
    assert parsed == []
    add(spool, "old", NOW)
    assert guard.inspect({"review"}, now=NOW)["review"].state == "deferred"
    assert len(parsed) == 1
    (spool / "receiver" / "archive" / "old.md").unlink()
    assert guard.inspect({"review"}, now=NOW)["review"].state == "ready"


def test_wake_rechecks_thread_after_planning(spool: Path) -> None:
    from agent_mail.services import MailOperations, OperationError

    store = AgentMailStore(spool)
    (spool / "receiver" / "roles" / "reviewer").mkdir(parents=True)
    for n in range(20):
        add(spool, f"burst-{n}", NOW)
    operations = MailOperations(store)
    with pytest.raises(OperationError, match=r"thread.*deferred"):
        operations.wake_begin(
            "receiver",
            "reviewer",
            spawn_token="wake",
            ttl_seconds=180,
            trigger="agent-mail:receiver#reviewer:burst-0",
            now=NOW,
        )
    assert store.wake_marker("receiver", "reviewer") is None


def test_concurrent_checks_record_one_incident(spool: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    for n in range(20):
        add(spool, f"burst-{n}", NOW)

    def check() -> int:
        return (
            ThreadGuard(AgentMailStore(spool))
            .inspect({"review"}, now=NOW, persist=True)["review"]
            .incident_count
        )

    with ThreadPoolExecutor(max_workers=4) as workers:
        assert list(workers.map(lambda _: check(), range(8))) == [1] * 8
    assert check() == 1


def test_direct_takeover_cannot_bypass_a_thread_guard(spool: Path) -> None:
    from agent_mail.models import AgentId
    from agent_mail.services import MailOperations, OperationError

    for n in range(20):
        add(spool, f"burst-{n}", NOW)
    write_message(
        spool / "receiver" / "agents" / "codex" / "other" / "inbox",
        "direct",
        to="receiver",
        to_agent="codex/other",
        thread="review",
        delivered_at=NOW.isoformat(),
    )
    operations = MailOperations(AgentMailStore(spool))
    with pytest.raises(OperationError, match=r"thread.*deferred"):
        operations.takeover("direct", AgentId.parse("codex/reviewer"), approved=True, now=NOW)
    assert operations.store.find_message("direct").location.kind.value == "agent"
