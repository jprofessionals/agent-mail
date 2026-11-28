from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_mail.cli import parser, run
from agent_mail.liveness import OwnerProcess
from agent_mail.models import AgentId
from agent_mail.services import MailOperations, OperationError
from agent_mail.store import AgentMailStore, ParseError

NOW = datetime(2026, 9, 18, 20, 0, tzinfo=UTC)
AGENT = AgentId.parse("codex/woken")
OPERATOR = AgentId.parse("claude/operator")


def service(spool: Path) -> MailOperations:
    return MailOperations(AgentMailStore(spool))


def role_dir(spool: Path) -> Path:
    path = spool / "receiver" / "roles" / "reviewer"
    (path / "inbox").mkdir(parents=True, exist_ok=True)
    return path


def test_marker_round_trip_and_in_flight_guard(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)

    marker = operations.wake_begin(
        "receiver", "reviewer", spawn_token="t1", trigger="agent-mail:x", ttl_seconds=180, now=NOW
    )

    assert operations.store.wake_marker("receiver", "reviewer") == marker
    assert marker.expires_at() == NOW + timedelta(seconds=180)
    with pytest.raises(OperationError, match="in flight"):
        operations.wake_begin(
            "receiver", "reviewer", spawn_token="t2", trigger="x", ttl_seconds=180, now=NOW
        )
    later = NOW + timedelta(seconds=181)
    operations.wake_begin(
        "receiver", "reviewer", spawn_token="t3", trigger="x", ttl_seconds=180, now=later
    )
    events = [event.event for event in operations.store.wake_events("receiver", "reviewer")]
    assert events == ["wake", "wake"]


def test_wake_end_only_removes_its_own_marker(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)
    operations.wake_begin(
        "receiver", "reviewer", spawn_token="t1", trigger="x", ttl_seconds=180, now=NOW
    )

    assert not operations.wake_end(
        "receiver", "reviewer", spawn_token="other", event="marker-cleared", now=NOW
    )
    assert operations.wake_end(
        "receiver", "reviewer", spawn_token="t1", event="marker-cleared", now=NOW
    )
    assert operations.store.wake_marker("receiver", "reviewer") is None
    assert operations.store.wake_events("receiver", "reviewer")[-1].event == "marker-cleared"


def test_wake_refuses_owned_and_suspended_roles(
    make_project: object, spool: Path, live_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)
    operations.role_suspend(
        "receiver", "reviewer", reason="wakes-per-role-per-hour", detail="12 wakes", now=NOW
    )
    with pytest.raises(OperationError, match="suspended"):
        operations.wake_begin(
            "receiver", "reviewer", spawn_token="t", trigger="x", ttl_seconds=180, now=NOW
        )
    operations.role_resume("receiver", "reviewer", agent=OPERATOR, now=NOW)
    operations.role_acquire("receiver", "reviewer", AGENT, process=live_process)
    with pytest.raises(OperationError, match="owner"):
        operations.wake_begin(
            "receiver", "reviewer", spawn_token="t", trigger="x", ttl_seconds=180, now=NOW
        )


def test_suspension_is_explicit_and_only_a_human_resumes(
    make_project: object, spool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)
    suspension = operations.role_suspend(
        "receiver",
        "reviewer",
        reason="exchanges-per-thread",
        detail="thread t has 20 messages (limit 20)",
        thread="t",
        now=NOW,
    )

    assert operations.store.role_suspension("receiver", "reviewer") == suspension
    args = parser().parse_args(
        ["--root", str(spool), "role", "resume", "reviewer", "--project", "receiver",
         "--agent-id", str(OPERATOR)]
    )  # fmt: skip
    assert run(args) == 0
    assert operations.store.role_suspension("receiver", "reviewer") is None
    last = operations.store.wake_events("receiver", "reviewer")[-1]
    assert (last.event, last.detail) == ("resumed", str(OPERATOR))
    with pytest.raises(OperationError, match="not suspended"):
        operations.role_resume("receiver", "reviewer", agent=OPERATOR, now=NOW)


def test_acquire_records_the_spawn_token(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = service(spool)

    operations.role_acquire("receiver", "reviewer", AGENT, spawn_token="t1")

    owner = operations.store.role_owner("receiver", "reviewer")
    assert owner is not None and owner.spawn_token == "t1"


def test_acquire_with_the_markers_token_clears_the_marker(
    make_project: object, spool: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)
    operations.wake_begin(
        "receiver", "reviewer", spawn_token="t1", trigger="x", ttl_seconds=180, now=NOW
    )

    operations.role_acquire("receiver", "reviewer", AGENT, spawn_token="t1", now=NOW)

    assert operations.store.wake_marker("receiver", "reviewer") is None
    assert operations.store.wake_events("receiver", "reviewer")[-1].event == "marker-cleared"


def test_acquire_with_another_token_keeps_the_marker(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)
    operations.wake_begin(
        "receiver", "reviewer", spawn_token="t1", trigger="x", ttl_seconds=180, now=NOW
    )

    operations.role_acquire("receiver", "reviewer", AGENT, now=NOW)

    assert operations.store.wake_marker("receiver", "reviewer") is not None


def test_malformed_wake_log_lines_are_skipped(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    path = role_dir(spool)
    (path / "wake-log.jsonl").write_text(
        'not json\n[1]\n{"event": "wake", "at": "garbage"}\n'
        '{"event": "wake", "at": "2026-09-18T20:00:00Z"}\n',
        encoding="utf-8",
    )

    events = service(spool).store.wake_events("receiver", "reviewer")

    assert [event.event for event in events] == ["wake"]


@pytest.mark.parametrize(
    "content",
    [
        "- not a mapping\n",
        "spawn_token: t1\ncreated_at: 2026-09-18T20:00:00Z\ntrigger: x\n",
        "spawn_token: t1\ncreated_at: 2026-09-18T20:00:00Z\nttl_seconds: soon\ntrigger: x\n",
        "spawn_token: t1\ncreated_at: nonsense\nttl_seconds: 180\ntrigger: x\n",
        "spawn_token: 7\ncreated_at: 2026-09-18T20:00:00Z\nttl_seconds: 180\ntrigger: x\n",
        "spawn_token: [unclosed\n",
        "spawn_token: t1\ncreated_at: 2026-09-18T20:00:00Z\nttl_seconds: 99999999999999\n"
        "trigger: x\n",
    ],
)
def test_corrupt_wake_marker_is_a_parse_error(
    make_project: object, spool: Path, content: str
) -> None:
    make_project("receiver")  # type: ignore[operator]
    (role_dir(spool) / "wake.yaml").write_text(content, encoding="utf-8")

    with pytest.raises(ParseError):
        service(spool).store.wake_marker("receiver", "reviewer")


@pytest.mark.parametrize(
    "content",
    [
        "just a string\n",
        "reason: r\nsuspended_at: 2026-09-18T20:00:00Z\n",
        "reason: r\ndetail: d\nsuspended_at: 12\n",
        "reason: r\ndetail: d\nsuspended_at: 2026-09-18T20:00:00Z\nthread: 5\n",
    ],
)
def test_corrupt_suspension_is_a_parse_error(
    make_project: object, spool: Path, content: str
) -> None:
    make_project("receiver")  # type: ignore[operator]
    (role_dir(spool) / "suspended.yaml").write_text(content, encoding="utf-8")

    with pytest.raises(ParseError):
        service(spool).store.role_suspension("receiver", "reviewer")


def test_a_corrupt_marker_never_blocks_a_claim(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    (role_dir(spool) / "wake.yaml").write_text("- junk\n", encoding="utf-8")

    service(spool).role_acquire("receiver", "reviewer", AGENT, spawn_token="t1", now=NOW)

    owner = service(spool).store.role_owner("receiver", "reviewer")
    assert owner is not None and owner.spawn_token == "t1"


def test_resume_clears_a_corrupt_suspension(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    (role_dir(spool) / "suspended.yaml").write_text("- junk\n", encoding="utf-8")
    operations = service(spool)

    operations.role_resume("receiver", "reviewer", agent=OPERATOR, now=NOW)

    assert not (role_dir(spool) / "suspended.yaml").exists()
    last = operations.store.wake_events("receiver", "reviewer")[-1]
    assert (last.event, last.detail) == ("resumed", f"{OPERATOR} (corrupt suspension)")


def test_resume_removes_a_corrupt_marker(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    (role_dir(spool) / "wake.yaml").write_text("- junk\n", encoding="utf-8")
    operations = service(spool)

    operations.role_resume("receiver", "reviewer", agent=OPERATOR, now=NOW)

    assert not (role_dir(spool) / "wake.yaml").exists()
    last = operations.store.wake_events("receiver", "reviewer")[-1]
    assert (last.event, last.detail) == (
        "marker-cleared",
        f"corrupt marker removed by {OPERATOR}",
    )
    with pytest.raises(OperationError, match="not suspended"):
        operations.role_resume("receiver", "reviewer", agent=OPERATOR, now=NOW)


def test_resume_repairs_a_corrupt_suspension_and_marker_together(
    make_project: object, spool: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    path = role_dir(spool)
    (path / "suspended.yaml").write_text("reason: [\n", encoding="utf-8")
    (path / "wake.yaml").write_text("ttl_seconds: soon\n", encoding="utf-8")
    operations = service(spool)

    operations.role_resume("receiver", "reviewer", agent=OPERATOR, now=NOW)

    assert not (path / "suspended.yaml").exists()
    assert not (path / "wake.yaml").exists()
    events = [event.event for event in operations.store.wake_events("receiver", "reviewer")]
    assert sorted(events) == ["marker-cleared", "resumed"]
    operations.wake_begin(
        "receiver", "reviewer", spawn_token="t", trigger="x", ttl_seconds=180, now=NOW
    )


def test_resume_keeps_a_valid_marker(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)
    operations.wake_begin(
        "receiver", "reviewer", spawn_token="t1", trigger="x", ttl_seconds=180, now=NOW
    )
    operations.role_suspend("receiver", "reviewer", reason="r", detail="d", now=NOW)

    operations.role_resume("receiver", "reviewer", agent=OPERATOR, now=NOW)

    assert operations.store.wake_marker("receiver", "reviewer") is not None


@pytest.mark.parametrize(
    ("spawn_token", "trigger", "ttl_seconds"),
    [("", "x", 180), ("t", "", 180), ("t", "x", 0), ("t", "x", -5)],
)
def test_wake_begin_rejects_invalid_input(
    make_project: object, spool: Path, spawn_token: str, trigger: str, ttl_seconds: int
) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)

    with pytest.raises(OperationError):
        operations.wake_begin(
            "receiver",
            "reviewer",
            spawn_token=spawn_token,
            trigger=trigger,
            ttl_seconds=ttl_seconds,
            now=NOW,
        )
    assert not (role_dir(spool) / "wake.yaml").exists()
    assert operations.store.wake_events("receiver", "reviewer") == []


@pytest.mark.parametrize(
    ("reason", "detail", "thread"),
    [("", "d", None), ("r", "", None), ("r", "d", "")],
)
def test_role_suspend_rejects_invalid_input(
    make_project: object, spool: Path, reason: str, detail: str, thread: str | None
) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)

    with pytest.raises(OperationError):
        operations.role_suspend(
            "receiver", "reviewer", reason=reason, detail=detail, thread=thread, now=NOW
        )
    assert not (role_dir(spool) / "suspended.yaml").exists()


def test_wake_begin_wakes_a_role_whose_owner_died(
    make_project: object, spool: Path, dead_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)
    operations.role_acquire("receiver", "reviewer", AGENT, process=dead_process)

    marker = operations.wake_begin(
        "receiver", "reviewer", spawn_token="t", trigger="x", ttl_seconds=180, now=NOW
    )

    assert operations.store.wake_marker("receiver", "reviewer") == marker


def test_wake_begin_refuses_an_owner_of_unknown_liveness(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    role_dir(spool)
    operations = service(spool)
    operations.role_acquire("receiver", "reviewer", AGENT)

    with pytest.raises(OperationError, match="owner"):
        operations.wake_begin(
            "receiver", "reviewer", spawn_token="t", trigger="x", ttl_seconds=180, now=NOW
        )
    assert operations.store.wake_marker("receiver", "reviewer") is None
