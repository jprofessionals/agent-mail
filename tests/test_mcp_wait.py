from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import anyio
import pytest

from agent_mail import mcp_server, session
from agent_mail.mcp_server import create_server
from agent_mail.models import AgentId
from agent_mail.services import MailOperations
from agent_mail.session import MailboxScope, boottime, wait_for_mail
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore

AGENT = AgentId.parse("codex/waiter")


def payload(result: Any) -> dict[str, Any]:
    """Extract the tool's dict from FastMCP's (content, structured) result."""
    structured = result[1] if isinstance(result, tuple) else result
    assert isinstance(structured, dict)
    inner = structured.get("result", structured)
    assert isinstance(inner, dict)
    return inner


@pytest.fixture
def server(make_project: Any, spool: Path) -> Any:
    make_project("receiver")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", AGENT)
    return create_server(
        root=spool,
        environment={"AGENT_MAIL_PROJECT": "receiver", "AGENT_MAIL_AGENT_ID": str(AGENT)},
    )


@pytest.fixture
def blocking_wait(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Replace wait_for_mail with one that blocks until the test releases it."""
    release = threading.Event()
    engines: list[StatusEngine] = []

    def stuck(engine: StatusEngine, *args: Any, **kwargs: Any) -> dict[str, Any]:
        engines.append(engine)
        release.wait(30)
        return {"schema_version": 1, "event": "mail-arrived"}

    monkeypatch.setattr(mcp_server, "wait_for_mail", stuck)
    yield release, engines
    release.set()


def test_wait_without_mail_times_out_on_schedule(server: Any) -> None:
    async def scenario() -> tuple[dict[str, Any], float]:
        await server.call_tool("open_session", {})
        started = time.monotonic()
        result = await server.call_tool("wait", {"timeout_seconds": 0.3})
        return payload(result), time.monotonic() - started

    result, elapsed = anyio.run(scenario)

    assert result["event"] == "mail-wait-timeout"
    assert result["timeout_seconds"] == 0.3
    assert "watchdog" not in result
    assert 0.3 <= elapsed < 5


def test_watchdog_answers_when_the_wait_worker_hangs(
    server: Any, monkeypatch: pytest.MonkeyPatch, blocking_wait: Any
) -> None:
    monkeypatch.setattr(mcp_server, "WAIT_WATCHDOG_MARGIN_SECONDS", 0.2)

    async def scenario() -> tuple[dict[str, Any], float]:
        await server.call_tool("open_session", {})
        started = time.monotonic()
        result = await server.call_tool("wait", {"timeout_seconds": 0.2})
        return payload(result), time.monotonic() - started

    result, elapsed = anyio.run(scenario)

    assert result["event"] == "mail-wait-timeout"
    assert result["watchdog"] is True
    assert result["timeout_seconds"] == 0.2
    assert result["scope"]["role"] == "reviewer"
    assert elapsed < 3


def test_wait_does_not_block_other_tool_calls(server: Any, blocking_wait: Any) -> None:
    release, _engines = blocking_wait

    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        await server.call_tool("open_session", {})
        results: dict[str, dict[str, Any]] = {}

        async def waiter() -> None:
            results["wait"] = payload(await server.call_tool("wait", {"timeout_seconds": 20}))

        async with anyio.create_task_group() as group:
            group.start_soon(waiter)
            await anyio.sleep(0.1)
            with anyio.fail_after(5):
                checked = payload(await server.call_tool("check", {}))
            assert "wait" not in results, "wait finished before check; nothing was proven"
            release.set()
        return checked, results["wait"]

    checked, waited = anyio.run(scenario)

    assert checked["scope"]["role"] == "reviewer"
    assert waited["event"] == "mail-arrived"


def test_wait_worker_uses_its_own_engine_and_store(
    server: Any, spool: Path, blocking_wait: Any
) -> None:
    release, engines = blocking_wait
    release.set()

    async def scenario() -> None:
        await server.call_tool("open_session", {})
        await server.call_tool("wait", {"timeout_seconds": 1})
        await server.call_tool("wait", {"timeout_seconds": 1})

    anyio.run(scenario)

    assert len(engines) == 2
    assert engines[0] is not engines[1]
    assert engines[0].store is not engines[1].store
    assert engines[0].store.root == AgentMailStore(spool).root


def test_wait_worker_keeps_the_forbidden_root_guard(
    server: Any, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        await server.call_tool("open_session", {})
        monkeypatch.setenv("AGENT_MAIL_FORBIDDEN_ROOTS", str(spool))
        await server.call_tool("wait", {"timeout_seconds": 0})

    with pytest.raises(Exception, match="forbidden"):
        anyio.run(scenario)


@pytest.mark.skipif(not hasattr(time, "CLOCK_BOOTTIME"), reason="platform uses monotonic")
def test_boottime_reads_the_suspend_aware_clock() -> None:
    before = time.clock_gettime(time.CLOCK_BOOTTIME)
    reading = boottime()
    after = time.clock_gettime(time.CLOCK_BOOTTIME)

    assert before <= reading <= after


def test_boottime_falls_back_to_monotonic_without_boottime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(time, "CLOCK_BOOTTIME", raising=False)
    before = time.monotonic()
    reading = boottime()
    after = time.monotonic()

    assert before <= reading <= after


def test_wait_counts_suspended_time_and_slices_its_sleeps(
    make_project: Any, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_project("receiver")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", AGENT)
    clock = [1000.0]
    slices: list[float | None] = []

    class SuspendedWatcher:
        def __init__(self, engine: StatusEngine) -> None:
            pass

        def refresh_directories(self) -> None:
            pass

        def wait(self, timeout_seconds: float | None) -> bool:
            slices.append(timeout_seconds)
            clock[0] += 3600  # the machine slept through the whole wait
            return False

        def close(self) -> None:
            pass

    monkeypatch.setattr(session, "boottime", lambda: clock[0])
    monkeypatch.setattr(session, "InotifyWatcher", SuspendedWatcher)

    result = wait_for_mail(
        StatusEngine(AgentMailStore(spool)),
        MailboxScope("receiver", AGENT, "reviewer"),
        timeout_seconds=60,
    )

    assert result["event"] == "mail-wait-timeout"
    assert slices == [session.WAIT_SLICE_SECONDS]
    assert session.WAIT_SLICE_SECONDS == 5
