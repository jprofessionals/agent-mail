from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from agent_mail.liveness import OwnerProcess
from agent_mail.models import AgentId
from agent_mail.notifications import unclaimed_roles
from agent_mail.registry import ProjectRegistry
from agent_mail.services import MailOperations
from agent_mail.status import MessageStatus, StatusEngine
from agent_mail.store import AgentMailStore
from tests.test_status import write_message

AGENT = AgentId.parse("codex/holder")


def role_mail(project: Path, role: str, message_id: str) -> None:
    write_message(
        project / "roles" / role / "inbox",
        message_id,
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role=role,
    )


def status_of(spool: Path, message_id: str) -> MessageStatus:
    snapshot = StatusEngine(AgentMailStore(spool)).snapshot()
    return next(message for message in snapshot if message.id == message_id)


def registered(spool: Path, tmp_path: Path) -> Path:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    return checkout


def test_live_and_unpinned_owners_both_count_as_owned(
    make_project: object, spool: Path, live_process: OwnerProcess
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role_mail(project, "live", "to-live")
    role_mail(project, "legacy", "to-legacy")
    operations = MailOperations(AgentMailStore(spool))
    operations.role_acquire("receiver", "live", AGENT, process=live_process)
    operations.role_acquire("receiver", "legacy", AGENT)

    live = status_of(spool, "to-live")
    legacy = status_of(spool, "to-legacy")

    assert (live.owner_state, live.disposition) == ("live", "owned")
    assert (legacy.owner_state, legacy.disposition) == ("unverified", "owned")


def test_dead_owner_with_a_template_is_wakeable(
    make_project: object, spool: Path, tmp_path: Path, dead_process: OwnerProcess
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    registered(spool, tmp_path)
    role_mail(project, "reviewer", "review-me")
    MailOperations(AgentMailStore(spool)).role_acquire(
        "receiver", "reviewer", AGENT, process=dead_process
    )

    message = status_of(spool, "review-me")

    assert (message.owner_state, message.disposition) == ("dead", "wakeable")


def test_unowned_untemplated_role_is_a_dead_letter_until_the_project_opts_in(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    checkout = registered(spool, tmp_path)
    role_mail(project, "reveiwer", "typo")

    assert status_of(spool, "typo").disposition == "dead-letter"

    roles = checkout / ".agent-mail" / "roles"
    roles.mkdir(parents=True)
    (roles / "default.yaml").write_text("lifecycle: ephemeral\n", encoding="utf-8")

    assert status_of(spool, "typo").disposition == "wakeable"


def test_builtin_role_without_a_checkout_is_misconfigured(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role_mail(project, "reviewer", "nowhere-to-start")

    assert status_of(spool, "nowhere-to-start").disposition == "misconfigured"


def test_unclaimed_roles_include_dead_owners_only(
    make_project: object,
    spool: Path,
    live_process: OwnerProcess,
    dead_process: OwnerProcess,
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    for role in ("live", "legacy", "crashed", "free"):
        role_mail(project, role, f"to-{role}")
    operations = MailOperations(AgentMailStore(spool))
    operations.role_acquire("receiver", "live", AGENT, process=live_process)
    operations.role_acquire("receiver", "legacy", AGENT)
    operations.role_acquire("receiver", "crashed", AGENT, process=dead_process)

    payload = unclaimed_roles(StatusEngine(operations.store), projects={"receiver"})

    assert [role["address"] for role in payload["roles"]] == [
        "receiver#crashed",
        "receiver#free",
    ]


def test_role_status_reports_owner_state(
    make_project: object, spool: Path, dead_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    MailOperations(AgentMailStore(spool)).role_acquire(
        "receiver", "reviewer", AGENT, process=dead_process
    )

    roles = StatusEngine(AgentMailStore(spool)).role_statuses()

    assert [(role.role, role.state, role.owner_state) for role in roles] == [
        ("reviewer", "owned", "dead")
    ]


def test_malformed_template_is_misconfigured_with_a_reason(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    checkout = registered(spool, tmp_path)
    roles = checkout / ".agent-mail" / "roles"
    roles.mkdir(parents=True)
    (roles / "reviewer.yaml").write_text("lifecycle: forever\n", encoding="utf-8")
    role_mail(project, "reviewer", "review-me")

    message = status_of(spool, "review-me")

    assert message.disposition == "misconfigured"
    assert message.disposition_reason is not None
    assert "lifecycle" in message.disposition_reason


def test_undecodable_template_is_misconfigured_with_a_one_line_reason(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    checkout = registered(spool, tmp_path)
    roles = checkout / ".agent-mail" / "roles"
    roles.mkdir(parents=True)
    (roles / "reviewer.yaml").write_bytes("prompt: caf\xe9\n".encode("latin-1"))
    role_mail(project, "reviewer", "review-me")

    message = status_of(spool, "review-me")

    assert message.disposition == "misconfigured"
    assert message.disposition_reason is not None
    assert "\n" not in message.disposition_reason


def test_waking_and_suspended_roles_are_distinct_states(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    registered(spool, tmp_path)
    role_mail(project, "reviewer", "waking-mail")
    role_mail(project, "qa", "suspended-mail")
    operations = MailOperations(AgentMailStore(spool))
    operations.wake_begin("receiver", "reviewer", spawn_token="t", trigger="x", ttl_seconds=180)
    operations.role_suspend("receiver", "qa", reason="wakes-per-role-per-hour", detail="12 wakes")

    waking = status_of(spool, "waking-mail")
    suspended = status_of(spool, "suspended-mail")

    assert waking.disposition == "waking"
    assert suspended.disposition == "suspended"
    assert suspended.disposition_reason == "wakes-per-role-per-hour: 12 wakes"
    payload = StatusEngine(AgentMailStore(spool)).payload()
    assert payload["waked"]["waking"] == ["receiver#reviewer"]
    assert payload["waked"]["suspended"][0]["address"] == "receiver#qa"
    assert payload["waked"]["heartbeat"] is None


def test_marker_expiry_is_judged_at_the_snapshot_time(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    registered(spool, tmp_path)
    role_mail(project, "reviewer", "review-me")
    started = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)
    MailOperations(AgentMailStore(spool)).wake_begin(
        "receiver", "reviewer", spawn_token="t", trigger="x", ttl_seconds=180, now=started
    )
    engine = StatusEngine(AgentMailStore(spool))

    def disposition_at(now: datetime) -> str | None:
        return next(m for m in engine.snapshot(now=now) if m.id == "review-me").disposition

    assert disposition_at(started + timedelta(seconds=10)) == "waking"
    assert disposition_at(started + timedelta(seconds=181)) == "wakeable"


def test_an_unreadable_suspension_is_misconfigured_not_a_crash(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    registered(spool, tmp_path)
    role_mail(project, "reviewer", "review-me")
    (project / "roles" / "reviewer" / "suspended.yaml").write_bytes(b"\xff\xfe")

    message = status_of(spool, "review-me")

    assert message.disposition == "misconfigured"
    assert message.disposition_reason
