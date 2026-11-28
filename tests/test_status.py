from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from agent_mail.liveness import OwnerProcess
from agent_mail.models import AgentId, Message, QueueLocation
from agent_mail.services import MailOperations
from agent_mail.status import HEARTBEAT, StatusEngine, wake_status
from agent_mail.store import AgentMailStore

NOW = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)
AGENT = "codex/01a0094e-dde8-7482-b834-5bac2db3dd15"


def write_message(directory: Path, message_id: str, **overrides: object) -> Path:
    data: dict[str, object] = {
        "id": message_id,
        "thread": "thread-1",
        "from": "sender",
        "to": directory.parts[-2] if directory.name == "inbox" else "receiver",
        "type": "request",
        "status": "open",
        "needs_reply": True,
        "delivered_at": (NOW - timedelta(minutes=1)).isoformat(),
    }
    data.update(overrides)
    path = directory / f"{message_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{yaml.safe_dump(data, sort_keys=False)}---\n", encoding="utf-8")
    return path


def engine(spool: Path, _runtime: Path | None = None) -> StatusEngine:
    return StatusEngine(AgentMailStore(spool))


def test_legacy_shared_message_is_pending_without_process_state(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "legacy")
    result = StatusEngine(AgentMailStore(spool)).snapshot(now=NOW)[0]

    assert result.state == "pending"
    assert result.expected_agent is None


def test_malformed_open_file_is_reported_unroutable_instead_of_crashing(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    (project / "inbox" / "broken.md").write_text("not front matter\n", encoding="utf-8")

    payload = StatusEngine(AgentMailStore(spool)).payload(now=NOW)

    assert payload["projects"][0]["unroutable"] == 1
    message = payload["messages"][0]
    assert message["id"] == "broken"
    assert message["state"] == "unroutable"
    assert "missing YAML front matter" in message["routing_error"]


def test_concurrent_queue_move_cannot_crash_snapshot_or_deadline_scan(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    path = write_message(project / "inbox", "moving", to="receiver")
    store = AgentMailStore(spool)
    parse_message = store.parse_message
    removed = False

    def disappear(*args: object, **kwargs: object) -> Message:
        nonlocal removed
        if not removed:
            removed = True
            path.unlink()
        return parse_message(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(store, "parse_message", disappear)
    status = StatusEngine(store)

    assert status.snapshot(now=NOW) == []
    assert status.next_deadline(now=NOW) is None


def test_move_after_legacy_read_before_mtime_lookup_cannot_crash_status(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    path = write_message(project / "inbox", "legacy-moving", to="receiver")
    text = path.read_text(encoding="utf-8")
    path.write_text(
        "\n".join(line for line in text.splitlines() if not line.startswith("delivered_at:"))
        + "\n",
        encoding="utf-8",
    )
    real_stat = Path.stat

    def disappear_on_stat(candidate: Path, *args: object, **kwargs: object) -> os.stat_result:
        if candidate == path:
            path.unlink(missing_ok=True)
            raise FileNotFoundError(path)
        return real_stat(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", disappear_on_stat)
    status = StatusEngine(AgentMailStore(spool))

    assert status.snapshot(now=NOW) == []


def test_legacy_reply_without_agent_fields_remains_shared(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "legacy-reply", type="reply")

    result = engine(spool, tmp_path / "run").snapshot(now=NOW)[0]

    assert result.state == "pending"
    assert result.routing_error is None


def test_reply_is_bound_to_exact_parent_sender_after_alias_and_role_change(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    receiver = make_project("receiver")  # type: ignore[operator]
    sender = make_project("sender")  # type: ignore[operator]
    parent_agent = AGENT
    parent = write_message(
        receiver / "archive",
        "parent",
        to="receiver",
        from_agent=parent_agent,
        from_agent_name="old-name",
        status="done",
    )
    os.utime(parent, (NOW.timestamp(), NOW.timestamp()))
    role_dir = sender / "roles" / "deployer"
    (role_dir / "inbox").mkdir(parents=True)
    (role_dir / "owner.yaml").write_text(
        yaml.safe_dump({"agent_id": "claude/new-owner"}), encoding="utf-8"
    )
    direct = sender / "agents" / "codex" / parent_agent.split("/", 1)[1] / "inbox"
    write_message(
        direct,
        "reply",
        to="sender",
        type="reply",
        in_reply_to="parent",
        to_role="deployer",
        to_agent=parent_agent,
    )

    result = engine(spool, tmp_path / "run").snapshot(now=NOW)[0]

    assert result.expected_agent == parent_agent
    assert result.current_role_owner == "claude/new-owner"
    assert result.role_owner_changed is True
    assert result.routing_error is None


def test_reply_to_any_other_agent_is_unroutable(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    receiver = make_project("receiver")  # type: ignore[operator]
    sender = make_project("sender")  # type: ignore[operator]
    write_message(receiver / "archive", "parent", status="done", from_agent=AGENT, to="receiver")
    write_message(
        sender / "inbox",
        "reply",
        to="sender",
        type="reply",
        in_reply_to="parent",
        to_agent="claude/someone-else",
    )

    result = engine(spool, tmp_path / "run").snapshot(now=NOW)[0]

    assert result.state == "unroutable"
    assert "parent's from_agent" in (result.routing_error or "")


def test_reply_resolves_legacy_parent_whose_filename_differs_from_id(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    receiver = make_project("receiver")  # type: ignore[operator]
    sender = make_project("sender")  # type: ignore[operator]
    parent_id = "20260815T082400Z-example-plan-approved-contract-sha"
    parent = write_message(
        receiver / "archive",
        "placeholder",
        id=parent_id,
        status="done",
        from_agent=AGENT,
    )
    parent.rename(parent.with_name("mail-006-plan-approved.md"))
    direct = sender / "agents" / "codex" / AGENT.split("/", 1)[1] / "inbox"
    write_message(
        direct,
        "legacy-parent-reply",
        protocol=2,
        type="reply",
        to="sender",
        from_agent="claude/replier",
        to_agent=AGENT,
        in_reply_to=parent_id,
        delivered_at=NOW.isoformat(),
    )

    result = engine(spool, tmp_path / "run").snapshot(now=NOW)[0]

    assert result.expected_agent == AGENT
    assert result.routing_error is None


def test_unowned_role_is_pending_role_mail_not_shared(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role_inbox = project / "roles" / "deployer" / "inbox"
    write_message(role_inbox, "role-mail", to="receiver", to_role="deployer")
    result = StatusEngine(AgentMailStore(spool)).snapshot(now=NOW)[0]

    assert result.queue == "role:deployer"
    assert result.state == "pending"
    assert result.expected_agent is None


def test_pending_state_is_independent_of_age_and_processes(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    direct = project / "agents" / "codex" / AGENT.split("/", 1)[1] / "inbox"
    write_message(direct, "direct", to="receiver", to_agent=AGENT, delivered_at=NOW.isoformat())
    status = StatusEngine(AgentMailStore(spool))

    assert status.snapshot(now=NOW + timedelta(seconds=121))[0].state == "pending"
    assert status.snapshot(now=NOW + timedelta(minutes=15))[0].age_bucket == "aging"
    result = status.snapshot(now=NOW + timedelta(hours=1))[0]
    assert result.state == "pending"
    assert result.age_bucket == "stale"


@pytest.mark.parametrize(
    ("queue", "overrides", "error"),
    [
        ("shared", {"to_agent": AGENT}, "shared queue"),
        ("role", {"to_role": "reviewer"}, "role queue"),
        ("agent", {"to_agent": "claude/other"}, "direct queue"),
        ("processing", {"to_agent": "claude/other"}, "processing queue"),
        ("shared", {"to": "other-project"}, "queue project"),
    ],
)
def test_contradictory_queue_and_routing_is_unroutable(
    make_project: object,
    spool: Path,
    queue: str,
    overrides: dict[str, object],
    error: str,
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    directories = {
        "shared": project / "inbox",
        "role": project / "roles" / "deployer" / "inbox",
        "agent": project / "agents" / "codex" / AGENT.split("/", 1)[1] / "inbox",
        "processing": project / "agents" / "codex" / AGENT.split("/", 1)[1] / "processing",
    }
    values: dict[str, object] = {"to": "receiver", **overrides}
    write_message(directories[queue], "misfiled", **values)

    result = StatusEngine(AgentMailStore(spool)).snapshot(now=NOW)[0]

    assert result.state == "unroutable"
    assert error in (result.routing_error or "")


def test_project_scope_keeps_mail_physically_misfiled_in_that_project(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(
        project / "inbox",
        "wrong-declared-project",
        to="another-project",
        delivered_at=NOW.isoformat(),
    )
    status = StatusEngine(AgentMailStore(spool))

    result = status.snapshot(now=NOW, projects={"receiver"})[0]

    assert result.state == "unroutable"
    assert "queue project" in (result.routing_error or "")
    assert status.next_deadline(now=NOW, projects={"receiver"}) == NOW + timedelta(minutes=15)


def test_terminal_status_in_open_queue_remains_visible_as_unroutable(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "not-archived", to="receiver", status="done")

    result = StatusEngine(AgentMailStore(spool)).snapshot(now=NOW)[0]

    assert result.state == "unroutable"
    assert "outside an archive" in (result.routing_error or "")


def test_processing_uses_claim_age_not_listener_state(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    processing = project / "agents" / "codex" / AGENT.split("/", 1)[1] / "processing"
    write_message(
        processing,
        "owned",
        to="receiver",
        to_agent=AGENT,
        claimed_at=(NOW - timedelta(minutes=30)).isoformat(),
    )

    result = engine(spool, tmp_path / "run").snapshot(now=NOW)[0]

    assert result.state == "processing"
    assert result.processing_age_seconds == 1800


def test_processing_becomes_stuck_at_one_hour_without_filesystem_event(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    processing = project / "agents" / "codex" / AGENT.split("/", 1)[1] / "processing"
    write_message(processing, "owned", to="receiver", to_agent=AGENT, claimed_at=NOW.isoformat())
    status = engine(spool)

    assert status.snapshot(now=NOW)[0].state == "processing"
    assert status.next_deadline(now=NOW) == NOW + timedelta(minutes=14)
    assert status.snapshot(now=NOW + timedelta(hours=1))[0].state == "stuck-processing"


def test_json_contract_has_stable_top_level_shape(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "legacy")

    payload = engine(spool, tmp_path / "run").payload(now=NOW)

    assert payload["schema_version"] == 5
    assert payload["generated_at"] == "2026-08-16T12:00:00Z"
    assert set(payload) == {
        "schema_version",
        "generated_at",
        "root",
        "projects",
        "roles",
        "messages",
        "waked",
        "processing",
    }
    assert set(payload["messages"][0]) == {
        "id",
        "protocol",
        "project",
        "thread",
        "type",
        "feedback",
        "needs_reply",
        "sender_project",
        "sender_agent",
        "sender_role",
        "expected_project",
        "expected_role",
        "expected_agent",
        "current_role_owner",
        "role_owner_changed",
        "in_reply_to",
        "age_seconds",
        "age_bucket",
        "processing_age_seconds",
        "processing_role",
        "claimed_by",
        "queue",
        "state",
        "path",
        "routing_error",
        "owner_state",
        "disposition",
        "disposition_reason",
        "thread_guard",
        "wake_retry_at",
    }


def test_project_summary_includes_discovered_projects_without_messages(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    alpha = make_project("alpha")  # type: ignore[operator]
    make_project("beta")  # type: ignore[operator]
    write_message(alpha / "inbox", "open", to="alpha")

    projects = engine(spool, tmp_path / "run").payload(now=NOW)["projects"]

    assert projects == [
        {
            "project": "alpha",
            "outstanding": 1,
            "pending": 1,
            "processing": 0,
            "stuck_processing": 0,
            "unroutable": 0,
            "stale": 0,
            "oldest_age_seconds": 60,
        },
        {
            "project": "beta",
            "outstanding": 0,
            "pending": 0,
            "processing": 0,
            "stuck_processing": 0,
            "unroutable": 0,
            "stale": 0,
            "oldest_age_seconds": 0,
        },
    ]


def test_delivered_role_binding_survives_owner_transfer(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    old_owner = AgentId.parse(AGENT)
    new_owner = AgentId.parse("claude/new-owner")
    direct = project / "agents" / old_owner.kind / old_owner.native_id / "inbox"
    write_message(
        direct,
        "bound-role",
        protocol=2,
        to="receiver",
        from_agent="gemini/sender",
        to_role="deployer",
        to_agent=str(old_owner),
        delivered_at=NOW.isoformat(),
    )
    role = project / "roles" / "deployer"
    role.mkdir(parents=True)
    (role / "owner.yaml").write_text(
        yaml.safe_dump(
            {"agent_id": str(new_owner), "assigned_at": NOW.isoformat()},
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    result = engine(spool, tmp_path / "run").snapshot(now=NOW)[0]

    assert result.expected_agent == str(old_owner)
    assert result.current_role_owner == str(new_owner)
    assert result.role_owner_changed is True
    assert result.routing_error is None


def test_protocol_3_role_processing_reports_role_authority_and_claim_actor(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    processing = project / "roles" / "deployer" / "processing"
    write_message(
        processing,
        "role-processing",
        protocol=3,
        to="receiver",
        from_agent="gemini/sender",
        from_role="requester",
        to_role="deployer",
        claimed_role="deployer",
        claimed_by=AGENT,
        claimed_at=NOW.isoformat(),
    )
    role = project / "roles" / "deployer"
    (role / "owner.yaml").write_text(
        yaml.safe_dump(
            {"agent_id": "claude/new-owner", "assigned_at": NOW.isoformat()},
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    result = engine(spool, tmp_path / "run").snapshot(now=NOW)[0]

    assert result.expected_role == "deployer"
    assert result.expected_agent is None
    assert result.current_role_owner == "claude/new-owner"
    assert result.processing_role == "deployer"
    assert result.claimed_by == AGENT
    assert result.sender_role == "requester"
    assert result.role_owner_changed is False
    assert result.routing_error is None


def test_shared_mail_processing_as_role_reports_current_role_owner(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    processing = project / "roles" / "deployer" / "processing"
    write_message(
        processing,
        "shared-role-processing",
        protocol=3,
        to="receiver",
        from_agent="gemini/sender",
        claimed_role="deployer",
        claimed_by=AGENT,
        claimed_from="shared",
        claimed_at=NOW.isoformat(),
    )
    role = project / "roles" / "deployer"
    (role / "owner.yaml").write_text(
        yaml.safe_dump(
            {"agent_id": "claude/new-owner", "assigned_at": NOW.isoformat()},
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    result = engine(spool, tmp_path / "run").snapshot(now=NOW)[0]

    assert result.expected_role is None
    assert result.processing_role == "deployer"
    assert result.current_role_owner == "claude/new-owner"
    assert result.routing_error is None


def test_unroutable_message_keeps_independent_stale_age_bucket(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(
        project / "inbox",
        "bad-v2",
        protocol=2,
        to="receiver",
        delivered_at=(NOW - timedelta(hours=2)).isoformat(),
    )

    result = engine(spool, tmp_path / "run").snapshot(now=NOW)[0]

    assert result.state == "unroutable"
    assert result.age_bucket == "stale"
    assert "from_agent" in (result.routing_error or "")


def test_role_owner_age_is_informational_not_liveness(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role = project / "roles" / "deployer"
    role.mkdir(parents=True)
    (role / "owner.yaml").write_text(
        yaml.safe_dump(
            {
                "agent_id": AGENT,
                "assigned_at": (NOW - timedelta(days=2)).isoformat(),
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    roles = engine(spool, tmp_path / "run").payload(now=NOW)["roles"]

    assert roles == [
        {
            "project": "receiver",
            "role": "deployer",
            "owner": AGENT,
            "owner_age_seconds": 172800,
            "state": "owned",
            "owner_state": "unverified",
        }
    ]


def test_role_owner_has_no_liveness_deadline(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role = project / "roles" / "deployer"
    role.mkdir(parents=True)
    assigned = NOW - timedelta(hours=23)
    (role / "owner.yaml").write_text(
        yaml.safe_dump({"agent_id": AGENT, "assigned_at": assigned.isoformat()}, sort_keys=False),
        encoding="utf-8",
    )
    status = engine(spool, tmp_path / "run")

    assert status.next_deadline(now=NOW) is None
    assert status.role_statuses(now=NOW)[0].state == "owned"
    assert status.role_statuses(now=NOW + timedelta(days=30))[0].state == "owned"


def test_role_status_survives_owner_file_release_after_read(
    make_project: object,
    spool: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role = project / "roles" / "deployer"
    role.mkdir(parents=True)
    owner_path = role / "owner.yaml"
    owner_path.write_text(yaml.safe_dump({"agent_id": AGENT}), encoding="utf-8")
    store = AgentMailStore(spool)
    owner = store.role_owner("receiver", "deployer")
    assert owner is not None
    owner_path.unlink()
    monkeypatch.setattr(store, "role_owners", lambda _project: {"deployer": owner})

    roles = StatusEngine(store).role_statuses(now=NOW)

    assert roles[0].owner == AGENT


def test_status_scans_archive_once_for_thread_eligibility(
    make_project: object, spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = make_project("receiver")  # type: ignore[operator]
    sender = make_project("sender")  # type: ignore[operator]
    write_message(receiver / "archive", "parent", status="done", from_agent=AGENT)
    for number in range(10):
        write_message(receiver / "archive", f"irrelevant-{number}", status="done")
    direct = sender / "agents" / "codex" / AGENT.split("/", 1)[1] / "inbox"
    write_message(
        direct,
        "reply",
        protocol=2,
        type="reply",
        to="sender",
        from_agent="claude/replier",
        to_agent=AGENT,
        in_reply_to="parent",
        delivered_at=NOW.isoformat(),
    )
    store = AgentMailStore(spool)
    parsed: list[Path] = []
    original = store.parse_message

    def recording(path: Path, location: QueueLocation) -> Message:
        parsed.append(path)
        return original(path, location)

    monkeypatch.setattr(store, "parse_message", recording)

    status = StatusEngine(store)
    status.snapshot(now=NOW)

    archive_names = {path.name for path in parsed if path.parent.name == "archive"}
    assert archive_names == {"parent.md", *(f"irrelevant-{n}.md" for n in range(10))}
    parsed.clear()
    status.snapshot(now=NOW)
    archive_names = {path.name for path in parsed if path.parent.name == "archive"}
    assert archive_names == {"parent.md"}


def test_legacy_alias_fallback_is_not_reparsed_on_each_snapshot(
    make_project: object, spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = make_project("receiver")  # type: ignore[operator]
    sender = make_project("sender")  # type: ignore[operator]
    parent_id = "actual-parent-id"
    parent = write_message(
        receiver / "archive",
        "placeholder",
        id=parent_id,
        status="done",
        from_agent=AGENT,
    )
    parent.rename(parent.with_name("legacy-parent-name.md"))
    for number in range(5):
        write_message(receiver / "archive", f"irrelevant-{number}", status="done")
    direct = sender / "agents" / "codex" / AGENT.split("/", 1)[1] / "inbox"
    write_message(
        direct,
        "reply",
        protocol=2,
        type="reply",
        to="sender",
        from_agent="claude/replier",
        to_agent=AGENT,
        in_reply_to=parent_id,
        delivered_at=NOW.isoformat(),
    )
    store = AgentMailStore(spool)
    status = StatusEngine(store)
    status.snapshot(now=NOW)
    parsed: list[Path] = []
    original = store.parse_message

    def recording(path: Path, location: QueueLocation, *, draft: bool = False) -> Message:
        parsed.append(path)
        return original(path, location, draft=draft)

    monkeypatch.setattr(store, "parse_message", recording)

    status.snapshot(now=NOW)

    archive_names = {path.name for path in parsed if path.parent.name == "archive"}
    assert archive_names == {"legacy-parent-name.md"}


def test_wake_status_reads_a_fresh_heartbeat_age(spool: Path) -> None:
    (spool / HEARTBEAT).write_text(
        "schema: 1\nlast_pass_at: '2026-08-16T11:59:50Z'\nmax_concurrent_wakes: 3\n",
        encoding="utf-8",
    )

    waked = wake_status(AgentMailStore(spool), now=NOW)

    assert waked["heartbeat"]["max_concurrent_wakes"] == 3
    assert waked["heartbeat_age_seconds"] == 10


@pytest.mark.parametrize(
    "content",
    [
        b"\xff\xfe not utf-8",
        b"- a list\n- not a mapping\n",
        b"last_pass_at: 12\n",
        b"last_pass_at: 2026-08-16T11:59:50\n",
        b"last_pass_at: '2026-08-16T11:59:50'\n",
        b"last_pass_at: 'not a time'\n",
        b"last_pass_at: '0001-01-01T00:00:00+01:00'\n",
        b"last_pass_at: '9999-12-31T23:59:59-01:00'\n",
        b"schema: 1\n",
        b"{unclosed",
    ],
)
def test_wake_status_never_fails_on_an_odd_heartbeat(spool: Path, content: bytes) -> None:
    (spool / HEARTBEAT).write_bytes(content)

    waked = wake_status(AgentMailStore(spool), now=NOW)

    assert waked["heartbeat_age_seconds"] is None
    json.dumps(waked, sort_keys=True)  # status --json must still serialise it


def test_wake_status_counts_in_flight_wakes_like_the_daemon(
    make_project: object, spool: Path, live_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = MailOperations(AgentMailStore(spool))
    for role in ("reviewer", "stale"):
        (spool / "receiver" / "roles" / role).mkdir(parents=True)
    operations.wake_begin(
        "receiver", "reviewer", spawn_token="m", trigger="x", ttl_seconds=180, now=NOW
    )
    operations.wake_begin(
        "receiver",
        "stale",
        spawn_token="s",
        trigger="x",
        ttl_seconds=180,
        now=NOW - timedelta(hours=1),
    )
    operations.role_acquire(
        "receiver", "qa", AgentId.parse("codex/woken"), process=live_process, spawn_token="t"
    )
    operations.role_acquire("receiver", "human", AgentId.parse("codex/human"))
    # Woken before a reboot: unverifiable, so it keeps its role but holds no slot.
    operations.role_acquire(
        "receiver",
        "rebooted",
        AgentId.parse("codex/old-boot"),
        process=replace(live_process, boot_id="another-boot"),
        spawn_token="old",
    )
    operations.role_acquire(
        "receiver", "unpinned", AgentId.parse("codex/unpinned"), spawn_token="u"
    )

    waked = wake_status(AgentMailStore(spool), now=NOW)

    assert waked["waking"] == ["receiver#reviewer"]
    assert waked["in_flight"] == 2


def test_wake_status_skips_a_project_whose_roles_cannot_be_listed(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")  # type: ignore[operator]
    store = AgentMailStore(spool)

    def unreadable(project: str) -> list[str]:
        raise PermissionError(project)

    monkeypatch.setattr(store, "roles", unreadable)

    waked = wake_status(store, now=NOW)

    assert waked["waking"] == []
    assert waked["suspended"] == []
