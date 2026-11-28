from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any

import pytest
import yaml
from mcp.server.fastmcp.exceptions import ToolError

from agent_mail.identity import NATIVE_ID_VARIABLES
from agent_mail.liveness import OwnerProcess
from agent_mail.mcp_server import create_server
from agent_mail.models import AgentId, QueueKind
from agent_mail.registry import ProjectRegistry
from agent_mail.services import MailOperations, OperationError
from agent_mail.session_notifications import pending_hints
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore
from agent_mail.wake import WakeConfig, WakeRequest, plan_wakes
from tests.test_status import write_message


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [({}, 30), ({"timeout_seconds": None}, 30), ({"timeout_seconds": 60}, 60)],
)
def test_mcp_wait_passes_a_bounded_duration_to_shared_wait(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
    expected: float,
) -> None:
    make_project("receiver")
    agent = AgentId.parse("codex/wait-test")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", agent)
    server = create_server(
        root=spool,
        environment={"AGENT_MAIL_PROJECT": "receiver", "AGENT_MAIL_AGENT_ID": str(agent)},
    )
    durations = []

    def wait_stub(*args: Any, **kwargs: Any) -> dict[str, Any]:
        durations.append(kwargs["timeout_seconds"])
        return {"event": "mail-wait-timeout"}

    monkeypatch.setattr("agent_mail.mcp_server.wait_for_mail", wait_stub)

    async def scenario() -> None:
        await server.call_tool("open_session", {})
        await server.call_tool("wait", arguments)
        for duration in (-1, 600, float("inf"), float("nan")):
            with pytest.raises(ToolError, match="finite and between 0 and 60"):
                await server.call_tool("wait", {"timeout_seconds": duration})

    asyncio.run(scenario())
    assert durations == [expected]


PIN = OwnerProcess(4321, 77, 4026531836, "boot-a")


def serve(spool: Path, agent: AgentId) -> Any:
    return create_server(
        root=spool,
        environment={"AGENT_MAIL_PROJECT": "receiver", "AGENT_MAIL_AGENT_ID": str(agent)},
    )


def test_t3_binding_keeps_native_identity_and_does_not_acquire_or_retarget_roles(
    make_project: Any,
    spool: Path,
) -> None:
    make_project("receiver")
    server = create_server(root=spool, environment={"AGENT_MAIL_PROJECT": "receiver"})
    native = "codex/native-session"
    thread = "00000000-0000-4000-8000-000000000001"

    async def scenario() -> None:
        _content, context = await server.call_tool(
            "open_session", {"agent_id": native, "t3_thread_id": thread}
        )
        assert context["agent"] == native
        assert context["state"] == "role-required"
        assert context["notifications"]["transport"] == "t3-cli"
        assert context["notifications"]["t3_thread_id"] == thread
        _content, same = await server.call_tool("open_session", {})
        assert same["notifications"] == context["notifications"]
        with pytest.raises(ToolError, match="connection's T3 binding"):
            await server.call_tool(
                "open_session", {"t3_thread_id": "11111111-1111-4111-8111-111111111111"}
            )
        with pytest.raises(ToolError, match="harness identity"):
            await server.call_tool("open_session", {"agent_id": "codex/another"})
        _content, selected = await server.call_tool(
            "open_session", {"role": "reviewer", "acquire": True, "t3_thread_id": thread}
        )
        assert selected["state"] == "selected"
        assert selected["agent"] == native

    asyncio.run(scenario())
    assert str(AgentMailStore(spool).role_owner("receiver", "reviewer").agent) == native


@pytest.mark.parametrize("identity", [None, "claude/native"])
def test_t3_binding_requires_codex_identity_without_acquiring_a_role(
    make_project: Any,
    spool: Path,
    identity: str | None,
) -> None:
    make_project("receiver")
    server = create_server(root=spool, environment={"AGENT_MAIL_PROJECT": "receiver"})
    with pytest.raises(ToolError, match="native Codex agent_id"):
        asyncio.run(
            server.call_tool(
                "open_session",
                {
                    "agent_id": identity,
                    "t3_thread_id": "00000000-0000-4000-8000-000000000001",
                    "role": "reviewer",
                    "acquire": True,
                },
            )
        )
    assert AgentMailStore(spool).role_owner("receiver", "reviewer") is None


def test_invalid_t3_binding_cannot_acquire_a_role(make_project: Any, spool: Path) -> None:
    make_project("receiver")
    server = serve(spool, AgentId.parse("codex/native"))
    with pytest.raises(ToolError, match="T3 conversation UUID"):
        asyncio.run(
            server.call_tool(
                "open_session",
                {
                    "t3_thread_id": "not-a-t3-id",
                    "role": "reviewer",
                    "acquire": True,
                },
            )
        )
    assert AgentMailStore(spool).role_owner("receiver", "reviewer") is None


def test_roleless_mcp_reply_and_finish_are_bound_to_project_and_processing_owner(
    make_project: Any,
    spool: Path,
) -> None:
    make_project("sender")
    receiver = make_project("receiver")
    foreign = make_project("foreign")
    agent = AgentId.parse("codex/shared-owner")
    other = AgentId.parse("claude/other")
    operations = MailOperations(AgentMailStore(spool))
    for project, message_id, owner in [
        (receiver, "mine", agent),
        (receiver, "theirs", other),
        (foreign, "elsewhere", agent),
    ]:
        write_message(
            project / "inbox", message_id, protocol=3, to=project.name, from_agent=str(other)
        )
        operations.claim(message_id, owner)
    server = serve(spool, agent)

    async def scenario() -> None:
        await server.call_tool("open_session", {})
        for tool in ("reply", "finish"):
            for message_id in ("theirs", "elsewhere"):
                args = {"message_id": message_id}
                if tool == "reply":
                    args["body"] = "Forbidden"
                with pytest.raises(ToolError, match=r"processing owner|project.*binding"):
                    await server.call_tool(tool, args)
        await server.call_tool("reply", {"message_id": "mine", "body": "Handled"})
        await server.call_tool("finish", {"message_id": "mine"})
        with pytest.raises(ToolError, match="select an owned role"):
            await server.call_tool("send", {"to": "sender", "body": "No general authority"})

    asyncio.run(scenario())
    store = AgentMailStore(spool)
    assert store.find_message("mine").status == "done"
    assert store.find_message("theirs").status == "in-progress"
    assert store.find_message("elsewhere").status == "in-progress"
    replies = [m for m in store.messages() if m.in_reply_to == "mine"]
    assert len(replies) == 1
    assert replies[0].to_agent == other


def write_direct(project: Path, message_id: str, agent: AgentId, **fields: Any) -> Path:
    return write_message(
        project / "agents" / agent.kind / agent.native_id / "inbox",
        message_id,
        protocol=3,
        to=project.name,
        to_agent=str(agent),
        from_agent="claude/sender",
        **fields,
    )


def test_session_without_a_role_claims_replies_to_and_finishes_its_direct_mail(
    make_project: Any, spool: Path
) -> None:
    make_project("sender")
    receiver = make_project("receiver")
    agent = AgentId.parse("codex/direct-owner")
    write_direct(receiver, "first", agent, delivered_at="2026-01-01T00:00:00+00:00")
    write_direct(receiver, "second", agent, delivered_at="2026-01-02T00:00:00+00:00")
    server = serve(spool, agent)

    async def scenario() -> None:
        await server.call_tool("open_session", {})
        _content, pending = await server.call_tool("check", {"exact": True})
        assert [message["id"] for message in pending["messages"]] == ["first", "second"]
        _content, claimed = await server.call_tool("next", {"exact": True})
        assert claimed["event"] == "claimed"
        assert claimed["message"]["id"] == "first"
        await server.call_tool("reply", {"message_id": "first", "body": "Handled"})
        await server.call_tool("finish", {"message_id": "first"})
        _content, remaining = await server.call_tool("check", {"exact": True})
        assert [message["id"] for message in remaining["messages"]] == ["second"]

    asyncio.run(scenario())
    store = AgentMailStore(spool)
    assert store.find_message("first").status == "done"
    assert store.find_message("second").status == "open"
    replies = [m for m in store.messages() if m.in_reply_to == "first"]
    assert [str(reply.to_agent) for reply in replies] == ["claude/sender"]


def test_exact_next_needs_an_identity_and_never_claims_another_sessions_mail(
    make_project: Any, spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receiver = make_project("receiver")
    other = AgentId.parse("claude/other")
    foreign = write_direct(receiver, "theirs", other)
    server = serve(spool, AgentId.parse("codex/direct-owner"))

    async def scenario() -> None:
        await server.call_tool("open_session", {})
        _content, result = await server.call_tool("next", {"exact": True})
        assert result == {"schema_version": 1, "event": "empty"}

    asyncio.run(scenario())
    assert foreign.exists()

    monkeypatch.chdir(tmp_path)
    unbound = create_server(root=spool, environment={"AGENT_MAIL_PROJECT": "receiver"})
    for arguments, tool in (({"exact": True}, "next"), ({"exact": True}, "check")):
        with pytest.raises(ToolError, match="exact identity"):
            asyncio.run(unbound.call_tool(tool, arguments))


def test_role_next_and_exact_next_stay_separate_mailboxes(make_project: Any, spool: Path) -> None:
    make_project("sender")
    receiver = make_project("receiver")
    agent = AgentId.parse("codex/both")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", agent)
    write_direct(receiver, "direct", agent)
    write_message(
        receiver / "roles" / "reviewer" / "inbox",
        "role-mail",
        protocol=3,
        to="receiver",
        to_role="reviewer",
        from_agent="claude/sender",
    )
    server = serve(spool, agent)

    async def scenario() -> None:
        await server.call_tool("open_session", {})
        _content, role_claim = await server.call_tool("next", {})
        assert role_claim["message"]["id"] == "role-mail"
        _content, empty = await server.call_tool("next", {})
        assert empty["event"] == "empty"
        _content, direct_claim = await server.call_tool("next", {"exact": True})
        assert direct_claim["message"]["id"] == "direct"
        # A role owner's direct claim stays roleless, so the role does not sign its reply.
        await server.call_tool("reply", {"message_id": "direct", "body": "Handled"})
        await server.call_tool("finish", {"message_id": "direct"})

    asyncio.run(scenario())
    store = AgentMailStore(spool)
    assert store.find_message("direct").status == "done"
    replies = [m for m in store.messages() if m.in_reply_to == "direct"]
    assert [reply.from_role for reply in replies] == [None]


def test_claimed_direct_mail_leaves_the_pending_hints(make_project: Any, spool: Path) -> None:
    receiver = make_project("receiver")
    agent = AgentId.parse("codex/hinted")
    store = AgentMailStore(spool)
    MailOperations(store).role_acquire("receiver", "reviewer", agent)
    write_direct(receiver, "direct", agent)
    server = serve(spool, agent)

    def hints() -> dict[str, dict[str, Any]]:
        return pending_hints(StatusEngine(AgentMailStore(spool)), "receiver", agent)

    assert hints().keys() == {"exact:direct"}

    async def scenario() -> None:
        await server.call_tool("open_session", {})
        await server.call_tool("next", {"exact": True})

    asyncio.run(scenario())
    assert hints() == {}


def test_exact_next_reports_deferred_direct_mail(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_mail.config import Configuration

    receiver = make_project("receiver")
    config = Configuration()
    config.write({"schema": 1, "wake": {"exchanges_per_thread": 2}})
    now = datetime.now(UTC)
    monkeypatch.setattr("agent_mail.services.utc_now", lambda: now)
    monkeypatch.setattr("agent_mail.thread_guard.utc_now", lambda: now)
    agent = AgentId.parse("codex/cooldown")
    for identifier in ("one", "two"):
        write_direct(receiver, identifier, agent, thread="busy", delivered_at=now.isoformat())
    server = create_server(
        root=spool,
        environment={
            "AGENT_MAIL_PROJECT": "receiver",
            "AGENT_MAIL_AGENT_ID": str(agent),
            "AGENT_MAIL_CONFIG": str(config.path),
        },
    )

    async def scenario() -> None:
        await server.call_tool("open_session", {})
        _content, result = await server.call_tool("next", {"exact": True})
        assert result["event"] == "empty"
        assert "busy" in result["deferred_threads"]

    asyncio.run(scenario())
    assert AgentMailStore(spool).find_message("one").status == "open"


@pytest.mark.parametrize("bound", [True, False])
def test_open_session_answers_and_names_the_stage_when_the_unclaimed_scan_stalls(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch, bound: bool
) -> None:
    make_project("receiver")
    agent = AgentId.parse("codex/stalled")
    released = Event()

    def stalled(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        released.wait(10)
        return {"roles": []}

    monkeypatch.setattr("agent_mail.mcp_server.unclaimed_roles", stalled)
    monkeypatch.setattr("agent_mail.mcp_server.OPEN_SESSION_SECONDS", 0.05)
    server = (
        serve(spool, agent)
        if bound
        else create_server(root=spool, environment={"AGENT_MAIL_PROJECT": "receiver"})
    )
    arguments = {"role": "reviewer", "acquire": True} if bound else {}
    started = time.monotonic()
    try:
        _content, context = asyncio.run(server.call_tool("open_session", arguments))
    finally:
        released.set()

    assert time.monotonic() - started < 5
    assert context["unclaimed"] == []
    assert "unclaimed scan" in context["unclaimed_error"]
    assert context["state"] == ("selected" if bound else "identity-required")
    if bound:
        owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
        assert owner is not None and owner.agent == agent


def test_open_session_fails_naming_the_stage_when_a_role_lock_stays_held(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project("receiver")
    agent = AgentId.parse("codex/blocked")
    (project / "roles" / "reviewer").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("agent_mail.mcp_server.OPEN_SESSION_SECONDS", 0.2)
    server = serve(spool, agent)
    descriptor = os.open(project / "roles" / "reviewer", os.O_RDONLY | os.O_DIRECTORY)
    started = time.monotonic()
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        with pytest.raises(ToolError, match="stage role_mutation did not finish"):
            asyncio.run(server.call_tool("open_session", {"role": "reviewer", "acquire": True}))
        assert time.monotonic() - started < 5
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    # The abandoned worker finishes the acquire, and a later call shows it.
    store = AgentMailStore(spool)
    deadline = time.monotonic() + 5
    while store.role_owner("receiver", "reviewer") is None and time.monotonic() < deadline:
        time.sleep(0.01)
    monkeypatch.setattr("agent_mail.mcp_server.OPEN_SESSION_SECONDS", 5)
    _content, context = asyncio.run(server.call_tool("open_session", {"role": "reviewer"}))
    assert context["state"] == "selected"


def test_open_session_reports_a_role_released_while_its_scan_ran(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")
    agent = AgentId.parse("codex/released")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", agent)
    entered, released = Event(), Event()

    def held_scan(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        entered.set()
        released.wait(5)
        return {"roles": []}

    monkeypatch.setattr("agent_mail.mcp_server.unclaimed_roles", held_scan)
    server = serve(spool, agent)

    async def scenario() -> dict[str, Any]:
        opening = asyncio.create_task(server.call_tool("open_session", {"role": "reviewer"}))
        await asyncio.to_thread(entered.wait, 5)
        await server.call_tool("release_role", {})
        released.set()
        _content, context = await opening
        return context  # type: ignore[no-any-return]

    context = asyncio.run(scenario())

    assert context["owned_roles"] == []
    assert context["writable"] is False
    with pytest.raises(ToolError, match="select an owned role"):
        asyncio.run(server.call_tool("next", {}))


def test_open_session_does_not_reparse_archived_mail_between_calls(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project("receiver")
    write_message(
        project / "roles" / "reviewer" / "inbox",
        "live",
        protocol=3,
        to="receiver",
        to_role="reviewer",
        from_agent="claude/sender",
    )
    write_message(project / "archive", "old", protocol=3, to="receiver", from_agent="claude/sender")
    archived = []
    original = AgentMailStore.parse_message

    def counting(self: AgentMailStore, path: Path, location: Any, **kwargs: Any) -> Any:
        if location.kind is QueueKind.ARCHIVE:
            archived.append(path.name)
        return original(self, path, location, **kwargs)

    monkeypatch.setattr(AgentMailStore, "parse_message", counting)
    server = serve(spool, AgentId.parse("codex/warm"))

    async def scenario() -> None:
        await server.call_tool("open_session", {})
        assert archived == ["old.md"]
        await server.call_tool("open_session", {})

    asyncio.run(scenario())

    assert archived == ["old.md"]


def test_open_session_reports_binding_and_server_diagnostics(
    make_project: Any,
    spool: Path,
    tmp_path: Path,
) -> None:
    make_project("receiver")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    registry = ProjectRegistry(AgentMailStore(spool))
    registry.register("receiver", checkout)
    agent = AgentId.parse("codex/diagnostics")
    server = create_server(
        root=spool, cwd=checkout, environment={"AGENT_MAIL_AGENT_ID": str(agent)}
    )
    checkout.rmdir()  # distinguish a known registry path from an existing checkout
    _content, context = asyncio.run(server.call_tool("open_session", {}))
    assert context["project_binding"] == {
        "environment_project": None,
        "checkout_project": "receiver",
        "cwd": str(checkout),
        "effective_project": "receiver",
        "source": "checkout",
        "conflict": False,
        "registered_checkout": str(checkout),
        "registered_checkout_exists": False,
    }
    diagnostics = context["diagnostics"]
    assert diagnostics["server_pid"] == os.getpid()
    assert diagnostics["server_version"]
    assert diagnostics["total_seconds"] >= 0
    assert {"validation", "context", "pinning", "notifications", "unclaimed", "registry"} <= set(
        diagnostics["stages_seconds"]
    )


@pytest.mark.parametrize("entry", ["startup", "open_session"])
def test_open_session_logs_blocked_stage_before_role_lock_is_released(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    entry: str,
) -> None:
    project = make_project("receiver")
    agent = AgentId.parse("codex/lock-diagnostics")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", agent)
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: PIN)
    server = serve(spool, agent) if entry == "open_session" else None
    entered = Event()
    original = MailOperations.role_refresh_process

    def observe(self: Any, *args: Any, **kwargs: Any) -> Any:
        entered.set()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(MailOperations, "role_refresh_process", observe)
    descriptor = os.open(project / "roles" / "reviewer", os.O_RDONLY | os.O_DIRECTORY)
    caplog.set_level(logging.INFO, logger="agent_mail.mcp_server")
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        with ThreadPoolExecutor(max_workers=1) as worker:

            def open_with_optional_startup() -> Any:
                active_server = server or serve(spool, agent)
                return asyncio.run(active_server.call_tool("open_session", {}))

            future = worker.submit(open_with_optional_startup)
            try:
                assert entered.wait(2)
                assert not future.done()
                assert any("stage=pinning start" in r.message for r in caplog.records)
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            _content, context = future.result(timeout=2)
    finally:
        os.close(descriptor)
    assert context["state"] == "selected"
    assert context["diagnostics"]["stages_seconds"]["pinning"] >= 0


def test_mcp_acquire_pins_the_role_to_the_client_process(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")
    agent = AgentId.parse("codex/pinned")
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: PIN)
    server = serve(spool, agent)

    asyncio.run(server.call_tool("open_session", {"role": "reviewer", "acquire": True}))

    owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
    assert owner is not None
    assert (owner.pid, owner.pid_start, owner.pid_ns, owner.boot_id) == (
        4321,
        77,
        4026531836,
        "boot-a",
    )


def test_resumed_session_re_pins_its_dead_claim(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    dead_process: OwnerProcess,
    live_process: OwnerProcess,
) -> None:
    make_project("receiver")
    agent = AgentId.parse("claude/resumed")
    MailOperations(AgentMailStore(spool)).role_acquire(
        "receiver", "reviewer", agent, process=dead_process
    )
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: live_process)
    server = serve(spool, agent)

    asyncio.run(server.call_tool("open_session", {}))

    owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
    assert owner is not None and owner.pid == os.getpid()


def test_open_session_leaves_a_live_pin_alone(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_process: OwnerProcess,
) -> None:
    make_project("receiver")
    agent = AgentId.parse("claude/twice")
    MailOperations(AgentMailStore(spool)).role_acquire(
        "receiver", "reviewer", agent, process=live_process
    )
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: PIN)
    server = serve(spool, agent)

    asyncio.run(server.call_tool("open_session", {}))

    owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
    assert owner is not None and owner.pid == os.getpid()


def test_role_held_by_a_dead_session_is_available_to_acquire(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    dead_process: OwnerProcess,
) -> None:
    make_project("receiver")
    MailOperations(AgentMailStore(spool)).role_acquire(
        "receiver", "reviewer", AgentId.parse("codex/crashed"), process=dead_process
    )
    agent = AgentId.parse("codex/successor")
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: PIN)
    server = serve(spool, agent)

    async def scenario() -> tuple[Any, Any]:
        inspected = await server.call_tool("open_session", {"role": "reviewer"})
        acquired = await server.call_tool("open_session", {"role": "reviewer", "acquire": True})
        return inspected, acquired

    inspected, _acquired = asyncio.run(scenario())

    assert "no longer running" in str(inspected)
    owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
    assert owner is not None and owner.agent == agent


def test_open_session_survives_a_role_reaped_during_re_pin(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_process: OwnerProcess,
) -> None:
    make_project("receiver")
    agent = AgentId.parse("claude/raced")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", agent)

    def reaped_meanwhile(*args: object) -> bool:
        raise OperationError("role vanished")

    monkeypatch.setattr(MailOperations, "role_refresh_process", reaped_meanwhile)
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: live_process)
    server = serve(spool, agent)

    result = asyncio.run(server.call_tool("open_session", {}))

    assert "session-context" in str(result)


def test_server_start_re_pins_this_sessions_dead_claims(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    dead_process: OwnerProcess,
    live_process: OwnerProcess,
) -> None:
    make_project("receiver")
    agent = AgentId.parse("claude/resumed-quietly")
    MailOperations(AgentMailStore(spool)).role_acquire(
        "receiver", "reviewer", agent, process=dead_process
    )
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: live_process)

    serve(spool, agent)  # no tool call at all

    owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
    assert owner is not None and owner.pid == os.getpid()


def test_legacy_unpinned_claim_is_pinned_by_its_owner(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_process: OwnerProcess,
) -> None:
    make_project("receiver")
    agent = AgentId.parse("codex/legacy")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", agent)
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: live_process)
    server = serve(spool, agent)

    asyncio.run(server.call_tool("open_session", {}))

    owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
    assert owner is not None and owner.pid_ns == live_process.pid_ns


def test_role_tool_re_pins_a_claim_whose_pin_went_stale(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    dead_process: OwnerProcess,
    live_process: OwnerProcess,
) -> None:
    make_project("receiver")
    agent = AgentId.parse("claude/selected")
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: live_process)
    server = serve(spool, agent)
    asyncio.run(server.call_tool("open_session", {"role": "reviewer", "acquire": True}))
    owner_file = spool / "receiver" / "roles" / "reviewer" / "owner.yaml"
    data = yaml.safe_load(owner_file.read_text(encoding="utf-8"))
    data.update(pid=dead_process.pid, pid_start=dead_process.pid_start)
    owner_file.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    asyncio.run(server.call_tool("check", {}))

    owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
    assert owner is not None and owner.pid == os.getpid()


def test_one_corrupt_claim_does_not_block_re_pinning_the_others(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    dead_process: OwnerProcess,
    live_process: OwnerProcess,
) -> None:
    make_project("receiver")
    agent = AgentId.parse("claude/two-roles")
    operations = MailOperations(AgentMailStore(spool))
    operations.role_acquire("receiver", "alpha", agent, process=dead_process)
    operations.role_acquire("receiver", "beta", agent, process=dead_process)
    # alpha sorts first, so it is read before beta.
    corrupt = spool / "receiver" / "roles" / "alpha" / "owner.yaml"
    corrupt.write_text("{not: [yaml", encoding="utf-8")
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: live_process)

    serve(spool, agent)

    owner = AgentMailStore(spool).role_owner("receiver", "beta")
    assert owner is not None and owner.pid == os.getpid()


def test_woken_session_records_its_spawn_token_on_acquire(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")
    agent = AgentId.parse("codex/woken")
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: PIN)
    server = create_server(
        root=spool,
        environment={
            "AGENT_MAIL_PROJECT": "receiver",
            "AGENT_MAIL_AGENT_ID": str(agent),
            "AGENT_SESSIONS_SPAWN_TOKEN": "token-1",
        },
    )

    asyncio.run(server.call_tool("open_session", {"role": "reviewer", "acquire": True}))

    owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
    assert owner is not None and owner.spawn_token == "token-1"


def charter_call(charter: str) -> dict[str, Any]:
    """The open_session arguments the charter tells a woken session to pass."""
    match = re.search(r"open_session\(([^)]*)\)", charter)
    assert match is not None, charter
    arguments: dict[str, Any] = {}
    for key, value in re.findall(r'(\w+)=("[^"]*"|true|false)', match.group(1)):
        arguments[key] = value.strip('"') if value.startswith('"') else value == "true"
    return arguments


def pending_wake(spool: Path, checkout: Path) -> tuple[AgentMailStore, WakeRequest]:
    """A registered checkout, one pending message, and its wake begun as the daemon would."""
    (checkout / "src").mkdir(parents=True)
    store = AgentMailStore(spool)
    ProjectRegistry(store).register("receiver", checkout)
    now = datetime.now(UTC)
    write_message(
        spool / "receiver" / "roles" / "reviewer" / "inbox",
        "m1",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role="reviewer",
        thread="t1",
        delivered_at=(now - timedelta(minutes=1)).isoformat(),
    )
    operations = MailOperations(store)
    request = plan_wakes(store, StatusEngine(store).snapshot(now=now), WakeConfig(), now).wakes[0]
    operations.wake_begin(
        "receiver",
        "reviewer",
        spawn_token=request.spawn_token,
        trigger=request.trigger,
        ttl_seconds=180,
        now=now,
    )
    return store, request


def assert_woken_owner(store: AgentMailStore, request: WakeRequest, agent: str) -> None:
    owner = store.role_owner("receiver", "reviewer")
    assert owner is not None
    assert str(owner.agent) == agent
    assert owner.spawn_token == request.spawn_token
    assert store.wake_marker("receiver", "reviewer") is None


def test_the_charter_call_matches_open_session(
    make_project: Any, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")
    _store, request = pending_wake(spool, tmp_path / "checkout")

    assert charter_call(request.charter) == {
        "role": "reviewer",
        "acquire": True,
        "project": "receiver",
        "agent_id": request.agent_id,
        "spawn_token": request.spawn_token,
    }


@pytest.mark.parametrize("selected", ["receiver", "inherited"])
def test_conflicting_project_environment_requires_confirmation(
    make_project: Any, spool: Path, tmp_path: Path, selected: str
) -> None:
    make_project("receiver")
    make_project("inherited")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    server = create_server(
        root=spool,
        cwd=checkout,
        environment={"AGENT_MAIL_PROJECT": "inherited", "AGENT_MAIL_AGENT_ID": "codex/conflict"},
    )

    async def scenario() -> None:
        _content, context = await server.call_tool("open_session", {})
        assert context["state"] == "project-required"
        assert context["required_action"] == "resolve-project-conflict"
        assert context["project_binding"]["environment_project"] == "inherited"
        assert context["project_binding"]["checkout_project"] == "receiver"
        with pytest.raises(ToolError, match="select an owned role"):
            await server.call_tool("next", {})
        _content, confirmed = await server.call_tool("open_session", {"project": selected})
        assert confirmed["project"] == selected
        with pytest.raises(ToolError, match="checkout binding"):
            await server.call_tool(
                "open_session", {"project": "receiver" if selected == "inherited" else "inherited"}
            )

    asyncio.run(scenario())


def test_explicit_project_outside_registered_checkout_still_binds(
    make_project: Any, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")
    server = create_server(root=spool, cwd=tmp_path, environment={"AGENT_MAIL_PROJECT": "receiver"})
    _content, context = asyncio.run(server.call_tool("open_session", {}))
    assert context["project"] == "receiver"
    assert context["state"] == "identity-required"


def test_a_woken_session_binds_its_project_from_the_checkout_cwd(
    make_project: Any, spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real launch: no identity, project or token reaches the MCP server's
    environment (Codex whitelists it). Even without the charter's project, the
    checkout cwd binds the project."""
    make_project("receiver")
    checkout = tmp_path / "checkout"
    store, request = pending_wake(spool, checkout)
    arguments = charter_call(request.charter)
    del arguments["project"]
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: PIN)
    server = create_server(cwd=checkout / "src", environment={"AGENT_MAIL_ROOT": str(spool)})

    asyncio.run(server.call_tool("open_session", arguments))

    assert_woken_owner(store, request, request.agent_id)


def test_a_woken_session_acquires_from_its_charter_outside_the_checkout(
    make_project: Any, spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the tool starts its MCP server elsewhere, the charter's project binds it."""
    make_project("receiver")
    store, request = pending_wake(spool, tmp_path / "checkout")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: PIN)
    server = create_server(cwd=elsewhere, environment={"AGENT_MAIL_ROOT": str(spool)})

    asyncio.run(server.call_tool("open_session", charter_call(request.charter)))

    assert_woken_owner(store, request, request.agent_id)


def test_a_session_with_a_native_identity_falls_back_once_without_agent_id(
    make_project: Any, spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")
    store, request = pending_wake(spool, tmp_path / "checkout")
    variable = NATIVE_ID_VARIABLES["codex"]
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: PIN)
    monkeypatch.setattr("agent_mail.mcp_server.process_name", lambda pid: "codex")
    server = create_server(
        cwd=tmp_path, environment={"AGENT_MAIL_ROOT": str(spool), variable: "native-1"}
    )
    arguments = charter_call(request.charter)

    with pytest.raises(ToolError, match="agent_id does not match"):
        asyncio.run(server.call_tool("open_session", arguments))
    assert store.role_owner("receiver", "reviewer") is None

    fallback = {key: value for key, value in arguments.items() if key != "agent_id"}
    asyncio.run(server.call_tool("open_session", fallback))

    assert_woken_owner(store, request, "codex/native-1")


@pytest.mark.parametrize(
    ("variable", "inherited"),
    [
        (NATIVE_ID_VARIABLES["codex"], "orchestrator"),
        ("AGENT_MAIL_AGENT_ID", "claude/orchestrator"),
    ],
)
def test_an_identity_inherited_from_the_launching_orchestrator_is_ignored(
    make_project: Any,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    inherited: str,
) -> None:
    # A Claude reviewer launched by an orchestrator inherits its session id
    # variables; binding one would make the orchestrator review itself.
    make_project("receiver")
    monkeypatch.setattr("agent_mail.mcp_server.current_parent", lambda: PIN)
    monkeypatch.setattr("agent_mail.mcp_server.process_name", lambda pid: "claude")
    server = create_server(
        root=spool,
        environment={"AGENT_MAIL_PROJECT": "receiver", variable: inherited},
    )

    first = asyncio.run(server.call_tool("open_session", {}))
    assert "identity-required" in str(first)
    asyncio.run(
        server.call_tool(
            "open_session",
            {"role": "reviewer", "acquire": True, "agent_id": "claude/reviewer"},
        )
    )

    owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
    assert owner is not None
    assert str(owner.agent) == "claude/reviewer"


def test_open_session_names_every_missing_value_at_once(
    make_project: Any, spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Asking for the project, then for the identity, cost a reconnected session
    # an extra round-trip.
    make_project("receiver")
    monkeypatch.chdir(tmp_path)
    server = create_server(root=spool, environment={})

    _, payload = asyncio.run(server.call_tool("open_session", {"role": "reviewer"}))

    assert payload["state"] == "project-required"
    assert payload["missing"] == ["project", "agent_id"]


def test_a_reconnected_session_keeps_its_only_role(make_project: Any, spool: Path) -> None:
    make_project("receiver")
    agent = AgentId.parse("codex/reconnected")
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("receiver", "reviewer", agent)

    # A fresh server, as after an MCP reconnect: no open_session call yet.
    _, payload = asyncio.run(serve(spool, agent).call_tool("check", {}))

    assert payload["scope"]["role"] == "reviewer"

    service.role_acquire("receiver", "deployer", agent)
    with pytest.raises(ToolError, match="deployer, reviewer"):
        asyncio.run(serve(spool, agent).call_tool("check", {}))


def test_open_session_rejects_a_malformed_spawn_token(make_project: Any, spool: Path) -> None:
    make_project("receiver")
    server = serve(spool, AgentId.parse("codex/woken"))

    with pytest.raises(ToolError, match="spawn_token"):
        asyncio.run(
            server.call_tool(
                "open_session",
                {"role": "reviewer", "acquire": True, "spawn_token": "bad token/../"},
            )
        )
    assert AgentMailStore(spool).role_owner("receiver", "reviewer") is None


def test_a_supplied_spawn_token_overrides_the_environment(make_project: Any, spool: Path) -> None:
    make_project("receiver")
    server = create_server(
        root=spool,
        environment={
            "AGENT_MAIL_PROJECT": "receiver",
            "AGENT_MAIL_AGENT_ID": "codex/woken",
            "AGENT_SESSIONS_SPAWN_TOKEN": "stale-shell-token",
        },
    )

    asyncio.run(
        server.call_tool(
            "open_session", {"role": "reviewer", "acquire": True, "spawn_token": "fresh"}
        )
    )

    owner = AgentMailStore(spool).role_owner("receiver", "reviewer")
    assert owner is not None and owner.spawn_token == "fresh"


def test_next_reports_deferred_mail_and_claims_it_after_cooldown(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_mail.config import Configuration

    receiver = make_project("receiver")
    config = Configuration()
    config.write({"schema": 1, "wake": {"exchanges_per_thread": 2}})
    now = datetime.now(UTC)
    monkeypatch.setattr("agent_mail.services.utc_now", lambda: now)
    monkeypatch.setattr("agent_mail.thread_guard.utc_now", lambda: now)
    agent = AgentId.parse("codex/cooldown")
    operations = MailOperations(AgentMailStore(spool))
    operations.role_acquire("receiver", "reviewer", agent)
    for identifier in ("one", "two"):
        write_message(
            receiver / "roles" / "reviewer" / "inbox",
            identifier,
            to="receiver",
            to_role="reviewer",
            thread="review",
            delivered_at=now.isoformat(),
        )
    server = create_server(
        root=spool,
        environment={
            "AGENT_MAIL_PROJECT": "receiver",
            "AGENT_MAIL_AGENT_ID": str(agent),
            "AGENT_MAIL_CONFIG": str(config.path),
        },
    )

    async def scenario() -> None:
        nonlocal now
        await server.call_tool("open_session", {})
        _content, result = await server.call_tool("next", {})
        assert result["event"] == "empty"
        assert (
            result["deferred_threads"]["review"]["retry_at"]
            == (now + timedelta(minutes=30)).isoformat()
        )
        assert len(operations.store.messages()) == 2
        now += timedelta(minutes=30)
        _content, result = await server.call_tool("next", {})
        assert result["event"] == "claimed"
        assert result["message"]["id"] == "one"

    asyncio.run(scenario())
