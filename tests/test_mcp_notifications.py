from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import anyio
import mcp.types as mcp_types
import pytest
from mcp import StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.message import SessionMessage

from agent_mail.models import AgentId
from agent_mail.services import MailOperations
from agent_mail.store import AgentMailStore
from tests.test_codex_app_server import app_server
from tests.test_status import write_message


def parameters(spool: Path, agent: str, **environment: str) -> StdioServerParameters:
    worktree = Path(__file__).parents[1]
    return StdioServerParameters(
        command=str(Path(sys.executable).with_name("agent-mail-mcp")),
        cwd=str(worktree),
        env={
            **os.environ,
            "AGENT_MAIL_ROOT": str(spool),
            "AGENT_MAIL_PROJECT": "receiver",
            "AGENT_MAIL_AGENT_ID": agent,
            **environment,
        },
    )


async def send(write: Any, method: str, params: Any, rpc_id: int | None = None) -> None:
    message = {"jsonrpc": "2.0", "method": method, "params": params}
    if rpc_id is not None:
        message["id"] = rpc_id
    await write.send(SessionMessage(mcp_types.JSONRPCMessage.model_validate(message)))


async def receive(read: Any) -> dict[str, Any]:
    with anyio.fail_after(8):
        message = await read.receive()
    assert not isinstance(message, Exception)
    return message.message.model_dump(by_alias=True, mode="json", exclude_none=True)


async def initialize(
    read: Any, write: Any, protocol_version: str = mcp_types.LATEST_PROTOCOL_VERSION
) -> dict[str, Any]:
    await send(
        write,
        "initialize",
        {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "notification-test", "version": "1"},
        },
        1,
    )
    result = await receive(read)
    # Claude Code does not register unsolicited channels in the 2026-07-28 era.
    # Keep this independent of the SDK's supported list to catch unsafe upgrades.
    assert result["result"]["protocolVersion"] in {
        "2024-11-05",
        "2025-03-26",
        "2025-06-18",
        "2025-11-25",
    }, "negotiated MCP revision disables Claude channel delivery"
    await send(write, "notifications/initialized", {})
    return result["result"]


def test_stdio_logs_startup_pinning_before_tool_requests(
    make_project: Any, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")
    agent = AgentId.parse("claude/startup-diagnostics")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", agent)
    log_path = tmp_path / "stderr.log"

    async def scenario() -> None:
        with log_path.open("w") as stderr:
            async with stdio_client(parameters(spool, str(agent)), errlog=stderr) as (read, write):
                await initialize(read, write)

    asyncio.run(scenario())
    log = log_path.read_text()
    assert "stage=pinning start" in log
    assert "stage=pinning seconds=" in log
    assert "open_session request=" not in log


@pytest.mark.parametrize("protocol_version", ["2024-11-05", "2025-11-25", "2026-07-28"])
def test_stdio_claim_emits_experimental_claude_channel(
    make_project: Any, spool: Path, protocol_version: str
) -> None:
    project = make_project("receiver")
    write_message(
        project / "roles" / "reviewer" / "inbox", "backlog", to="receiver", to_role="reviewer"
    )

    async def scenario() -> None:
        async with stdio_client(parameters(spool, "claude/session")) as (read, write):
            initialized = await initialize(read, write, protocol_version)
            assert initialized["protocolVersion"] == (
                "2025-11-25" if protocol_version == "2026-07-28" else protocol_version
            )
            assert initialized["capabilities"]["experimental"]["claude/channel"] == {}
            await send(
                write,
                "tools/call",
                {"name": "open_session", "arguments": {"role": "reviewer", "acquire": True}},
                2,
            )
            response = await receive(read)
            assert response["id"] == 2
            assert response["result"]["structuredContent"]["notifications"]["transport"] == (
                "claude-channel"
            )
            notice = await receive(read)
            assert notice["method"] == "notifications/claude/channel"
            assert "backlog" in notice["params"]["content"]
            assert notice["params"]["meta"] == {"project": "receiver", "agent": "claude/session"}

    asyncio.run(scenario())
    assert AgentMailStore(spool).find_message("backlog").location.role == "reviewer"


def test_stdio_reconnect_discovery_restores_codex_subscription(
    make_project: Any, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")
    agent = AgentId.parse("codex/native-thread")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", agent)
    write_message(
        project / "roles" / "reviewer" / "inbox", "backlog", to="receiver", to_role="reviewer"
    )
    socket = tmp_path / "server.sock"
    with app_server(socket, status="idle") as requests:

        async def scenario() -> None:
            async with stdio_client(
                parameters(spool, str(agent), AGENT_MAIL_CODEX_SOCKET=str(socket))
            ) as (read, write):
                await initialize(read, write)
                await send(write, "tools/list", {}, 2)
                assert (await receive(read))["id"] == 2
                with anyio.fail_after(8):
                    while not any(request["method"] == "turn/start" for request in requests):
                        await anyio.sleep(0.05)

        asyncio.run(scenario())
    assert requests[-1]["params"]["threadId"] == agent.native_id
    assert "backlog" in requests[-1]["params"]["toolOutput"]["output"]


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_mail_queued_while_disconnected_is_notified_after_reconnect(
    make_project: Any, spool: Path, tmp_path: Path, kind: str
) -> None:
    project = make_project("receiver")
    agent = AgentId.parse(f"{kind}/native-thread")
    store = AgentMailStore(spool)
    MailOperations(store).role_acquire("receiver", "reviewer", agent)
    socket = tmp_path / "server.sock"
    with app_server(socket, status="idle") as requests:

        async def scenario() -> None:
            params = parameters(spool, str(agent), AGENT_MAIL_CODEX_SOCKET=str(socket))
            async with stdio_client(params) as (read, write):
                await initialize(read, write)
                await send(write, "tools/list", {}, 2)
                assert (await receive(read))["id"] == 2

            # Both queues receive mail while no MCP listener is running.
            write_message(
                project / "roles" / "reviewer" / "inbox",
                "offline-role",
                to="receiver",
                to_role="reviewer",
            )
            write_message(
                project / "agents" / kind / agent.native_id / "inbox",
                "offline-direct",
                to="receiver",
                to_agent=str(agent),
            )
            async with stdio_client(params) as (read, write):
                await initialize(read, write)
                await send(write, "tools/list", {}, 2)
                assert (await receive(read))["id"] == 2
                if kind == "claude":
                    notice = await receive(read)
                    assert notice["method"] == "notifications/claude/channel"
                    output = notice["params"]["content"]
                else:
                    with anyio.fail_after(8):
                        while not any(request["method"] == "turn/start" for request in requests):
                            await anyio.sleep(0.05)
                    turns = [request for request in requests if request["method"] == "turn/start"]
                    assert len(turns) == 1
                    output = turns[0]["params"]["toolOutput"]["output"]
                assert "offline-role" in output
                assert "offline-direct" in output

        asyncio.run(scenario())
    assert store.role_owner("receiver", "reviewer").agent == agent
    assert all(
        store.find_message(message_id).path.parent.name == "inbox"
        for message_id in ("offline-role", "offline-direct")
    )
