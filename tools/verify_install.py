"""Exercise an installed wheel in a private HOME; no real model or host spool used."""

from __future__ import annotations

import asyncio
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_mail.installation import assets


@asynccontextmanager
async def connection(environment: dict[str, str]) -> Any:
    command = str(Path(sys.executable).with_name("agent-mail-mcp"))
    async with (
        stdio_client(StdioServerParameters(command=command, env=environment)) as streams,
        ClientSession(*streams) as session,
    ):
        await session.initialize()
        yield session


async def call(session: ClientSession, name: str, **arguments: Any) -> dict[str, Any]:
    result = await session.call_tool(name, arguments)
    assert not result.isError, result
    value = result.structuredContent
    assert isinstance(value, dict), result
    return value.get("result", value)


async def worker(charter: str) -> None:
    # A deterministic harness obeys the generated charter via the real MCP transport.
    identity, token = re.search(r'agent_id="([^"]+)", spawn_token="([^"]+)"', charter).groups()
    environment = dict(os.environ, AGENT_MAIL_AGENT_ID=identity)
    async with connection(environment) as session:
        selected = await call(
            session,
            "open_session",
            role="reviewer",
            project="sample",
            acquire=True,
            agent_id=identity,
            spawn_token=token,
        )
        assert selected["state"] == "selected", selected
        message = await call(session, "next")
        message_id = message["message"]["id"]
        await call(session, "finish", message_id=message_id)
        await call(session, "release_role")
    Path("worker-done").write_text("ok")


async def verify(folder: Path) -> None:
    home, checkout, spool = folder / "home", folder / "checkout", folder / "spool"
    home.mkdir(mode=0o700)
    checkout.mkdir()
    (checkout / "SOUL.md").write_text("PORTABLE_SMOKE_SOUL")
    environment = {"HOME": str(home), "PATH": os.environ["PATH"], "PYTHONUNBUFFERED": "1"}
    cli = str(Path(sys.executable).with_name("agent-mail"))

    def run(*args: str) -> str:
        return subprocess.run(
            [cli, *args],
            env=environment,
            cwd=checkout,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout

    run("config", "init", "--spool", str(spool))
    run("skill", "install")
    run("setup", "--output", str(folder / "setup"))
    if sys.platform == "darwin":
        for plist in (folder / "setup").glob("*.plist"):
            subprocess.run(["/usr/bin/plutil", "-lint", str(plist)], check=True)
    run("project", "register", "--project", "sample", str(checkout))
    adapter = {
        "command": [sys.executable, str(Path(__file__).resolve()), "--worker"],
        "prompt_mode": "argument",
    }
    run("config", "set", "harnesses.probe", json.dumps(adapter))
    run("config", "set", "defaults.tool", "probe")
    run("config", "set", "wake.backend", "builtin")
    run("config", "set", "wake.launcher", "headless")
    run("config", "set", "projects.sample.instructions", "[SOUL.md]")
    run("doctor")
    explanation = json.loads(run("role", "show", "reviewer", "--project", "sample", "--json"))
    assert explanation["prompt"].count("PORTABLE_SMOKE_SOUL") == 1
    assert (home / ".agents/skills/agent-mail/docs/installation.md").is_file()
    assert (home / ".agents/skills/agent-mail/LICENSE").is_file()
    assert (assets() / "PROTOCOL.md").is_file()
    assert list((assets() / "examples/roles").rglob("*.yaml"))
    environment.update(AGENT_MAIL_AGENT_ID="probe/operator", AGENT_MAIL_PROJECT="sample")
    listener = subprocess.Popen(
        [cli, "listen", "--project", "sample", "--json"],
        env=environment,
        cwd=checkout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    try:
        assert listener.stdout is not None
        assert select.select([listener.stdout], [], [], 10)[0], "listen produced no initial state"
        assert json.loads(listener.stdout.readline())["status"]["messages"] == []
        async with connection(environment) as session:
            selected = await call(session, "open_session", role="publisher", acquire=True)
            assert selected["state"] == "selected", selected
            await call(session, "send", to="sample#reviewer", body="Verify portable wake")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                assert select.select([listener.stdout], [], [], 10)[0], "listen missed delivery"
                if json.loads(listener.stdout.readline())["status"]["messages"]:
                    break
            else:
                raise AssertionError("listen missed delivery")
            await call(session, "release_role")
        before = {str(p): p.read_bytes() for p in spool.rglob("*") if p.is_file()}
        run("waked", "--once", "--dry-run")
        after = {str(p): p.read_bytes() for p in spool.rglob("*") if p.is_file()}
        assert before == after, "dry run mutated the spool"
        run("waked", "--once", "--no-hold")
        deadline = time.monotonic() + 20
        while not (checkout / "worker-done").exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        assert (checkout / "worker-done").exists(), [p.read_text() for p in spool.rglob("*.log")]
        assert not list((spool / "sample/roles/reviewer/inbox").glob("*.md"))
        assert list((spool / "sample/roles/reviewer/archive").glob("*.md"))
        run("skill", "uninstall")
    finally:
        listener.terminate()
        listener.communicate(timeout=5)
    print(
        f"PASS {sys.platform} Python {sys.version.split()[0]}: wheel assets, central config, "
        "MCP initialize/acquire/send, listen, immutable dry run, "
        "real headless wake/finish/release"
    )


if __name__ == "__main__":
    if sys.argv[1:] and sys.argv[1] == "--worker":
        asyncio.run(worker(sys.argv[2]))
    else:
        with tempfile.TemporaryDirectory(prefix="agent-mail-install-") as directory:
            asyncio.run(verify(Path(directory)))
