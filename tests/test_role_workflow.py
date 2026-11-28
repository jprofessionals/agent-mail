from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_mail.hooks import run_session_start_hook
from agent_mail.models import AgentId, QueueKind
from agent_mail.notifications import unclaimed_roles
from agent_mail.registry import ProjectRegistry
from agent_mail.services import MailOperations
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore
from tests.test_status import write_message

NOW = datetime(2026, 8, 26, 12, 34, 56, 123456, tzinfo=UTC)
AGENT = AgentId.parse("codex/workflow-session")


def test_registry_initializes_queue_and_replaces_checkout(spool: Path, tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    registry = ProjectRegistry(AgentMailStore(spool))

    registry.register("project-a", first)
    registry.register("project-a", second)

    assert registry.projects()["project-a"].checkout == second.resolve()
    assert (spool / "project-a" / "inbox").is_dir()
    loaded = yaml.safe_load((spool / ".agent-mail-registry.yaml").read_text(encoding="utf-8"))
    assert loaded == {
        "schema": 1,
        "projects": {"project-a": {"checkout": str(second.resolve())}},
    }


def test_generated_send_uses_ordered_random_id_and_role_signature(
    make_project: object, spool: Path
) -> None:
    make_project("sender")  # type: ignore[operator]
    make_project("receiver")  # type: ignore[operator]
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("sender", "deployer", AGENT, now=NOW)

    path = service.send(
        from_project="sender",
        to="receiver#integrator",
        sender=AGENT,
        sender_role="deployer",
        subject="Deploy staging",
        body="Please deploy SHA abc123.",
        needs_reply=True,
        now=NOW,
    )
    message = service.store.find_message(path.stem)

    assert re.fullmatch(r"20260826T123456123456Z-[0-9a-f]{16}", message.id)
    assert message.thread == message.id
    assert message.from_agent == AGENT
    assert message.from_role == "deployer"
    assert message.to_role == "integrator"
    assert message.needs_reply is True
    assert "Please deploy SHA abc123." in path.read_text(encoding="utf-8")


def test_feedback_routes_to_fixed_triage_role_without_owned_role(
    make_project: object, spool: Path
) -> None:
    make_project("reporter")  # type: ignore[operator]
    make_project("agent-mail")  # type: ignore[operator]
    service = MailOperations(AgentMailStore(spool))

    path = service.report_feedback(
        from_project="reporter",
        sender=AGENT,
        sender_role=None,
        kind="friction",
        report="The wait lifecycle was unclear.",
        impacts=("delay", "work-loss", "delay"),
        surface="integration",
        observed_version="0.9.0rc1",
        related_message_ids=("request-1",),
        reporter_interface="cli",
        reporter_version="0.9.0",
        now=NOW,
    )
    message = service.store.find_message(path.stem)

    assert path.parent == spool / "agent-mail" / "roles" / "triage" / "inbox"
    assert message.type == "feedback"
    assert message.from_project == "reporter"
    assert message.from_agent == AGENT
    assert message.from_role is None
    assert message.to_role == "triage"
    assert message.needs_reply is False
    assert message.raw is not None
    assert message.raw["feedback"] == {
        "schema": 1,
        "kind": "friction",
        "impacts": ["delay", "work-loss"],
        "surface": "integration",
        "observed_agent_mail_version": "0.9.0rc1",
        "related_message_ids": ["request-1"],
        "reporter_interface": "cli",
        "reporter_agent_mail_version": "0.9.0",
    }


def test_claim_next_orders_by_delivery_and_is_empty_after_claim(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    role = project / "roles" / "deployer" / "inbox"
    write_message(role, "newer", to="receiver", to_role="deployer", delivered_at=NOW.isoformat())
    write_message(
        role,
        "older",
        to="receiver",
        to_role="deployer",
        delivered_at=(NOW - timedelta(minutes=1)).isoformat(),
    )
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("receiver", "deployer", AGENT, now=NOW)

    first = service.claim_next("receiver", "deployer", AGENT)
    second = service.claim_next("receiver", "deployer", AGENT)
    empty = service.claim_next("receiver", "deployer", AGENT)

    assert first is not None and first.stem == "older"
    assert second is not None and second.stem == "newer"
    assert empty is None


def test_unclaimed_monitor_reports_only_pending_unowned_roles(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "roles" / "free" / "inbox", "free", to="receiver", to_role="free")
    write_message(project / "roles" / "owned" / "inbox", "owned", to="receiver", to_role="owned")
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("receiver", "owned", AGENT, now=NOW)

    payload = unclaimed_roles(StatusEngine(service.store), projects={"receiver"})

    assert [(role["address"], role["message_ids"]) for role in payload["roles"]] == [
        ("receiver#free", ["free"])
    ]


def test_session_start_hook_is_read_only_and_surfaces_unclaimed_mail(
    make_project: object,
    spool: Path,
    monkeypatch: object,
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(
        project / "roles" / "reviewer" / "inbox",
        "review",
        to="receiver",
        to_role="reviewer",
    )
    monkeypatch.setenv("AGENT_MAIL_ROOT", str(spool))  # type: ignore[attr-defined]
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "agent_mail.hooks.resolve_project", lambda explicit, cwd=None, store=None: "receiver"
    )
    output = StringIO()

    result = run_session_start_hook(
        "codex",
        StringIO(json.dumps({"session_id": "new-session", "cwd": "/tmp/project"})),
        output,
    )

    assert result == 0
    context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
    assert "receiver#reviewer" in context
    assert not (project / "roles" / "reviewer" / "owner.yaml").exists()


def test_session_start_hook_resolves_project_from_registry_without_hindsight(
    make_project: object,
    spool: Path,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    make_project("receiver")  # type: ignore[operator]
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    monkeypatch.setenv("AGENT_MAIL_ROOT", str(spool))  # type: ignore[attr-defined]
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "agent_mail.session.subprocess.run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("unexpected fallback")),
    )
    output = StringIO()

    run_session_start_hook(
        "codex",
        StringIO(json.dumps({"session_id": "new-session", "cwd": str(checkout)})),
        output,
    )

    assert json.loads(output.getvalue())["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_session_start_hook_surfaces_owned_role_and_exact_session_mail(
    make_project: object,
    spool: Path,
    monkeypatch: object,
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    agent = AgentId.parse("claude/native-session")
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("receiver", "coordinator", agent, now=NOW)
    write_message(
        project / "roles" / "coordinator" / "inbox",
        "role-message",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role="coordinator",
    )
    write_message(
        project / "agents" / "claude" / "native-session" / "inbox",
        "exact-message",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_agent=str(agent),
    )
    monkeypatch.setenv("AGENT_MAIL_ROOT", str(spool))  # type: ignore[attr-defined]
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "agent_mail.hooks.resolve_project", lambda explicit, cwd=None, store=None: "receiver"
    )
    output = StringIO()

    run_session_start_hook(
        "claude",
        StringIO(json.dumps({"session_id": "native-session", "cwd": "/tmp/project"})),
        output,
    )

    context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
    summary_text = context.removeprefix(
        "Agent Mail startup summary (no role was acquired): "
    ).removesuffix(". Invoke the agent-mail skill to select/listen on a role.")
    summary = json.loads(summary_text)
    assert summary["owned_role_mail"] == [
        {
            "address": "receiver#coordinator",
            "message_ids": ["role-message"],
            "pending_count": 1,
        }
    ]
    assert summary["exact_mail"] == {
        "address": "receiver@claude/native-session",
        "message_ids": ["exact-message"],
        "pending_count": 1,
    }


def test_claude_session_start_persists_cli_identity(
    make_project: object,
    spool: Path,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    make_project("receiver")  # type: ignore[operator]
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    environment_file = tmp_path / "claude-session.env"
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    monkeypatch.setenv("AGENT_MAIL_ROOT", str(spool))  # type: ignore[attr-defined]
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(environment_file))  # type: ignore[attr-defined]
    output = StringIO()

    run_session_start_hook(
        "claude",
        StringIO(json.dumps({"session_id": "native-session", "cwd": str(checkout)})),
        output,
    )

    assert environment_file.read_text(encoding="utf-8") == (
        "export AGENT_MAIL_AGENT_ID=claude/native-session\n"
    )
    context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
    assert '"cli_identity_persisted": true' in context


@pytest.mark.parametrize("inherited", ["claude/orchestrator", "codex/orchestrator"])
def test_session_start_ignores_an_identity_inherited_from_the_launcher(
    make_project: object,
    spool: Path,
    tmp_path: Path,
    monkeypatch: object,
    inherited: str,
) -> None:
    # An orchestrator that launches this session from its shell passes down its
    # own AGENT_MAIL_AGENT_ID; the client's session_id is the real identity.
    make_project("receiver")  # type: ignore[operator]
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    environment_file = tmp_path / "claude-session.env"
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    monkeypatch.setenv("AGENT_MAIL_ROOT", str(spool))  # type: ignore[attr-defined]
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(environment_file))  # type: ignore[attr-defined]
    monkeypatch.setenv("AGENT_MAIL_AGENT_ID", inherited)  # type: ignore[attr-defined]
    output = StringIO()

    run_session_start_hook(
        "claude",
        StringIO(json.dumps({"session_id": "reviewer", "cwd": str(checkout)})),
        output,
    )

    assert environment_file.read_text(encoding="utf-8") == (
        "export AGENT_MAIL_AGENT_ID=claude/reviewer\n"
    )
    context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
    assert '"agent": "claude/reviewer"' in context


def test_mcp_round_trip_binds_role_and_uses_shared_services(
    make_project: object,
    spool: Path,
) -> None:
    make_project("agent-mail")  # type: ignore[operator]
    worktree = Path(__file__).parents[1]
    ProjectRegistry(AgentMailStore(spool)).register("agent-mail", worktree)
    parameters = StdioServerParameters(
        command=str(Path(sys.executable).with_name("agent-mail-mcp")),
        cwd=str(worktree),
        env={
            **os.environ,
            "AGENT_MAIL_ROOT": str(spool),
            "CODEX_SESSION_ID": AGENT.native_id,
        },
    )

    async def scenario() -> None:
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            listed = await client.list_tools()
            assert {tool.name for tool in listed.tools} == {
                "check",
                "finish",
                "monitor_unclaimed_roles",
                "next",
                "open_session",
                "report_feedback",
                "release",
                "release_role",
                "reply",
                "role_config",
                "send",
                "wait",
            }
            assert all(
                tool.inputSchema.get("additionalProperties") is False for tool in listed.tools
            )
            opened = await client.call_tool("open_session", {"role": "deployer", "acquire": True})
            assert opened.structuredContent is not None
            assert opened.structuredContent["state"] == "selected"

            sent = await client.call_tool(
                "send",
                {
                    "to": "agent-mail#deployer",
                    "subject": "Test request",
                    "body": "Do the work.",
                    "needs_reply": True,
                },
            )
            assert sent.structuredContent is not None
            message_id = sent.structuredContent["message"]["id"]

            reply = await client.call_tool(
                "reply", {"message_id": message_id, "body": "Reply for filter verification."}
            )
            assert reply.structuredContent is not None
            reply_id = reply.structuredContent["message"]["id"]
            selectors = {
                "reply_to": message_id,
                "thread": message_id,
                "message_type": "reply",
            }
            direct = write_message(
                spool / "agent-mail" / "agents" / AGENT.kind / AGENT.native_id / "inbox",
                "direct-backlog",
                protocol=3,
                to="agent-mail",
                to_agent=str(AGENT),
                from_agent="claude/requester",
            )
            checked = await client.call_tool("check", selectors)
            assert checked.structuredContent is not None
            assert [m["id"] for m in checked.structuredContent["messages"]] == [reply_id]
            assert checked.structuredContent["exact_mail"]["message_ids"] == ["direct-backlog"]
            exact = await client.call_tool("check", {"exact": True})
            assert exact.structuredContent is not None
            assert [m["id"] for m in exact.structuredContent["messages"]] == ["direct-backlog"]

            arrived = await client.call_tool("wait", {**selectors, "timeout_seconds": 0})
            assert arrived.structuredContent is not None
            assert arrived.structuredContent["message"]["id"] == reply_id
            for selector in selectors:
                mismatched = {**selectors, selector: "does-not-match"}
                checked = await client.call_tool("check", mismatched)
                assert checked.structuredContent is not None
                assert checked.structuredContent["count"] == 0
                assert checked.structuredContent["exact_mail"]["pending_count"] == 1
                timed_out = await client.call_tool("wait", {**mismatched, "timeout_seconds": 0})
                assert timed_out.structuredContent is not None
                assert timed_out.structuredContent["event"] == "mail-wait-timeout"
                assert timed_out.structuredContent["timeout_seconds"] == 0
            invalid_wait = await client.call_tool("wait", {"timeout_seconds": 600})
            assert invalid_wait.isError is True
            assert "between 0 and 60" in str(invalid_wait.content)
            assert direct.exists()

            claimed = await client.call_tool("next")
            assert claimed.structuredContent is not None
            assert claimed.structuredContent["message"]["id"] == message_id
            assert claimed.structuredContent["message"]["body"] == "Do the work."

            finished = await client.call_tool("finish", {"message_id": message_id})
            assert finished.structuredContent is not None
            assert finished.structuredContent["event"] == "finished"

            exited = await client.call_tool("release_role")
            assert exited.structuredContent is not None
            assert exited.structuredContent["event"] == "role-released"
            assert exited.structuredContent["role"] == "deployer"
            assert exited.structuredContent["state"] == "available"
            assert exited.structuredContent["writable"] is False

            after_exit = await client.call_tool("send", {"to": "agent-mail", "body": "No."})
            assert after_exit.isError is True

    asyncio.run(scenario())

    assert AgentMailStore(spool).role_owner("agent-mail", "deployer") is None

    identity_free_environment = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "AGENT_MAIL_AGENT_ID",
            "AGENT_MAIL_PROJECT",
            "CODEX_SESSION_ID",
            "CLAUDE_SESSION_ID",
        }
    }
    identity_free_environment["AGENT_MAIL_ROOT"] = str(spool)
    identity_free = StdioServerParameters(
        command=str(Path(sys.executable).with_name("agent-mail-mcp")),
        cwd=str(worktree),
        env=identity_free_environment,
    )

    async def identity_scenario() -> None:
        async with (
            stdio_client(identity_free) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            misspelled = await client.call_tool(
                "open_session",
                {"role": "deployer", "agent": str(AGENT)},
            )
            assert misspelled.isError is True
            assert "agent" in str(misspelled.content)
            missing = await client.call_tool("open_session", {"role": "deployer"})
            assert missing.structuredContent is not None
            assert missing.structuredContent["state"] == "identity-required"
            reported = await client.call_tool(
                "report_feedback",
                {
                    "project": "agent-mail",
                    "agent_id": str(AGENT),
                    "kind": "bug",
                    "report": "An unknown argument produced a misleading error.",
                    "impacts": ["confusion", "delay"],
                    "surface": "mcp",
                    "observed_version": "0.9.0rc1",
                },
            )
            assert reported.structuredContent is not None
            assert reported.structuredContent["event"] == "feedback-reported"
            feedback_message = reported.structuredContent["message"]
            assert feedback_message["from_role"] is None
            assert feedback_message["to_role"] == "triage"
            assert feedback_message["needs_reply"] is False
            assert feedback_message["feedback"]["kind"] == "bug"
            supplied = await client.call_tool(
                "open_session",
                {"role": "deployer", "agent_id": str(AGENT), "acquire": True},
            )
            assert supplied.structuredContent is not None
            assert supplied.structuredContent["state"] == "selected"

    asyncio.run(identity_scenario())

    outside_project = StdioServerParameters(
        command=str(Path(sys.executable).with_name("agent-mail-mcp")),
        cwd="/tmp",
        env=identity_free_environment,
    )

    async def project_scenario() -> None:
        async with (
            stdio_client(outside_project) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            missing = await client.call_tool("open_session", {"role": "deployer"})
            assert missing.structuredContent is not None
            assert missing.structuredContent["state"] == "project-required"
            supplied = await client.call_tool(
                "open_session",
                {
                    "project": "agent-mail",
                    "role": "deployer",
                    "agent_id": str(AGENT),
                },
            )
            assert supplied.structuredContent is not None
            assert supplied.structuredContent["state"] == "selected"

    asyncio.run(project_scenario())
    messages = list(AgentMailStore(spool).iter_messages(include_archive=True))
    assert any(message.location.kind is QueueKind.ARCHIVE for message in messages)
    assert any(
        message.type == "feedback"
        and message.location.kind is QueueKind.ROLE
        and message.location.role == "triage"
        for message in messages
    )
