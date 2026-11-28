from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from agent_mail.identity import NATIVE_ID_VARIABLES
from agent_mail.liveness import OwnerProcess, pin_process

HOST_SESSION_VARIABLES = (
    "AGENT_MAIL_AGENT_ID",
    "AGENT_MAIL_PROJECT",
    "CLAUDE_ENV_FILE",
    *NATIVE_ID_VARIABLES.values(),
)


@pytest.fixture(autouse=True)
def forbid_live_spool(monkeypatch: pytest.MonkeyPatch) -> None:
    known_roots = {str(Path(__file__).resolve().parents[1])}
    known_roots.update(
        path for path in os.environ.get("AGENT_MAIL_FORBIDDEN_ROOTS", "").split(os.pathsep) if path
    )
    configured_root = os.environ.get("AGENT_MAIL_ROOT")
    if configured_root:
        known_roots.add(configured_root)
    monkeypatch.setenv("AGENT_MAIL_FORBIDDEN_ROOTS", os.pathsep.join(sorted(known_roots)))


@pytest.fixture(autouse=True)
def isolate_agent_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests often run inside an agent session; its identity must not leak in."""
    for variable in HOST_SESSION_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    # Nor may the harness that happens to run pytest; tests name one explicitly.
    monkeypatch.setattr("agent_mail.mcp_server.process_name", lambda pid: None)


@pytest.fixture
def spool(tmp_path: Path) -> Path:
    root = tmp_path / "spool"
    root.mkdir(mode=0o700)
    (root / ".agent-mail-root").write_text("agent-mail-v1\n", encoding="utf-8")
    return root


@pytest.fixture
def make_project(spool: Path) -> Callable[[str], Path]:
    def create(name: str) -> Path:
        project = spool / name
        for queue in ("inbox", "archive"):
            (project / queue).mkdir(parents=True)
        return project

    return create


@pytest.fixture
def live_process() -> OwnerProcess:
    """The pytest process itself: alive for the whole test by construction."""
    pinned = pin_process(os.getpid())
    assert pinned is not None
    return pinned


@pytest.fixture
def dead_process() -> OwnerProcess:
    child = subprocess.Popen(["sleep", "60"])
    pinned = pin_process(child.pid)
    child.kill()
    child.wait()
    assert pinned is not None
    return pinned


@pytest.fixture(autouse=True)
def isolate_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MAIL_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
