from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_mail.liveness import OwnerProcess
from agent_mail.models import AgentId, QueueLocation
from agent_mail.registry import ProjectRegistry
from agent_mail.services import MailOperations
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore
from agent_mail.templates import load_template
from agent_mail.wake import (
    MESSAGE_REQUEUED,
    WAKES_PER_HOUR,
    PassPlan,
    WakeConfig,
    build_charter,
    mint_agent_id,
    plan_wakes,
)
from tests.test_status import write_message

NOW = datetime(2026, 9, 18, 21, 0, tzinfo=UTC)


@pytest.fixture
def world(make_project: object, spool: Path, tmp_path: Path) -> Iterator[MailOperations]:
    make_project("receiver")  # type: ignore[operator]
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    yield MailOperations(AgentMailStore(spool))


def mail(spool: Path, role: str, message_id: str, *, thread: str = "thread-1") -> None:
    write_message(
        spool / "receiver" / "roles" / role / "inbox",
        message_id,
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role=role,
        thread=thread,
        delivered_at=(NOW - timedelta(minutes=5)).isoformat(),
    )


def plan(
    operations: MailOperations, config: WakeConfig | None = None, now: datetime = NOW
) -> PassPlan:
    engine = StatusEngine(operations.store)
    tokens = iter(f"token-{n}" for n in range(100))
    return plan_wakes(
        operations.store,
        engine.snapshot(now=now),
        config or WakeConfig(),
        now,
        new_token=lambda: next(tokens),
    )


def test_one_wake_per_role_however_much_mail(world: MailOperations, spool: Path) -> None:
    for n in range(5):
        mail(spool, "reviewer", f"m{n}")

    result = plan(world)

    assert [(w.project, w.role) for w in result.wakes] == [("receiver", "reviewer")]
    request = result.wakes[0]
    assert request.trigger.startswith("agent-mail:receiver#reviewer:")
    assert request.idle_timeout is None
    assert "open_session" in request.charter


def test_live_marker_blocks_and_stale_marker_expires(world: MailOperations, spool: Path) -> None:
    mail(spool, "reviewer", "m1")
    world.wake_begin(
        "receiver", "reviewer", spawn_token="old", trigger="x", ttl_seconds=180, now=NOW
    )

    assert plan(world).wakes == ()

    later = NOW + timedelta(seconds=200)
    result = plan(world, now=later)
    assert [m.spawn_token for m in result.expired_markers] == ["old"]
    assert len(result.wakes) == 1


def test_a_live_woken_owner_counts_against_the_concurrency_cap(
    world: MailOperations, spool: Path, live_process: OwnerProcess
) -> None:
    mail(spool, "qa", "m1")
    world.role_acquire(
        "receiver",
        "reviewer",
        AgentId.parse("codex/woken"),
        process=live_process,
        spawn_token="t1",
    )

    assert plan(world, WakeConfig(max_concurrent_wakes=1)).wakes == ()
    assert len(plan(world, WakeConfig(max_concurrent_wakes=2)).wakes) == 1


def test_dead_letters_suspended_and_owned_roles_are_not_woken(
    world: MailOperations, spool: Path, live_process: OwnerProcess
) -> None:
    mail(spool, "reveiwer", "typo")
    mail(spool, "qa", "suspended")
    mail(spool, "reviewer", "owned")
    world.role_suspend("receiver", "qa", reason=WAKES_PER_HOUR, detail="x", now=NOW)
    world.role_acquire("receiver", "reviewer", AgentId.parse("codex/busy"), process=live_process)

    assert plan(world).wakes == ()


def test_concurrency_cap_defers_the_rest(world: MailOperations, spool: Path) -> None:
    for role in ("reviewer", "qa", "brainstormer"):
        mail(spool, role, f"to-{role}")

    result = plan(world, WakeConfig(max_concurrent_wakes=2))

    assert len(result.wakes) == 2
    assert len(result.deferred) == 1


def test_hourly_cap_defers_and_recovers(world: MailOperations, spool: Path) -> None:
    mail(spool, "reviewer", "m1")
    for n in range(3):
        world.record_wake_event(
            "receiver", "reviewer", event="wake", now=NOW - timedelta(minutes=10 + n)
        )

    result = plan(world, WakeConfig(wakes_per_role_per_hour=3))

    assert result.wakes == ()
    assert result.suspensions == ()
    assert [(s.role, s.reason) for s in result.rate_limited] == [("reviewer", WAKES_PER_HOUR)]
    retry = datetime.fromisoformat(result.rate_limited[0].retry_at)
    assert retry == NOW + timedelta(minutes=48)
    assert len(plan(world, WakeConfig(wakes_per_role_per_hour=3), now=retry).wakes) == 1


def test_wakes_before_a_resume_do_not_count(world: MailOperations, spool: Path) -> None:
    mail(spool, "reviewer", "m1")
    for n in range(3):
        world.record_wake_event(
            "receiver", "reviewer", event="wake", now=NOW - timedelta(minutes=10 + n)
        )
    world.record_wake_event("receiver", "reviewer", event="resumed", now=NOW - timedelta(minutes=5))

    assert len(plan(world, WakeConfig(wakes_per_role_per_hour=3)).wakes) == 1


def test_thread_cap_counts_every_message_in_the_thread(world: MailOperations, spool: Path) -> None:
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
            delivered_at=(NOW - timedelta(minutes=10)).isoformat(),
        )

    result = plan(world, WakeConfig(exchanges_per_thread=4))

    assert result.wakes == ()
    assert result.suspensions == ()
    mail(spool, "reviewer", "independent", thread="fresh")
    assert plan(world, WakeConfig(exchanges_per_thread=4)).wakes[0].trigger.endswith(":independent")


def test_grace_passes_the_idle_timeout(
    world: MailOperations, spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_mail.config import Configuration

    path = tmp_path / "config.yaml"
    Configuration(path).write({"schema": 1, "roles": {"reviewer": {"lifecycle": "grace"}}})
    monkeypatch.setenv("AGENT_MAIL_CONFIG", str(path))
    world.store.config = Configuration(path)
    roles = tmp_path / "checkout" / ".agent-mail" / "roles"
    roles.mkdir(parents=True)
    (roles / "reviewer.yaml").write_text("lifecycle: grace\n", encoding="utf-8")
    mail(spool, "reviewer", "m1")

    request = plan(world, WakeConfig(default_idle_timeout="15m")).wakes[0]

    assert request.idle_timeout == "15m"


def test_each_wake_mints_an_identity_and_the_charter_names_the_exact_call(
    world: MailOperations, spool: Path
) -> None:
    mail(spool, "reviewer", "m1")

    request = plan(world).wakes[0]

    assert request.spawn_token == "token-0"
    assert request.agent_id == "codex/wake-token-0"
    assert (
        'open_session(role="reviewer", acquire=true, project="receiver", '
        'agent_id="codex/wake-token-0", spawn_token="token-0")'
    ) in request.charter
    assert "once more without agent_id" in request.charter


def test_minted_identity_uses_the_first_twelve_token_characters() -> None:
    assert mint_agent_id("claude", "0123456789abcdef") == "claude/wake-0123456789ab"
    AgentId.parse(mint_agent_id("codex", "a" * 32))
    with pytest.raises(ValueError):
        mint_agent_id("codex", "not a token")
    with pytest.raises(ValueError):
        mint_agent_id("Bad Tool", "abc")


def test_charter_carries_plumbing_once_and_the_role_prompt(tmp_path: Path) -> None:
    template = load_template(tmp_path, "reviewer")
    assert template is not None

    charter = build_charter(
        "receiver", "reviewer", template, agent_id="codex/wake-t", spawn_token="t"
    )

    assert 'role="reviewer"' in charter
    assert "Never retry" in charter
    assert "the Agent Mail MCP tools" in charter
    assert "agent-mail MCP" not in charter and "agent_mail" not in charter
    assert "Never call release on a message" in charter
    assert 'finish it with status="rejected"' in charter
    assert "release_role" in charter
    assert "Do not wait for new mail" in charter
    assert "never edit Agent Mail's spool files" in charter
    assert template.prompt in charter


def test_charter_tells_a_woken_session_its_differing_wake_identity_is_no_fault(
    tmp_path: Path,
) -> None:
    template = load_template(tmp_path, "reviewer")
    assert template is not None

    charter = build_charter(
        "receiver", "reviewer", template, agent_id="codex/wake-t", spawn_token="t"
    )
    collapsed = " ".join(charter.split())

    assert "If the first call succeeds, codex/wake-t is your signature for this run" in collapsed
    assert "after that one call without agent_id, your session's own identity is" in collapsed
    assert "differs from the id SessionStart reported" in collapsed
    assert "not a fault: do not report or disclose it" in collapsed
    assert "The same goes for notifications state waiting-for-session" in collapsed


def test_an_unloadable_template_skips_only_that_role(
    world: MailOperations, spool: Path, tmp_path: Path
) -> None:
    mail(spool, "reviewer", "m1")
    mail(spool, "qa", "m2")
    snapshot = StatusEngine(world.store).snapshot(now=NOW)
    roles = tmp_path / "checkout" / ".agent-mail" / "roles"
    roles.mkdir(parents=True)
    (roles / "qa.yaml").write_text("lifecycle: forever\n", encoding="utf-8")

    result = plan_wakes(world.store, snapshot, WakeConfig(), NOW, new_token=lambda: "t")

    assert [w.role for w in result.wakes] == ["reviewer"]


def test_corrupt_wake_marker_blocks_only_that_role(world: MailOperations, spool: Path) -> None:
    mail(spool, "reviewer", "m1")
    mail(spool, "qa", "m2")
    (spool / "receiver" / "roles" / "qa" / "wake.yaml").write_text("{not: [", encoding="utf-8")

    assert [w.role for w in plan(world).wakes] == ["reviewer"]


def test_an_incomplete_thread_scan_wakes_nothing(
    world: MailOperations, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mail(spool, "reviewer", "m1")
    mail(spool, "reviewer", "m2")
    snapshot = StatusEngine(world.store).snapshot(now=NOW)
    original = world.store.iter_message_paths

    def broken(**kwargs: bool) -> Iterator[tuple[Path, QueueLocation]]:
        paths = original(**kwargs)
        yield next(paths)
        raise OSError("directory vanished")

    monkeypatch.setattr(world.store, "iter_message_paths", broken)

    result = plan_wakes(world.store, snapshot, WakeConfig(), NOW, new_token=lambda: "t")

    assert result.wakes == ()
    assert result.suspensions == ()
    assert result.deferred == ()
    assert [(c.role, reason) for c, reason in result.unreadable] == [
        ("reviewer", "thread scan incomplete: directory vanished")
    ]


def test_an_unlistable_project_wakes_nothing(
    world: MailOperations, spool: Path, make_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("other")  # type: ignore[operator]
    mail(spool, "reviewer", "m1")
    snapshot = StatusEngine(world.store).snapshot(now=NOW)
    original = world.store.roles

    def roles(project: str) -> list[str]:
        if project == "other":
            raise OSError("permission denied")
        return original(project)

    monkeypatch.setattr(world.store, "roles", roles)

    result = plan_wakes(world.store, snapshot, WakeConfig(), NOW, new_token=lambda: "t")

    assert result.wakes == ()
    assert result.deferred == ()
    assert [(c.role, reason) for c, reason in result.unreadable] == [
        ("reviewer", "roles unlistable, concurrency unknown")
    ]


def test_a_live_marker_counts_toward_the_global_cap(world: MailOperations, spool: Path) -> None:
    mail(spool, "reviewer", "m1")
    (spool / "receiver" / "roles" / "qa").mkdir(parents=True)
    world.wake_begin("receiver", "qa", spawn_token="q", trigger="x", ttl_seconds=180, now=NOW)

    result = plan(world, WakeConfig(max_concurrent_wakes=1))

    assert result.wakes == ()
    assert [c.role for c in result.deferred] == ["reviewer"]


def test_an_expired_marker_does_not_count(world: MailOperations, spool: Path) -> None:
    mail(spool, "reviewer", "m1")
    (spool / "receiver" / "roles" / "qa").mkdir(parents=True)
    world.wake_begin(
        "receiver",
        "qa",
        spawn_token="q",
        trigger="x",
        ttl_seconds=180,
        now=NOW - timedelta(seconds=200),
    )

    result = plan(world, WakeConfig(max_concurrent_wakes=1))

    assert [w.role for w in result.wakes] == ["reviewer"]
    assert [m.spawn_token for m in result.expired_markers] == ["q"]


def test_a_suspension_with_an_extreme_date_blocks_only_that_role(
    world: MailOperations, spool: Path
) -> None:
    mail(spool, "reviewer", "m1")
    mail(spool, "qa", "m2")
    snapshot = StatusEngine(world.store).snapshot(now=NOW)
    (spool / "receiver" / "roles" / "qa" / "suspended.yaml").write_text(
        "reason: x\ndetail: y\nsuspended_at: '0001-01-01T00:00:00+01:00'\n", encoding="utf-8"
    )

    result = plan_wakes(world.store, snapshot, WakeConfig(), NOW, new_token=lambda: "t")

    assert [w.role for w in result.wakes] == ["reviewer"]


def test_an_unverifiable_woken_owner_keeps_its_role_but_holds_no_slot(
    world: MailOperations, spool: Path, live_process: OwnerProcess
) -> None:
    """An owner woken before a reboot reads UNKNOWN forever and is never reaped;
    counting it would wedge the global cap for good."""
    mail(spool, "qa", "m1")
    mail(spool, "reviewer", "m2")
    mail(spool, "unpinned", "m3")
    world.role_acquire(
        "receiver",
        "reviewer",
        AgentId.parse("codex/old-boot"),
        process=replace(live_process, boot_id="another-boot"),
        spawn_token="t1",
    )
    world.role_acquire("receiver", "unpinned", AgentId.parse("codex/woken"), spawn_token="t2")

    result = plan(world, WakeConfig(max_concurrent_wakes=1))

    assert [w.role for w in result.wakes] == ["qa"]
    assert result.deferred == ()


def test_deferral_names_the_roles_holding_the_slots(
    world: MailOperations, spool: Path, live_process: OwnerProcess
) -> None:
    mail(spool, "qa", "m1")
    world.role_acquire(
        "receiver", "reviewer", AgentId.parse("codex/woken"), process=live_process, spawn_token="t"
    )
    (spool / "receiver" / "roles" / "brainstormer").mkdir(parents=True)
    world.wake_begin(
        "receiver", "brainstormer", spawn_token="b", trigger="x", ttl_seconds=180, now=NOW
    )

    result = plan(world, WakeConfig(max_concurrent_wakes=2))

    assert [c.role for c in result.deferred] == ["qa"]
    assert result.holders == ("receiver#brainstormer", "receiver#reviewer")


def test_a_resume_resets_the_thread_cap(world: MailOperations, spool: Path) -> None:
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
            delivered_at=(NOW - timedelta(minutes=10)).isoformat(),
        )
    config = WakeConfig(exchanges_per_thread=4)
    assert plan(world, config).wakes == ()

    from agent_mail.thread_guard import ThreadGuard

    ThreadGuard(world.store).resume("ping-pong", now=NOW)
    result = plan(world, config)

    assert result.suspensions == ()
    assert [w.role for w in result.wakes] == ["reviewer"]


def test_a_thread_spanning_two_projects_counts_both(
    world: MailOperations, spool: Path, make_project: object
) -> None:
    make_project("other")  # type: ignore[operator]
    mail(spool, "reviewer", "pending", thread="ping-pong")
    for n in range(3):
        write_message(
            spool / "other" / "archive",
            f"away-{n}",
            protocol=3,
            from_agent="codex/requester",
            to="other",
            status="done",
            thread="ping-pong",
            delivered_at=(NOW - timedelta(minutes=10)).isoformat(),
        )

    result = plan(world, WakeConfig(exchanges_per_thread=4))

    assert result.wakes == ()
    assert result.suspensions == ()


def reap_log(spool: Path, role: str, *requeued: tuple[str, ...], at: datetime = NOW) -> None:
    """Append owner-died reaps, as _reap_locked writes them, to a role's release log."""
    path = spool / "receiver" / "roles" / role / "release-log.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as log:
        for ids in requeued:
            line = {
                "event": "role-released",
                "reason": "owner-died",
                "released_at": at.isoformat().replace("+00:00", "Z"),
                "requeued": list(ids),
            }
            log.write(json.dumps(line) + "\n")


def test_a_message_requeued_by_repeated_reaps_suspends_its_role(
    world: MailOperations, spool: Path
) -> None:
    mail(spool, "reviewer", "poison")
    mail(spool, "reviewer", "fine")
    reap_log(spool, "reviewer", ("poison",), ("poison", "other"), ("poison",))

    result = plan(world)

    assert result.wakes == ()
    assert [(s.role, s.reason, s.detail) for s in result.suspensions] == [
        ("reviewer", MESSAGE_REQUEUED, "message poison requeued 3 times (limit 3)")
    ]


def test_real_reaps_feed_the_requeue_cap(
    world: MailOperations, spool: Path, dead_process: OwnerProcess
) -> None:
    mail(spool, "reviewer", "poison")
    for attempt in range(3):
        agent = AgentId.parse(f"codex/wake-{attempt}")
        world.role_acquire("receiver", "reviewer", agent, process=dead_process)
        assert world.claim_next("receiver", "reviewer", agent) is not None
        assert world.role_reap("receiver", "reviewer") is not None

    assert [s.reason for s in plan(world).suspensions] == [MESSAGE_REQUEUED]


def test_requeues_under_the_limit_or_before_a_resume_still_wake(
    world: MailOperations, spool: Path
) -> None:
    mail(spool, "reviewer", "m1")
    reap_log(spool, "reviewer", ("m1",), ("m1",), at=NOW - timedelta(hours=1))
    assert len(plan(world).wakes) == 1
    assert [s.reason for s in plan(world, WakeConfig(requeues_per_message=2)).suspensions] == [
        MESSAGE_REQUEUED
    ]

    world.record_wake_event("receiver", "reviewer", event="resumed", now=NOW - timedelta(minutes=5))
    reap_log(spool, "reviewer", ("m1",))

    assert len(plan(world, WakeConfig(requeues_per_message=2)).wakes) == 1


def test_an_unreadable_release_log_defers_the_role(world: MailOperations, spool: Path) -> None:
    mail(spool, "reviewer", "m1")
    (spool / "receiver" / "roles" / "reviewer" / "release-log.jsonl").mkdir()

    result = plan(world)

    assert result.wakes == ()
    assert result.suspensions == ()
    assert result.deferred == ()  # not the concurrency cap
    assert [(c.role, reason) for c, reason in result.unreadable] == [
        ("reviewer", "release log unreadable, requeue count unknown")
    ]
