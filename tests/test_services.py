from __future__ import annotations

import fcntl
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, Event

import pytest
import yaml

from agent_mail.models import AgentId, QueueKind
from agent_mail.services import MailOperations, OperationError
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore, StoreError
from tests.test_status import AGENT, write_message

OTHER = AgentId.parse("claude/other-session")
OWNER = AgentId.parse(AGENT)
NOW = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize("return_role", [None, "requester"])
@pytest.mark.parametrize("exact", [False, True])
def test_roleless_claim_owner_can_reply_only_while_holding_parent(
    make_project: object,
    spool: Path,
    return_role: str | None,
    exact: bool,
) -> None:
    make_project("sender")  # type: ignore[operator]
    receiver = make_project("receiver")  # type: ignore[operator]
    write_message(
        receiver / "agents" / OWNER.kind / OWNER.native_id / "inbox"
        if exact
        else receiver / "inbox",
        "shared-parent",
        protocol=3,
        to="receiver",
        from_agent=str(OTHER),
        from_role=return_role,
        to_agent=str(OWNER) if exact else None,
    )
    service = operations(spool)
    with pytest.raises(OperationError, match="processing owner"):
        service.reply("shared-parent", sender=OWNER, sender_role=None, body="Too early")
    service.claim("shared-parent", OWNER)
    with pytest.raises(OperationError, match="processing owner"):
        service.reply("shared-parent", sender=OTHER, sender_role=None, body="Foreign")
    path = service.reply("shared-parent", sender=OWNER, sender_role=None, body="Handled")
    reply = service.store.find_message(path.stem)
    assert reply.from_agent == OWNER
    assert reply.from_role is None
    assert reply.to_role == return_role
    assert reply.to_agent == (OTHER if return_role is None else None)
    assert reply.in_reply_to == "shared-parent"
    service.release("shared-parent", OWNER)
    with pytest.raises(OperationError, match="processing owner"):
        service.reply("shared-parent", sender=OWNER, sender_role=None, body="Released")
    service.claim("shared-parent", OWNER)
    service.archive("shared-parent", OWNER, status="done")
    with pytest.raises(OperationError, match="processing owner"):
        service.reply("shared-parent", sender=OWNER, sender_role=None, body="Archived")


def test_role_mail_cannot_be_replied_to_as_roleless_claim_owner(
    make_project: object,
    spool: Path,
) -> None:
    make_project("sender")  # type: ignore[operator]
    receiver = make_project("receiver")  # type: ignore[operator]
    service = operations(spool)
    service.role_acquire("receiver", "reviewer", OWNER)
    write_message(
        receiver / "roles" / "reviewer" / "inbox",
        "role-parent",
        protocol=3,
        to="receiver",
        to_role="reviewer",
        from_agent=str(OTHER),
    )
    service.claim_next("receiver", "reviewer", OWNER)
    with pytest.raises(OperationError, match="processing owner"):
        service.reply("role-parent", sender=OWNER, sender_role=None, body="Missing role")


def operations(spool: Path) -> MailOperations:
    return MailOperations(AgentMailStore(spool))


def test_reply_delivery_uses_parent_exact_sender_despite_role_transfer(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    sender = make_project("sender")  # type: ignore[operator]
    receiver = make_project("receiver")  # type: ignore[operator]
    write_message(
        receiver / "archive",
        "parent",
        status="done",
        from_agent=str(OWNER),
        from_agent_name="renamed-later",
        to="receiver",
    )
    role = sender / "roles" / "deployer"
    role.mkdir(parents=True)
    (role / "owner.yaml").write_text(yaml.safe_dump({"agent_id": str(OTHER)}), encoding="utf-8")
    draft = tmp_path / "reply.md"
    write_message(
        tmp_path,
        "reply",
        type="reply",
        to="sender",
        in_reply_to="parent",
        from_agent=str(OTHER),
        delivered_at=NOW.isoformat(),
    )
    draft = tmp_path / "reply.md"

    delivered = operations(spool).deliver(draft, now=NOW)
    parsed = AgentMailStore(spool).find_message("reply")

    assert str(OWNER) in str(delivered)
    assert parsed.to_agent == OWNER
    assert parsed.location.kind is QueueKind.AGENT


def test_unowned_role_delivery_waits_in_role_queue(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    draft = write_message(
        tmp_path, "role-mail", to="receiver", to_role="deployer", from_agent=str(OWNER)
    )

    delivered = operations(spool).deliver(draft, now=NOW)

    assert delivered.parent == spool / "receiver" / "roles" / "deployer" / "inbox"
    assert AgentMailStore(spool).find_message("role-mail").protocol == 3


def test_owned_role_delivery_remains_in_durable_role_queue(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("sender")  # type: ignore[operator]
    make_project("receiver")  # type: ignore[operator]
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OTHER, now=NOW)
    draft = write_message(
        tmp_path,
        "owned-role-mail",
        to="receiver",
        to_role="deployer",
        from_agent=str(OWNER),
    )

    delivered = service.deliver(draft, now=NOW)
    message = service.store.find_message("owned-role-mail")

    assert delivered.parent == spool / "receiver" / "roles" / "deployer" / "inbox"
    assert message.to_role == "deployer"
    assert message.to_agent is None


def test_reply_follows_parent_role_after_owner_transfer(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("sender")  # type: ignore[operator]
    make_project("receiver")  # type: ignore[operator]
    service = operations(spool)
    service.role_acquire("sender", "deployer", OWNER, now=NOW)
    parent_draft = write_message(
        tmp_path,
        "parent-role-request",
        from_agent=str(OWNER),
        from_role="deployer",
        to="receiver",
        **{"from": "sender"},
    )
    service.deliver(parent_draft, now=NOW)
    service.role_transfer("sender", "deployer", OWNER, OTHER, now=NOW)
    reply_draft = write_message(
        tmp_path,
        "role-reply",
        from_agent="gemini/replier",
        to="sender",
        type="reply",
        in_reply_to="parent-role-request",
        **{"from": "receiver"},
    )

    delivered = service.deliver(reply_draft, now=NOW)
    reply = service.store.find_message("role-reply")

    assert delivered.parent == spool / "sender" / "roles" / "deployer" / "inbox"
    assert reply.to_role == "deployer"
    assert reply.to_agent is None


def test_delivery_rejects_unowned_sender_role(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("sender")  # type: ignore[operator]
    make_project("receiver")  # type: ignore[operator]
    service = operations(spool)
    service.role_acquire("sender", "deployer", OTHER, now=NOW)
    draft = write_message(
        tmp_path,
        "forged-role",
        from_agent=str(OWNER),
        from_role="deployer",
        to="receiver",
        **{"from": "sender"},
    )

    with pytest.raises(OperationError, match="does not own"):
        service.deliver(draft, now=NOW)


def test_protocol_2_draft_is_upgraded_and_may_omit_delivery_timestamp(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    draft = tmp_path / "human-draft-name.md"
    draft.write_text(
        """---
protocol: 2
id: canonical-message-id
thread: thread-1
from: sender
from_agent: codex/sender-session
to: receiver
type: request
status: open
needs_reply: true
---
""",
        encoding="utf-8",
    )

    delivered = operations(spool).deliver(draft, now=NOW)
    message = AgentMailStore(spool).find_message("canonical-message-id")

    assert delivered.name == "canonical-message-id.md"
    assert message.protocol == 3
    assert message.delivered_at == NOW


def test_two_competing_shared_claims_have_one_winner(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "race", to="receiver")
    service = operations(spool)
    barrier = Barrier(2)

    def claim(agent: AgentId) -> bool:
        barrier.wait()
        try:
            service.claim("race", agent)
        except OperationError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim, [OWNER, OTHER]))

    assert sorted(results) == [False, True]
    messages = AgentMailStore(spool).messages()
    assert len(messages) == 1
    assert messages[0].location.kind is QueueKind.PROCESSING


def test_foreign_direct_message_cannot_use_normal_claim(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    direct = project / "agents" / OWNER.kind / OWNER.native_id / "inbox"
    write_message(direct, "direct", to="receiver", to_agent=str(OWNER))

    with pytest.raises(OperationError, match="takeover"):
        operations(spool).claim("direct", OTHER)


def test_claim_takeover_race_has_exactly_one_winner(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    direct = project / "agents" / OWNER.kind / OWNER.native_id / "inbox"
    write_message(direct, "race", to="receiver", to_agent=str(OWNER))
    service = operations(spool)
    barrier = Barrier(2)

    def normal() -> bool:
        barrier.wait()
        try:
            service.claim("race", OWNER)
        except OperationError:
            return False
        return True

    def takeover() -> bool:
        barrier.wait()
        try:
            service.takeover("race", OTHER, approved=True)
        except OperationError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(normal), executor.submit(takeover)]
        results = [future.result() for future in futures]

    assert sorted(results) == [False, True]
    assert len(AgentMailStore(spool).messages()) == 1


def test_takeover_requires_explicit_approval(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    direct = project / "agents" / OWNER.kind / OWNER.native_id / "inbox"
    write_message(direct, "direct", to="receiver", to_agent=str(OWNER))

    with pytest.raises(OperationError, match="approval"):
        operations(spool).takeover("direct", OTHER, approved=False)


def test_role_acquire_is_singular_under_race(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    service = operations(spool)
    barrier = Barrier(2)

    def acquire(agent: AgentId) -> bool:
        barrier.wait()
        try:
            service.role_acquire("receiver", "deployer", agent, now=NOW)
        except OperationError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(acquire, [OWNER, OTHER]))

    assert sorted(results) == [False, True]
    assert AgentMailStore(spool).role_owner("receiver", "deployer") is not None


def test_role_owner_can_claim_unowned_role_queue_after_acquisition(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role_inbox = project / "roles" / "deployer" / "inbox"
    write_message(role_inbox, "role-mail", to="receiver", to_role="deployer")
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OWNER, now=NOW)

    moved = service.claim("role-mail", OWNER)

    assert moved.parent.name == "processing"
    assert moved.parent.parent.name == "deployer"
    assert AgentMailStore(spool).find_message("role-mail").claimed_by == OWNER


def test_role_transfer_changes_authority_over_processing_without_moving_mail(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role_inbox = project / "roles" / "deployer" / "inbox"
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OWNER, now=NOW)
    write_message(
        role_inbox,
        "role-processing",
        protocol=3,
        to="receiver",
        to_role="deployer",
        from_agent="gemini/sender",
    )
    processing = service.claim("role-processing", OWNER, now=NOW)

    service.role_transfer("receiver", "deployer", OWNER, OTHER, now=NOW)

    assert processing == project / "roles" / "deployer" / "processing" / processing.name
    with pytest.raises(OperationError, match="current role owner"):
        service.archive("role-processing", OWNER)
    archived = service.archive("role-processing", OTHER)
    assert archived.parent == project / "roles" / "deployer" / "archive"


def test_shared_mail_can_be_claimed_as_role_and_released_to_shared_queue(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "shared-as-role", to="receiver")
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OWNER, now=NOW)

    claimed = service.claim("shared-as-role", OWNER, role="deployer", now=NOW)
    message = service.store.find_message("shared-as-role")

    assert claimed.parent == project / "roles" / "deployer" / "processing"
    assert message.claimed_role == "deployer"
    assert message.claimed_by == OWNER
    released = service.release("shared-as-role", OWNER)
    assert released.parent == project / "inbox"


def test_direct_takeover_cannot_override_role_processing(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role_inbox = project / "roles" / "deployer" / "inbox"
    write_message(role_inbox, "role-owned", to="receiver", to_role="deployer")
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OWNER, now=NOW)
    service.claim("role-owned", OWNER, now=NOW)

    with pytest.raises(OperationError, match="role transfer or reclaim"):
        service.takeover("role-owned", OTHER, approved=True, now=NOW)


def test_role_transfer_and_release_require_current_owner(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OWNER, now=NOW)

    with pytest.raises(OperationError, match="current owner"):
        service.role_transfer("receiver", "deployer", OTHER, OWNER, now=NOW)
    service.role_transfer("receiver", "deployer", OWNER, OTHER, now=NOW)
    assert AgentMailStore(spool).role_owner("receiver", "deployer").agent == OTHER  # type: ignore[union-attr]
    with pytest.raises(OperationError, match="current owner"):
        service.role_release("receiver", "deployer", OWNER)
    service.role_release("receiver", "deployer", OTHER)
    assert AgentMailStore(spool).role_owner("receiver", "deployer") is None


def test_two_competing_role_transfers_have_one_winner(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OWNER, now=NOW)
    third = AgentId.parse("gemini/third-session")
    barrier = Barrier(2)

    def transfer(target: AgentId) -> bool:
        barrier.wait()
        try:
            service.role_transfer("receiver", "deployer", OWNER, target, now=NOW)
        except OperationError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(transfer, [OTHER, third]))

    assert sorted(results) == [False, True]


def test_handoff_changes_only_explicit_message_owner(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    processing = project / "agents" / OWNER.kind / OWNER.native_id / "processing"
    write_message(processing, "owned", to="receiver", to_agent=str(OWNER))
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OWNER, now=NOW)

    moved = service.handoff("owned", OWNER, OTHER)

    assert str(OTHER) in str(moved)
    assert AgentMailStore(spool).role_owner("receiver", "deployer").agent == OWNER  # type: ignore[union-attr]


def test_release_returns_mail_to_exact_claim_source(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    direct = project / "agents" / OWNER.kind / OWNER.native_id / "inbox"
    write_message(direct, "direct-release", to="receiver", to_agent=str(OWNER))
    write_message(project / "inbox", "shared-release", to="receiver")
    role_inbox = project / "roles" / "deployer" / "inbox"
    write_message(role_inbox, "role-release", to="receiver", to_role="deployer")
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OWNER, now=NOW)

    service.claim("direct-release", OWNER)
    direct_released = service.release("direct-release", OWNER)
    service.claim("shared-release", OWNER)
    shared_released = service.release("shared-release", OWNER)
    service.claim("role-release", OWNER)
    role_released = service.release("role-release", OWNER)

    assert direct_released.parent == direct
    assert AgentMailStore(spool).find_message("direct-release").to_agent == OWNER
    assert role_released.parent == role_inbox
    assert AgentMailStore(spool).find_message("role-release").to_agent is None
    assert shared_released.parent == project / "inbox"


def test_archive_is_checked_terminal_transition(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "finish", to="receiver")
    service = operations(spool)
    service.claim("finish", OWNER)

    archived = service.archive("finish", OWNER, status="rejected")

    message = AgentMailStore(spool).find_message("finish")
    assert archived.parent.name == "archive"
    assert message.status == "rejected"
    assert message.location.kind is QueueKind.ARCHIVE
    with pytest.raises(OperationError, match="message not found"):
        service.archive("finish", OTHER)


def test_claim_records_claim_time_and_release_clears_it(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "timed-claim", to="receiver")
    service = operations(spool)

    service.claim("timed-claim", OWNER, now=NOW)

    claimed = service.store.find_message("timed-claim")
    assert claimed.claimed_at == NOW
    assert claimed.claimed_from == "shared"

    service.release("timed-claim", OWNER)

    released = service.store.find_message("timed-claim")
    assert released.claimed_at is None
    assert released.claimed_from is None


def test_failed_transition_rolls_back_source_metadata(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    source = write_message(project / "inbox", "rollback", to="receiver")
    original = source.read_bytes()
    service = operations(spool)

    def fail_move(_message: object, _destination: Path) -> Path:
        raise OperationError("injected move failure")

    monkeypatch.setattr(service, "_atomic_move", fail_move)

    with pytest.raises(OperationError, match="injected"):
        service.claim("rollback", OWNER, now=NOW)

    assert source.read_bytes() == original


def test_transition_never_replaces_concurrently_created_destination(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    source = write_message(project / "inbox", "collision", to="receiver")
    original = source.read_bytes()
    service = operations(spool)
    atomic_move = service._atomic_move
    destination = project / "agents" / OWNER.kind / OWNER.native_id / "processing"
    collision = destination / source.name

    def create_collision(message: object, target: Path) -> Path:
        target.mkdir(parents=True, exist_ok=True)
        collision.write_text("other message bytes", encoding="utf-8")
        return atomic_move(message, target)  # type: ignore[arg-type]

    monkeypatch.setattr(service, "_atomic_move", create_collision)

    with pytest.raises(OperationError, match="destination already exists"):
        service.claim("collision", OWNER, now=NOW)

    assert source.read_bytes() == original
    assert collision.read_text(encoding="utf-8") == "other message bytes"


def test_mutations_reject_path_components_and_symlink_boundaries(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    draft = write_message(
        tmp_path,
        "escape",
        to="../outside",
        from_agent=str(OWNER),
    )
    service = operations(spool)

    with pytest.raises(StoreError, match="invalid filesystem identifier"):
        service.deliver(draft, now=NOW)
    with pytest.raises(StoreError, match="invalid filesystem identifier"):
        service.role_acquire("receiver", "../outside", OWNER, now=NOW)

    inbox = project / "inbox"
    inbox.rmdir()
    inbox.symlink_to(tmp_path, target_is_directory=True)
    safe_draft = write_message(
        tmp_path,
        "symlink-escape",
        to="receiver",
        from_agent=str(OWNER),
    )

    with pytest.raises(StoreError, match="symlink is not allowed"):
        service.deliver(safe_draft, now=NOW)


def test_role_transfer_linearizes_before_old_owner_claim(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role_inbox = project / "roles" / "deployer" / "inbox"
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OWNER, now=NOW)
    write_message(role_inbox, "role-race", to="receiver", to_role="deployer")
    transfer_locked = Event()
    continue_transfer = Event()
    owner_data = service._owner_data

    def pause_transfer(
        agent: AgentId, display_name: str | None, now: datetime
    ) -> dict[str, object]:
        if agent == OTHER:
            transfer_locked.set()
            assert continue_transfer.wait(timeout=2)
        return owner_data(agent, display_name, now)

    monkeypatch.setattr(service, "_owner_data", pause_transfer)

    with ThreadPoolExecutor(max_workers=2) as executor:
        transfer = executor.submit(
            service.role_transfer, "receiver", "deployer", OWNER, OTHER, now=NOW
        )
        assert transfer_locked.wait(timeout=2)
        claim = executor.submit(service.claim, "role-race", OWNER, now=NOW)
        continue_transfer.set()
        transfer.result(timeout=2)
        with pytest.raises(OperationError, match="current role owner"):
            claim.result(timeout=2)

    assert service.store.find_message("role-race").location.kind is QueueKind.ROLE


def test_role_acquire_publishes_only_complete_owner_yaml(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")  # type: ignore[operator]
    service = operations(spool)
    rename_noreplace = service._rename_noreplace

    def inspect_before_publish(source: Path, destination: Path) -> None:
        assert not destination.exists()
        assert yaml.safe_load(source.read_text(encoding="utf-8"))["agent_id"] == str(OWNER)
        rename_noreplace(source, destination)

    monkeypatch.setattr(service, "_rename_noreplace", inspect_before_publish)

    path = service.role_acquire("receiver", "deployer", OWNER, now=NOW)

    assert yaml.safe_load(path.read_text(encoding="utf-8"))["agent_id"] == str(OWNER)


def test_processing_takeover_has_exactly_one_winner(
    make_project: object,
    spool: Path,
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    processing = project / "agents" / OWNER.kind / OWNER.native_id / "processing"
    write_message(
        processing,
        "orphan",
        to="receiver",
        to_agent=str(OWNER),
        claimed_from=f"agent:{OWNER}",
    )
    service = operations(spool)
    third = AgentId.parse("gemini/third-session")
    barrier = Barrier(2)

    def take(agent: AgentId) -> bool:
        barrier.wait(timeout=2)
        try:
            service.takeover("orphan", agent, approved=True, now=NOW)
        except OperationError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(take, [OTHER, third]))

    message = AgentMailStore(spool).find_message("orphan")
    assert message.location.kind is QueueKind.PROCESSING
    assert message.location.agent in {OTHER, third}
    assert results.count(True) >= 1
    raw = message.raw or {}
    if results == [True, True]:
        # Sequential, not concurrent: the second taker took it from the first.
        loser = OTHER if message.location.agent == third else third
        assert raw["taken_over_from"] == str(loser)
    else:
        assert raw["taken_over_from"] == str(OWNER)


def test_approved_processing_takeover_does_not_depend_on_liveness(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    processing = project / "agents" / OWNER.kind / OWNER.native_id / "processing"
    write_message(processing, "active", to="receiver", to_agent=str(OWNER))
    store = AgentMailStore(spool)
    service = MailOperations(store)

    service.takeover("active", OTHER, approved=True, now=NOW)

    message = store.find_message("active")
    assert message.location.agent == OTHER
    assert message.claimed_at == NOW


def test_role_reclaim_is_audited_and_has_one_race_winner(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")  # type: ignore[operator]
    initial = operations(spool)
    initial.role_acquire("receiver", "deployer", OWNER, now=NOW)
    service = operations(spool)
    third = AgentId.parse("gemini/third-session")
    start_barrier = Barrier(2)
    lock_barrier = Barrier(2)
    real_flock = fcntl.flock

    def synchronized_flock(fd: int, operation: int) -> None:
        if operation == fcntl.LOCK_EX:
            lock_barrier.wait(timeout=2)
        real_flock(fd, operation)

    monkeypatch.setattr("agent_mail.services.fcntl.flock", synchronized_flock)

    def reclaim(agent: AgentId) -> bool:
        start_barrier.wait(timeout=2)
        try:
            service.role_reclaim("receiver", "deployer", agent, approved=True, now=NOW)
        except OperationError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(reclaim, [OTHER, third]))

    assert sorted(results) == [False, True]
    owner_path = spool / "receiver" / "roles" / "deployer" / "owner.yaml"
    owner_data = yaml.safe_load(owner_path.read_text(encoding="utf-8"))
    assert owner_data["agent_id"] in {str(OTHER), str(third)}
    assert owner_data["reclaimed_from"] == str(OWNER)
    assert owner_data["reclaimed_at"] == "2026-08-16T12:00:00Z"


def test_role_reclaim_requires_approval_but_not_liveness(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    initial = operations(spool)
    initial.role_acquire("receiver", "deployer", OWNER, now=NOW)
    service = operations(spool)

    with pytest.raises(OperationError, match="approval"):
        service.role_reclaim("receiver", "deployer", OTHER, approved=False, now=NOW)
    service.role_reclaim("receiver", "deployer", OTHER, approved=True, now=NOW)

    assert initial.store.role_owner("receiver", "deployer").agent == OTHER


def test_role_adopt_moves_bound_v2_mail_from_predecessor_queue(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    direct = project / "agents" / OWNER.kind / OWNER.native_id / "inbox"
    write_message(
        direct,
        "bound-role-mail",
        protocol=2,
        to="receiver",
        from_agent="gemini/sender",
        to_role="deployer",
        to_agent=str(OWNER),
    )
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OTHER, now=NOW)

    adopted = service.role_adopt("receiver", "deployer", OTHER, OWNER, approved=True, now=NOW)
    message = service.store.find_message("bound-role-mail")

    assert adopted == [project / "roles" / "deployer" / "inbox" / "bound-role-mail.md"]
    assert message.protocol == 3
    assert message.to_role == "deployer"
    assert message.to_agent is None
    assert message.raw is not None
    assert message.raw["adopted_from_agent"] == str(OWNER)


def test_role_adopt_explicitly_moves_exact_processing_mail(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    processing = project / "agents" / OWNER.kind / OWNER.native_id / "processing"
    write_message(
        processing,
        "exact-processing",
        protocol=2,
        to="receiver",
        from_agent="gemini/sender",
        to_agent=str(OWNER),
        claimed_by=str(OWNER),
        claimed_from=f"agent:{OWNER}",
    )
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OTHER, now=NOW)

    adopted = service.role_adopt(
        "receiver",
        "deployer",
        OTHER,
        OWNER,
        message_ids=("exact-processing",),
        approved=True,
        now=NOW,
    )
    message = service.store.find_message("exact-processing")

    assert adopted[0].parent == project / "roles" / "deployer" / "processing"
    assert message.claimed_role == "deployer"
    assert message.claimed_by == OTHER
    assert message.to_role == "deployer"
    assert message.to_agent is None


def test_role_adopt_explicit_exact_reply_remains_routable(
    make_project: object, spool: Path
) -> None:
    receiver = make_project("receiver")  # type: ignore[operator]
    sender = make_project("sender")  # type: ignore[operator]
    write_message(
        sender / "archive",
        "legacy-parent",
        protocol=2,
        status="done",
        to="sender",
        from_agent=str(OWNER),
        **{"from": "receiver"},
    )
    direct = receiver / "agents" / OWNER.kind / OWNER.native_id / "inbox"
    write_message(
        direct,
        "legacy-exact-reply",
        protocol=2,
        type="reply",
        in_reply_to="legacy-parent",
        to="receiver",
        from_agent="gemini/sender",
        to_agent=str(OWNER),
        **{"from": "sender"},
    )
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OTHER, now=NOW)

    service.role_adopt(
        "receiver",
        "deployer",
        OTHER,
        OWNER,
        message_ids=("legacy-exact-reply",),
        approved=True,
        now=NOW,
    )
    result = StatusEngine(service.store).snapshot(now=NOW)[0]

    assert result.id == "legacy-exact-reply"
    assert result.expected_role == "deployer"
    assert result.routing_error is None


def test_role_adopt_requires_approval_and_current_role_owner(
    make_project: object, spool: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    service = operations(spool)
    service.role_acquire("receiver", "deployer", OWNER, now=NOW)

    with pytest.raises(OperationError, match="approval"):
        service.role_adopt("receiver", "deployer", OWNER, OTHER, approved=False, now=NOW)
    with pytest.raises(OperationError, match="current role owner"):
        service.role_adopt("receiver", "deployer", OTHER, OWNER, approved=True, now=NOW)


def test_role_transfer_reclaim_race_has_one_winner(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")  # type: ignore[operator]
    initial = operations(spool)
    initial.role_acquire("receiver", "deployer", OWNER, now=NOW)
    service = operations(spool)
    third = AgentId.parse("gemini/third-session")
    start_barrier = Barrier(2)
    lock_barrier = Barrier(2)
    real_flock = fcntl.flock

    def synchronized_flock(fd: int, operation: int) -> None:
        if operation == fcntl.LOCK_EX:
            lock_barrier.wait(timeout=2)
        real_flock(fd, operation)

    monkeypatch.setattr("agent_mail.services.fcntl.flock", synchronized_flock)

    def transfer() -> bool:
        start_barrier.wait(timeout=2)
        try:
            service.role_transfer("receiver", "deployer", OWNER, third, now=NOW)
        except OperationError:
            return False
        return True

    def reclaim() -> bool:
        start_barrier.wait(timeout=2)
        try:
            service.role_reclaim("receiver", "deployer", OTHER, approved=True, now=NOW)
        except OperationError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(transfer), executor.submit(reclaim)]
        results = [future.result() for future in futures]

    assert sorted(results) == [False, True]
