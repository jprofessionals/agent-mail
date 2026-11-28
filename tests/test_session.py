from __future__ import annotations

import errno
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from agent_mail.models import AgentId
from agent_mail.services import MailOperations, OperationError
from agent_mail.session import (
    MailboxScope,
    check_mailbox,
    mailbox_scope,
    session_context,
    wait_for_mail,
)
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore
from agent_mail.watcher import PollingWatcher
from tests.test_status import write_message

OWNER = AgentId.parse("codex/owner")
OTHER = AgentId.parse("claude/other")


@pytest.mark.parametrize("failure", ["startup", "refresh", "read"])
@pytest.mark.parametrize("outcome", ["arrival", "timeout", "transfer"])
def test_wait_watch_failure_uses_bounded_local_scans(
    make_project: object,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    outcome: str,
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    operations = MailOperations(AgentMailStore(spool))
    operations.role_acquire("receiver", "reviewer", OWNER)
    clock = [0.0]
    sleeps: list[float] = []
    closed: list[bool] = []

    class BrokenWatcher:
        def __init__(self, _engine: StatusEngine) -> None:
            if failure == "startup":
                raise OSError(errno.ENOSPC, "watch limit reached")

        def refresh_directories(self) -> None:
            if failure == "refresh":
                raise OSError(errno.ENOSPC, "watch limit reached")

        def wait(self, _timeout: float) -> None:
            raise OSError(errno.EBADF, "watch descriptor closed")

        def close(self) -> None:
            closed.append(True)

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds
        if outcome == "arrival":
            write_message(
                project / "roles" / "reviewer" / "inbox",
                "unrelated",
                to="receiver",
                to_role="reviewer",
                thread="other",
            )
            write_message(
                project / "roles" / "reviewer" / "inbox",
                "matching",
                to="receiver",
                to_role="reviewer",
                thread="expected",
            )
        elif outcome == "transfer":
            operations.role_transfer("receiver", "reviewer", OWNER, OTHER)

    monkeypatch.setattr("agent_mail.session.InotifyWatcher", BrokenWatcher)
    monkeypatch.setattr("agent_mail.session.boottime", lambda: clock[0])
    monkeypatch.setattr("agent_mail.session.time.sleep", sleep)
    engine = StatusEngine(AgentMailStore(spool))
    scope = MailboxScope("receiver", OWNER, "reviewer")
    if outcome == "transfer":
        with pytest.raises(OperationError, match="no longer owns"):
            wait_for_mail(engine, scope, thread="expected", timeout_seconds=12)
    else:
        result = wait_for_mail(engine, scope, thread="expected", timeout_seconds=12)
        if outcome == "arrival":
            assert result["message"]["id"] == "matching"
        else:
            assert result["event"] == "mail-wait-timeout"
    assert sleeps == ([5, 5, 2] if outcome == "timeout" else [5])
    assert closed == ([] if failure == "startup" else [True])


def test_wait_checks_backlog_and_zero_timeout_without_allocating_watches(
    make_project: object,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    scope = MailboxScope("receiver", OWNER, None)
    engine = StatusEngine(AgentMailStore(spool))

    def forbidden_watch(_engine: StatusEngine) -> None:
        pytest.fail("a ready or expired wait must not allocate a watch")

    monkeypatch.setattr("agent_mail.session.InotifyWatcher", forbidden_watch)
    assert wait_for_mail(engine, scope, timeout_seconds=0)["event"] == "mail-wait-timeout"
    write_message(
        project / "agents" / OWNER.kind / OWNER.native_id / "inbox",
        "ready",
        to="receiver",
        to_agent=str(OWNER),
    )
    assert wait_for_mail(engine, scope, timeout_seconds=0)["message"]["id"] == "ready"


def test_context_requires_a_role_instead_of_silently_using_none(
    make_project: object, spool: Path
) -> None:
    make_project("sender")  # type: ignore[operator]

    context = session_context(AgentMailStore(spool), "sender", OWNER)

    assert context.state == "role-required"
    assert context.role is None
    assert context.writable is False
    assert context.required_action == "select-or-define-role"


def test_context_auto_selects_exactly_one_owned_role(make_project: object, spool: Path) -> None:
    make_project("sender")  # type: ignore[operator]
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("sender", "requester", OWNER)

    context = session_context(AgentMailStore(spool), "sender", OWNER)

    assert context.state == "selected"
    assert context.role == "requester"
    assert context.writable is True


def test_context_requires_selection_when_session_owns_multiple_roles(
    make_project: object, spool: Path
) -> None:
    make_project("sender")  # type: ignore[operator]
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("sender", "requester", OWNER)
    service.role_acquire("sender", "reviewer", OWNER)

    context = session_context(AgentMailStore(spool), "sender", OWNER)

    assert context.state == "selection-required"
    assert context.owned_roles == ("requester", "reviewer")


def test_context_names_the_required_action_for_an_explicit_role(
    make_project: object, spool: Path
) -> None:
    make_project("sender")  # type: ignore[operator]
    MailOperations(AgentMailStore(spool)).role_acquire("sender", "occupied", OTHER)
    store = AgentMailStore(spool)

    available = session_context(store, "sender", OWNER, role="new-role")
    occupied = session_context(store, "sender", OWNER, role="occupied")

    assert (available.state, available.required_action) == ("available", "acquire")
    assert (occupied.state, occupied.required_action) == ("owned-by-other", "reclaim")
    assert str(OTHER) in occupied.reason


def test_mailbox_check_only_returns_selected_role_mail(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("receiver", "deployer", OWNER)
    service.role_acquire("receiver", "reviewer", OTHER)
    write_message(
        project / "roles" / "deployer" / "inbox",
        "mine",
        protocol=3,
        to="receiver",
        to_role="deployer",
        from_agent=str(OTHER),
    )
    write_message(
        project / "roles" / "reviewer" / "inbox",
        "theirs",
        protocol=3,
        to="receiver",
        to_role="reviewer",
        from_agent=str(OTHER),
    )
    store = AgentMailStore(spool)
    scope = mailbox_scope(store, "receiver", OWNER, role=None, exact=False)

    payload = check_mailbox(StatusEngine(store), scope)

    assert [message["id"] for message in payload["messages"]] == ["mine"]
    assert payload["messages"][0]["needs_reply"] is True
    assert payload["exact_mail"] is None


def test_role_check_surfaces_unfiltered_own_exact_backlog_without_claiming(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    store = AgentMailStore(spool)
    service = MailOperations(store)
    service.role_acquire("receiver", "deployer", OWNER)
    direct = project / "agents" / OWNER.kind / OWNER.native_id / "inbox"
    own = write_message(
        direct,
        "own-direct",
        protocol=3,
        to="receiver",
        to_agent=str(OWNER),
        from_agent=str(OTHER),
    )
    write_message(
        project / "agents" / OTHER.kind / OTHER.native_id / "inbox",
        "foreign-direct",
        protocol=3,
        to="receiver",
        to_agent=str(OTHER),
        from_agent=str(OWNER),
    )
    scope = MailboxScope("receiver", OWNER, "deployer")

    payload = check_mailbox(StatusEngine(store), scope, thread="unmatched")

    assert payload["count"] == 0
    assert payload["messages"] == []
    assert payload["exact_mail"] == {
        "address": f"receiver@{OWNER}",
        "pending_count": 1,
        "message_ids": ["own-direct"],
    }
    exact = check_mailbox(StatusEngine(store), MailboxScope("receiver", OWNER, None))
    assert [message["id"] for message in exact["messages"]] == ["own-direct"]
    assert exact["exact_mail"] is None
    assert service.claim_next("receiver", "deployer", OWNER) is None
    assert own.exists()


def test_exact_mailbox_is_always_an_explicit_choice(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    store = AgentMailStore(spool)

    with pytest.raises(OperationError, match="owns no role"):
        mailbox_scope(store, "receiver", OWNER, role=None, exact=False)

    assert mailbox_scope(store, "receiver", OWNER, role=None, exact=True).kind == "exact-agent"


def test_wait_is_one_shot_and_observes_new_reply(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("receiver", "deployer", OWNER)
    scope = MailboxScope("receiver", OWNER, "deployer")
    ready = Event()

    class ReadyWatcher(PollingWatcher):
        def __init__(self, engine: StatusEngine) -> None:
            super().__init__(engine)
            ready.set()

        def wait(self, timeout_seconds: float | None) -> bool:
            return super().wait(min(timeout_seconds or 0.01, 0.01))

    monkeypatch.setattr("agent_mail.session.InotifyWatcher", ReadyWatcher)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            wait_for_mail,
            StatusEngine(AgentMailStore(spool)),
            scope,
            reply_to="parent",
            timeout_seconds=2,
        )
        assert ready.wait(1)
        write_message(
            project / "roles" / "deployer" / "inbox",
            "reply",
            protocol=3,
            type="reply",
            in_reply_to="parent",
            to="receiver",
            to_role="deployer",
            from_agent=str(OTHER),
        )
        result = future.result(timeout=2)

    assert result["event"] == "mail-arrived"
    assert result["message"]["id"] == "reply"


def test_wait_ignores_mail_the_session_already_claimed(make_project: object, spool: Path) -> None:
    # A session keeps a request in processing while it waits for the next mail
    # on the same thread; that request must not count as new mail.
    project = make_project("receiver")  # type: ignore[operator]
    store = AgentMailStore(spool)
    service = MailOperations(store)
    service.role_acquire("receiver", "deployer", OWNER)
    write_message(
        project / "roles" / "deployer" / "inbox",
        "request",
        protocol=3,
        thread="t1",
        to="receiver",
        to_role="deployer",
        from_agent=str(OTHER),
    )
    assert service.claim_next("receiver", "deployer", OWNER) is not None
    scope = MailboxScope("receiver", OWNER, "deployer")

    waited = wait_for_mail(StatusEngine(store), scope, thread="t1", timeout_seconds=0)
    checked = check_mailbox(StatusEngine(store), scope, thread="t1")

    assert waited["event"] == "mail-wait-timeout"
    # check still shows it: it inspects the role's mail, claimed or not.
    assert [message["id"] for message in checked["messages"]] == ["request"]


def test_wait_stops_when_role_is_transferred(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")  # type: ignore[operator]
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("receiver", "deployer", OWNER)
    scope = MailboxScope("receiver", OWNER, "deployer")
    ready = Event()

    class ReadyWatcher(PollingWatcher):
        def __init__(self, engine: StatusEngine) -> None:
            super().__init__(engine)
            ready.set()

        def wait(self, timeout_seconds: float | None) -> bool:
            return super().wait(min(timeout_seconds or 0.01, 0.01))

    monkeypatch.setattr("agent_mail.session.InotifyWatcher", ReadyWatcher)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            wait_for_mail,
            StatusEngine(AgentMailStore(spool)),
            scope,
            reply_to="parent",
            timeout_seconds=2,
        )
        assert ready.wait(1)
        service.role_transfer("receiver", "deployer", OWNER, OTHER)
        with pytest.raises(OperationError, match="no longer owns"):
            future.result(timeout=2)


def test_exact_wait_observes_a_newly_created_session_queue(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project("sender")  # type: ignore[operator]
    receiver = make_project("receiver")  # type: ignore[operator]
    write_message(
        receiver / "archive",
        "parent",
        protocol=3,
        status="done",
        **{"from": "sender"},
        to="receiver",
        from_agent=str(OWNER),
    )
    scope = MailboxScope("sender", OWNER, None)
    ready = Event()

    class ReadyWatcher(PollingWatcher):
        def __init__(self, engine: StatusEngine) -> None:
            super().__init__(engine)
            ready.set()

        def wait(self, timeout_seconds: float | None) -> bool:
            return super().wait(min(timeout_seconds or 0.01, 0.01))

    monkeypatch.setattr("agent_mail.session.InotifyWatcher", ReadyWatcher)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            wait_for_mail,
            StatusEngine(AgentMailStore(spool)),
            scope,
            reply_to="parent",
            timeout_seconds=2,
        )
        assert ready.wait(1)
        write_message(
            project / "agents" / OWNER.kind / OWNER.native_id / "inbox",
            "exact-reply",
            protocol=3,
            type="reply",
            in_reply_to="parent",
            to="sender",
            to_agent=str(OWNER),
            from_agent=str(OTHER),
        )
        result = future.result(timeout=2)

    assert result["event"] == "mail-arrived"
    assert result["message"]["id"] == "exact-reply"


def test_unverifiable_owner_still_reads_owned_by_other(make_project: object, spool: Path) -> None:
    make_project("receiver")  # type: ignore[operator]
    store = AgentMailStore(spool)
    MailOperations(store).role_acquire("receiver", "reviewer", AgentId.parse("codex/unpinned"))

    context = session_context(
        store, "receiver", AgentId.parse("codex/someone-else"), role="reviewer"
    )

    assert context.state == "owned-by-other"
    assert context.required_action == "reclaim"
