from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_mail.cli import parser, run
from agent_mail.liveness import OwnerProcess
from agent_mail.models import AgentId
from agent_mail.services import MailOperations, OperationError
from agent_mail.store import AgentMailStore
from tests.test_status import write_message

OPERATOR = AgentId.parse("claude/operator")


def typo_mail(spool: Path) -> None:
    write_message(
        spool / "receiver" / "roles" / "reveiwer" / "inbox",
        "typo",
        protocol=3,
        from_agent="codex/requester",
        from_role="deployer",
        to="receiver",
        to_role="reveiwer",
    )


def test_forward_moves_mail_and_records_history(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    typo_mail(spool)
    operations = MailOperations(AgentMailStore(spool))

    path = operations.forward("typo", "reviewer", OPERATOR)

    message = operations.store.find_message("typo")
    assert path.parent == spool / "receiver" / "roles" / "reviewer" / "inbox"
    assert message.to_role == "reviewer"
    assert message.from_role == "deployer"
    history = (message.raw or {})["forward_history"]
    assert [(h["from_role"], h["to_role"], h["by"]) for h in history] == [
        ("reveiwer", "reviewer", str(OPERATOR))
    ]


def test_forward_appends_to_existing_history(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    typo_mail(spool)
    operations = MailOperations(AgentMailStore(spool))

    operations.forward("typo", "reviewer", OPERATOR)
    operations.forward("typo", "deployer", OPERATOR)

    message = operations.store.find_message("typo")
    assert message.location.role == "deployer"
    history = (message.raw or {})["forward_history"]
    assert [(h["from_role"], h["to_role"]) for h in history] == [
        ("reveiwer", "reviewer"),
        ("reviewer", "deployer"),
    ]


def test_forward_builds_history_from_the_message_read_under_the_lock(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")  # type: ignore[operator]
    typo_mail(spool)
    store = AgentMailStore(spool)
    operations = MailOperations(store)
    path = spool / "receiver" / "roles" / "reveiwer" / "inbox" / "typo.md"
    original_role_owner = store.role_owner

    def concurrent_forward_lands(project: str, role: str) -> object:
        # Runs inside the role lock, after forward's unlocked lookup: stands in
        # for a racing forward that brought the message back with history.
        text = path.read_text(encoding="utf-8")
        path.write_text(
            text.replace("---\n", "---\nforward_history:\n- {from_role: x, to_role: y}\n", 1),
            encoding="utf-8",
        )
        return original_role_owner(project, role)

    monkeypatch.setattr(store, "role_owner", concurrent_forward_lands)
    operations.forward("typo", "reviewer", OPERATOR)

    history = (store.find_message("typo").raw or {})["forward_history"]
    assert [(h["from_role"], h["to_role"]) for h in history] == [
        ("x", "y"),
        ("reveiwer", "reviewer"),
    ]


def test_forward_refuses_mail_a_live_owner_controls(
    make_project: object, spool: Path, live_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    typo_mail(spool)
    operations = MailOperations(AgentMailStore(spool))
    operations.role_acquire(
        "receiver", "reveiwer", AgentId.parse("codex/holder"), process=live_process
    )

    with pytest.raises(OperationError, match="owner"):
        operations.forward("typo", "reviewer", OPERATOR)
    with pytest.raises(OperationError):
        operations.forward("typo", "reveiwer", OPERATOR)


def test_forward_allows_mail_whose_owner_is_dead(
    make_project: object, spool: Path, dead_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    typo_mail(spool)
    operations = MailOperations(AgentMailStore(spool))
    operations.role_acquire(
        "receiver", "reveiwer", AgentId.parse("codex/holder"), process=dead_process
    )

    operations.forward("typo", "reviewer", OPERATOR)

    assert operations.store.find_message("typo").location.role == "reviewer"


@pytest.mark.parametrize("bad", ["../escape", "a/b", ".hidden", "", "x" * 65])
def test_forward_rejects_invalid_role_names(make_project: object, spool: Path, bad: str) -> None:
    make_project("receiver")  # type: ignore[operator]
    typo_mail(spool)
    operations = MailOperations(AgentMailStore(spool))

    with pytest.raises(OperationError, match="invalid role name"):
        operations.forward("typo", bad, OPERATOR)

    assert operations.store.find_message("typo").location.role == "reveiwer"
    assert not (spool / "escape").exists()


def test_forward_refuses_while_a_wake_is_in_flight(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    typo_mail(spool)
    operations = MailOperations(AgentMailStore(spool))
    operations.wake_begin(
        "receiver", "reveiwer", spawn_token="tok", trigger="typo", ttl_seconds=600
    )

    with pytest.raises(OperationError, match="wake"):
        operations.forward("typo", "reviewer", OPERATOR)

    assert operations.store.find_message("typo").location.role == "reveiwer"


def test_forward_ignores_an_expired_wake_marker(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    typo_mail(spool)
    operations = MailOperations(AgentMailStore(spool))
    operations.wake_begin(
        "receiver",
        "reveiwer",
        spawn_token="tok",
        trigger="typo",
        ttl_seconds=60,
        now=datetime.now(UTC) - timedelta(hours=1),
    )

    operations.forward("typo", "reviewer", OPERATOR)

    assert operations.store.find_message("typo").location.role == "reviewer"


def test_forward_refuses_on_a_corrupt_wake_marker(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    typo_mail(spool)
    (spool / "receiver" / "roles" / "reveiwer" / "wake.yaml").write_text(
        "not: [valid", encoding="utf-8"
    )
    operations = MailOperations(AgentMailStore(spool))

    with pytest.raises(OperationError, match="wake"):
        operations.forward("typo", "reviewer", OPERATOR)

    assert operations.store.find_message("typo").location.role == "reveiwer"


def test_forward_refuses_non_role_mail(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "shared", to="receiver")
    operations = MailOperations(AgentMailStore(spool))

    with pytest.raises(OperationError, match="only pending role mail"):
        operations.forward("shared", "reviewer", OPERATOR)


def test_cli_forward_redirects_role_mail(
    make_project: object, spool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_project("receiver")  # type: ignore[operator]
    typo_mail(spool)
    args = parser().parse_args(
        [
            "--root",
            str(spool),
            "forward",
            "typo",
            "--to-role",
            "reviewer",
            "--agent-id",
            str(OPERATOR),
        ]
    )

    assert run(args) == 0

    destination = spool / "receiver" / "roles" / "reviewer" / "inbox" / "typo.md"
    assert capsys.readouterr().out.strip() == str(destination)
    assert AgentMailStore(spool).find_message("typo").to_role == "reviewer"
