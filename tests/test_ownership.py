from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from agent_mail.cli import parser, run
from agent_mail.liveness import OwnerProcess
from agent_mail.models import AgentId, QueueKind
from agent_mail.services import MailOperations, OperationError
from agent_mail.store import AgentMailStore, ParseError
from tests.test_status import write_message

AGENT = AgentId.parse("codex/owner")
OTHER = AgentId.parse("claude/other")
PIN = OwnerProcess(4321, 77, 4026531836, "boot-a")


def service(spool: Path) -> MailOperations:
    return MailOperations(AgentMailStore(spool))


def owner_file(spool: Path, role: str = "reviewer") -> dict[str, object]:
    path = spool / "receiver" / "roles" / role / "owner.yaml"
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def test_acquire_records_the_owner_process(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = service(spool)

    operations.role_acquire("receiver", "reviewer", AGENT, process=PIN)
    owner = operations.store.role_owner("receiver", "reviewer")

    assert owner_file(spool)["pid"] == 4321
    assert owner_file(spool)["pid_start"] == 77
    assert owner_file(spool)["pid_ns"] == 4026531836
    assert owner_file(spool)["boot_id"] == "boot-a"
    assert owner is not None
    assert (owner.pid, owner.pid_start, owner.pid_ns, owner.boot_id) == (
        4321,
        77,
        4026531836,
        "boot-a",
    )


def test_acquire_without_a_process_keeps_the_legacy_shape(
    make_project: object, spool: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]

    service(spool).role_acquire("receiver", "reviewer", AGENT)

    assert "pid" not in owner_file(spool)
    assert "pid_start" not in owner_file(spool)
    assert "pid_ns" not in owner_file(spool)
    assert "boot_id" not in owner_file(spool)


def test_reclaim_records_the_reclaiming_process(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = service(spool)
    operations.role_acquire("receiver", "reviewer", OTHER)

    operations.role_reclaim("receiver", "reviewer", AGENT, approved=True, process=PIN)

    assert owner_file(spool)["pid"] == 4321
    assert owner_file(spool)["reclaimed_from"] == str(OTHER)


def test_transfer_does_not_copy_the_transferrers_pin(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = service(spool)
    operations.role_acquire("receiver", "reviewer", AGENT, process=PIN)

    operations.role_transfer("receiver", "reviewer", AGENT, OTHER)

    assert "pid" not in owner_file(spool)


@pytest.mark.parametrize("value", ["12", True, 0, -3])
def test_owner_pid_must_be_a_positive_integer(
    make_project: object, spool: Path, value: object
) -> None:
    make_project("receiver")  # type: ignore[operator]
    role = spool / "receiver" / "roles" / "reviewer"
    role.mkdir(parents=True)
    (role / "owner.yaml").write_text(
        yaml.safe_dump({"agent_id": str(AGENT), "pid": value, "pid_start": 77}),
        encoding="utf-8",
    )

    with pytest.raises(ParseError, match="'pid' must be a positive integer"):
        AgentMailStore(spool).role_owner("receiver", "reviewer")


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("pid_ns", "4026531836", "'pid_ns' must be a positive integer"),
        ("pid_ns", 0, "'pid_ns' must be a positive integer"),
        ("boot_id", "", "'boot_id' must be a non-empty string"),
        ("boot_id", 7, "'boot_id' must be a non-empty string"),
    ],
)
def test_owner_namespace_and_boot_are_validated(
    make_project: object, spool: Path, key: str, value: object, message: str
) -> None:
    make_project("receiver")  # type: ignore[operator]
    role = spool / "receiver" / "roles" / "reviewer"
    role.mkdir(parents=True)
    (role / "owner.yaml").write_text(
        yaml.safe_dump({"agent_id": str(AGENT), "pid": 12, "pid_start": 77, key: value}),
        encoding="utf-8",
    )

    with pytest.raises(ParseError, match=message):
        AgentMailStore(spool).role_owner("receiver", "reviewer")


def test_refresh_upgrades_a_pin_without_namespace_or_boot(
    make_project: object, spool: Path, live_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    role = spool / "receiver" / "roles" / "reviewer"
    role.mkdir(parents=True)
    (role / "owner.yaml").write_text(
        yaml.safe_dump(
            {
                "agent_id": str(AGENT),
                "pid": live_process.pid,
                "pid_start": live_process.pid_start,
            }
        ),
        encoding="utf-8",
    )
    operations = service(spool)

    assert operations.role_refresh_process("receiver", "reviewer", AGENT, live_process)

    assert owner_file(spool)["pid_ns"] == live_process.pid_ns
    assert owner_file(spool)["boot_id"] == live_process.boot_id
    assert not operations.role_refresh_process("receiver", "reviewer", AGENT, live_process)


NOW = datetime(2026, 9, 18, 7, 40, tzinfo=UTC)


def release_log(spool: Path, role: str = "reviewer") -> list[dict[str, object]]:
    path = spool / "receiver" / "roles" / role / "release-log.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_reap_releases_a_dead_owner_and_logs_why(
    make_project: object, spool: Path, dead_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = service(spool)
    operations.role_acquire("receiver", "reviewer", AGENT, process=dead_process)

    reaped = operations.role_reap("receiver", "reviewer", now=NOW)

    assert reaped is not None
    assert reaped.reason == "owner-died"
    assert operations.store.role_owner("receiver", "reviewer") is None
    assert release_log(spool) == [
        {
            "event": "role-released",
            "reason": "owner-died",
            "project": "receiver",
            "role": "reviewer",
            "address": "receiver#reviewer",
            "agent_id": str(AGENT),
            "pid": dead_process.pid,
            "pid_start": dead_process.pid_start,
            "pid_ns": dead_process.pid_ns,
            "boot_id": dead_process.boot_id,
            "released_at": "2026-09-18T07:40:00Z",
            "requeued": [],
        }
    ]


def test_reap_requeues_the_dead_owners_processing_mail(
    make_project: object, spool: Path, dead_process: OwnerProcess
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(
        project / "roles" / "reviewer" / "inbox",
        "review-me",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role="reviewer",
    )
    operations = service(spool)
    operations.role_acquire("receiver", "reviewer", AGENT, process=dead_process)
    operations.claim_next("receiver", "reviewer", AGENT)

    reaped = operations.role_reap("receiver", "reviewer", now=NOW)

    assert reaped is not None and reaped.requeued == ("review-me",)
    message = operations.store.find_message("review-me")
    assert message.location.kind is QueueKind.ROLE
    assert message.claimed_by is None


def test_reap_leaves_an_unmovable_message_in_processing_and_still_releases(
    make_project: object, spool: Path, dead_process: OwnerProcess
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    inbox = project / "roles" / "reviewer" / "inbox"
    write_message(
        inbox,
        "review-me",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role="reviewer",
    )
    operations = service(spool)
    operations.role_acquire("receiver", "reviewer", AGENT, process=dead_process)
    operations.claim_next("receiver", "reviewer", AGENT)
    (inbox / "review-me.md").write_text("occupied\n", encoding="utf-8")

    reaped = operations.role_reap("receiver", "reviewer", now=NOW)

    assert reaped is not None and reaped.requeued == ()
    assert operations.store.role_owner("receiver", "reviewer") is None
    assert (project / "roles" / "reviewer" / "processing" / "review-me.md").is_file()


def test_sweep_skips_an_unreadable_owner_and_reaps_the_rest(
    make_project: object, spool: Path, dead_process: OwnerProcess
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    broken = project / "roles" / "broken"
    broken.mkdir(parents=True)
    (broken / "owner.yaml").write_text(
        yaml.safe_dump({"agent_id": str(OTHER), "pid": "12", "pid_start": 77}),
        encoding="utf-8",
    )
    operations = service(spool)
    operations.role_acquire("receiver", "reviewer", AGENT, process=dead_process)

    reaped = operations.reap_dead_owners()

    assert [(item.project, item.role) for item in reaped] == [("receiver", "reviewer")]
    assert operations.store.role_owner("receiver", "reviewer") is None
    assert (broken / "owner.yaml").is_file()


def test_sweep_survives_an_os_error_on_one_role(
    make_project: object,
    spool: Path,
    dead_process: OwnerProcess,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = service(spool)
    operations.role_acquire("receiver", "broken", OTHER, process=dead_process)
    operations.role_acquire("receiver", "reviewer", AGENT, process=dead_process)
    reap = operations.role_reap

    def flaky_reap(project: str, role: str, **kwargs: object) -> object:
        if role == "broken":
            raise PermissionError(13, "Permission denied")
        return reap(project, role, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(operations, "role_reap", flaky_reap)

    reaped = operations.reap_dead_owners()

    assert [(item.project, item.role) for item in reaped] == [("receiver", "reviewer")]
    assert operations.store.role_owner("receiver", "broken") is not None


def test_reap_logs_the_release_before_removing_the_owner(
    make_project: object,
    spool: Path,
    dead_process: OwnerProcess,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = service(spool)
    operations.role_acquire("receiver", "reviewer", AGENT, process=dead_process)
    unlink = Path.unlink

    def crash_on_owner(path: Path, missing_ok: bool = False) -> None:
        if path.name == "owner.yaml":
            raise OSError(28, "No space left on device")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", crash_on_owner)

    with pytest.raises(OSError, match="No space"):
        operations.role_reap("receiver", "reviewer", now=NOW)

    assert release_log(spool)[0]["agent_id"] == str(AGENT)


def test_reap_keeps_live_and_unpinned_owners(
    make_project: object, spool: Path, live_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = service(spool)
    operations.role_acquire("receiver", "live", AGENT, process=live_process)
    operations.role_acquire("receiver", "legacy", AGENT)

    assert operations.reap_dead_owners() == []
    assert operations.store.role_owner("receiver", "live") is not None
    assert operations.store.role_owner("receiver", "legacy") is not None


def test_acquire_replaces_a_dead_owner_but_not_a_live_one(
    make_project: object,
    spool: Path,
    live_process: OwnerProcess,
    dead_process: OwnerProcess,
) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = service(spool)
    operations.role_acquire("receiver", "reviewer", OTHER, process=dead_process)
    operations.role_acquire("receiver", "deployer", OTHER, process=live_process)

    operations.role_acquire("receiver", "reviewer", AGENT, process=PIN)

    owner = operations.store.role_owner("receiver", "reviewer")
    assert owner is not None and owner.agent == AGENT
    assert release_log(spool)[0]["agent_id"] == str(OTHER)
    with pytest.raises(OperationError, match="role already has an owner"):
        operations.role_acquire("receiver", "deployer", AGENT, process=PIN)


def test_cli_reap_reports_released_roles(
    make_project: object,
    spool: Path,
    dead_process: OwnerProcess,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project("receiver")  # type: ignore[operator]
    service(spool).role_acquire("receiver", "reviewer", AGENT, process=dead_process)

    assert run(parser().parse_args(["--root", str(spool), "reap", "--json"])) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["event"] == "roles-reaped"
    assert payload["count"] == 1
    assert payload["roles"][0]["address"] == "receiver#reviewer"
    assert payload["roles"][0]["reason"] == "owner-died"
