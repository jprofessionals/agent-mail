from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agent_mail import services
from agent_mail.registry import ProjectRegistry
from agent_mail.services import MailOperations
from agent_mail.store import AgentMailStore
from agent_mail.wake import WAKES_PER_HOUR, WakeConfig
from tests.test_status import write_message
from tests.test_wake import NOW, mail, plan


@pytest.fixture
def world(make_project: Any, spool: Path, tmp_path: Path) -> Iterator[MailOperations]:
    make_project("receiver")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    yield MailOperations(AgentMailStore(spool))


def log_path(spool: Path) -> Path:
    return spool / "receiver" / "roles" / "reviewer" / "wake-log.jsonl"


def entry(event: str, at: datetime, detail: str | None = None) -> str:
    line: dict[str, str] = {"event": event, "at": at.isoformat().replace("+00:00", "Z")}
    if detail is not None:
        line["detail"] = detail
    return json.dumps(line, sort_keys=True)


def logged(spool: Path) -> list[tuple[str, str | None]]:
    lines = log_path(spool).read_text(encoding="utf-8").splitlines()
    return [(json.loads(line)["event"], json.loads(line).get("detail")) for line in lines]


def seed(spool: Path, lines: list[str]) -> None:
    path = log_path(spool)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")


def old_padding(count: int, *, at: datetime) -> list[str]:
    return [entry("spawned", at, "x" * 200 + str(n)) for n in range(count)]


def test_a_log_over_the_limit_is_compacted_on_append(world: MailOperations, spool: Path) -> None:
    ancient = NOW - timedelta(days=10)
    lines = [
        entry("resumed", ancient - timedelta(days=1), "first"),
        *old_padding(700, at=ancient),
        entry("resumed", NOW - timedelta(days=5), "last"),
        *old_padding(700, at=ancient),
        "{torn line",
        entry("wake", NOW - timedelta(hours=47), "recent-47h"),
        entry("wake", NOW - timedelta(minutes=30), "recent-30m"),
    ]
    seed(spool, lines)
    assert log_path(spool).stat().st_size > services.WAKE_LOG_MAX_BYTES

    world.record_wake_event("receiver", "reviewer", event="spawned", detail="new", now=NOW)

    assert logged(spool) == [
        ("resumed", "last"),
        ("wake", "recent-47h"),
        ("wake", "recent-30m"),
        ("spawned", "new"),
    ]
    assert log_path(spool).stat().st_size < services.WAKE_LOG_MAX_BYTES
    assert not log_path(spool).with_suffix(".jsonl.tmp").exists()


def test_a_log_under_the_limit_is_left_alone(world: MailOperations, spool: Path) -> None:
    seed(spool, ["{torn line", entry("wake", NOW - timedelta(days=30), "old")])

    world.record_wake_event("receiver", "reviewer", event="spawned", now=NOW)

    lines = log_path(spool).read_text(encoding="utf-8").splitlines()
    assert lines[0] == "{torn line"
    assert len(lines) == 3


def test_a_failed_compaction_never_fails_the_append(
    world: MailOperations, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(spool, old_padding(10, at=NOW - timedelta(days=10)))
    monkeypatch.setattr(services, "WAKE_LOG_MAX_BYTES", 100)

    def broken_replace(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(services.os, "replace", broken_replace)

    world.record_wake_event("receiver", "reviewer", event="spawned", detail="new", now=NOW)

    assert len(logged(spool)) == 11
    assert logged(spool)[-1] == ("spawned", "new")
    assert not log_path(spool).with_suffix(".jsonl.tmp").exists()


def test_the_loop_caps_decide_the_same_after_compaction(
    world: MailOperations, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mail(spool, "reviewer", "pending", thread="ping-pong")
    for n in range(3):
        write_message(
            spool / "receiver" / "archive",
            f"old-{n}",
            protocol=3,
            from_agent="codex/requester",
            to="receiver",
            status="done",
            thread="ping-pong",
            delivered_at=(NOW - timedelta(days=4)).isoformat(),
        )
    for n in range(20):
        world.record_wake_event(
            "receiver", "reviewer", event="wake", now=NOW - timedelta(days=6, minutes=n)
        )
    # The only resume is older than retention; hourly/crash reset history survives.
    world.record_wake_event("receiver", "reviewer", event="resumed", now=NOW - timedelta(days=3))
    for n in range(3):
        world.record_wake_event(
            "receiver", "reviewer", event="wake", now=NOW - timedelta(minutes=10 + n)
        )
    configs = [
        WakeConfig(exchanges_per_thread=4),
        WakeConfig(exchanges_per_thread=4, wakes_per_role_per_hour=3),
    ]
    before = [plan(world, config) for config in configs]
    assert before[0].suspensions == ()
    assert [w.role for w in before[0].wakes] == ["reviewer"]
    assert before[1].suspensions == ()
    assert [s.reason for s in before[1].rate_limited] == [WAKES_PER_HOUR]
    lines_before = len(logged(spool))

    monkeypatch.setattr(services, "WAKE_LOG_MAX_BYTES", 1)
    world.record_wake_event("receiver", "reviewer", event="spawned", now=NOW)

    assert len(logged(spool)) < lines_before
    assert [event for event, _ in logged(spool)] == ["resumed", "wake", "wake", "wake", "spawned"]
    assert [plan(world, config) for config in configs] == before

    # Old thread mail no longer needs a role resume to remain eligible.
    seed(spool, [])
    assert [w.role for w in plan(world, configs[0]).wakes] == ["reviewer"]
