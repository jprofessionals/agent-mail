from __future__ import annotations

import secrets
import shlex
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from agent_mail.identity import NATIVE_ID_VARIABLES
from agent_mail.launcher import PER_SESSION_AGENT_SESSIONS, AgentSessionsLauncher
from agent_mail.templates import RoleTemplate, TemplateSource
from agent_mail.wake import WakeRequest


def request(
    lifecycle: str = "ephemeral", idle: str | None = None, tool_args: tuple[str, ...] = ()
) -> WakeRequest:
    template = RoleTemplate(
        "reviewer", TemplateSource.BUILTIN, "codex", lifecycle, "Review.", tool_args,
        "gpt-6-sol", "low", ("sandbox_workspace_write.network_access=true",),
    )  # fmt: skip
    return WakeRequest(
        "receiver",
        "reviewer",
        Path("/work/receiver"),
        template,
        "tok",
        "codex/wake-tok",
        "agent-mail:r#x:1",
        "CHARTER",
        idle,
    )


def stub(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "agent-sessions"
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def test_argv_follows_the_handoff_contract() -> None:
    argv = AgentSessionsLauncher("agent-sessions", launcher="konsole-tab", dry_run=True).argv(
        request("grace", "10m", ("-s", "workspace-write"))
    )

    assert argv == [
        "agent-sessions", "--dry-run", "start",
        "--tool", "codex", "--cwd", "/work/receiver",
        "--role", "reviewer", "--project", "receiver",
        "--lifecycle", "grace", "--idle-timeout", "10m",
        "--launcher", "konsole-tab",
        "--trigger", "agent-mail:r#x:1", "--spawn-token", "tok",
        "--tool-arg", "-m", "--tool-arg", "gpt-6-sol",
        "--tool-arg", "-c", "--tool-arg", 'model_reasoning_effort="low"',
        "--tool-arg", "-c", "--tool-arg", "sandbox_workspace_write.network_access=true",
        "--tool-arg", "-s", "--tool-arg", "workspace-write",
        "--hold", "--", "CHARTER",
    ]  # fmt: skip


def test_the_default_launcher_is_tmux() -> None:
    launcher = AgentSessionsLauncher()
    argv = launcher.argv(request())

    assert argv[argv.index("--launcher") + 1] == "tmux"
    assert "--hold" in argv
    assert not launcher.needs_display


@pytest.mark.parametrize(("name", "needs_display"), [("tmux", False), ("konsole-tab", True)])
def test_only_konsole_tab_needs_a_display(name: str, needs_display: bool) -> None:
    assert AgentSessionsLauncher(launcher=name).needs_display is needs_display


def test_headless_never_holds() -> None:
    launcher = AgentSessionsLauncher(launcher="headless", hold=True)
    argv = launcher.argv(request())

    assert argv[argv.index("--launcher") + 1] == "headless"
    assert "--hold" not in argv
    assert argv[-2:] == ["--", "CHARTER"]
    assert not launcher.needs_display


def test_idle_timeout_is_never_sent_outside_grace() -> None:
    argv = AgentSessionsLauncher().argv(request("ephemeral", "10m"))

    assert "--idle-timeout" not in argv


def test_launch_reports_success_and_output(tmp_path: Path) -> None:
    script = stub(tmp_path, 'echo "would run: tmux $4 $6"')

    result = AgentSessionsLauncher(str(script)).launch(request())

    assert result.ok
    assert "would run: tmux" in result.output


def test_launch_strips_the_daemons_session_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    leaked = {
        "AGENT_MAIL_AGENT_ID": "claude/operator",
        "AGENT_MAIL_PROJECT": "elsewhere",
        "CLAUDE_ENV_FILE": "/tmp/env",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_CODE_SSE_PORT": "1234",
        **{f"AGENT_SESSIONS_{name}": "stale" for name in PER_SESSION_AGENT_SESSIONS},
        **{variable: "native" for variable in NATIVE_ID_VARIABLES.values()},
    }
    tuning = {
        "AGENT_SESSIONS_WATCHDOG_INTERVAL": "30",
        "AGENT_SESSIONS_SUMMARIZER": "none",
        "AGENT_SESSIONS_OLLAMA_MODEL": "m",
        "AGENT_SESSIONS_ALLOW_HEADLESS": "1",
    }
    monkeypatch.setenv("UNRELATED_SECRET", "not-for-the-agent")
    for variable, value in {**leaked, **tuning}.items():
        monkeypatch.setenv(variable, value)
    script = stub(tmp_path, "env")

    result = AgentSessionsLauncher(str(script)).launch(request())

    assert result.ok
    seen = dict(line.split("=", 1) for line in result.output.splitlines() if "=" in line)
    for variable, value in tuning.items():
        assert seen.get(variable) == value, variable
    assert "UNRELATED_SECRET" not in seen
    assert seen["AGENT_MAIL_PROJECT"] == "receiver"
    for variable in leaked.keys() - {"AGENT_MAIL_PROJECT"}:
        assert variable not in seen, variable


def test_launch_failures_never_raise(tmp_path: Path) -> None:
    failing = stub(tmp_path, "echo broken >&2\nexit 3")

    assert not AgentSessionsLauncher(str(failing)).launch(request()).ok
    missing = AgentSessionsLauncher(str(tmp_path / "absent")).launch(request())
    assert not missing.ok and "absent" in missing.output
    slow = AgentSessionsLauncher(str(stub(tmp_path, "sleep 5")), timeout_seconds=0.2)
    assert not slow.launch(request()).ok


@pytest.mark.parametrize(
    ("name", "program"), [("tmux", "tmux"), ("headless", "headless"), ("konsole-tab", "konsole")]
)
def test_real_agent_sessions_accepts_the_dry_run_argv(
    tmp_path: Path, name: str, program: str
) -> None:
    executable = shutil.which("agent-sessions")
    if executable is None:
        pytest.skip("agent-sessions is not installed")
    wake = replace(request(), checkout=tmp_path, spawn_token=secrets.token_hex(8))

    result = AgentSessionsLauncher(executable, launcher=name, dry_run=True).launch(wake)

    assert result.ok, result.output
    assert result.output.startswith("would run: ")
    command = shlex.split(result.output.removeprefix("would run: "))
    if command[0] == "systemd-run":
        # agent-sessions 0.4 isolates the Konsole launcher from the daemon's
        # cgroup; older installations still print the terminal command itself.
        assert name == "konsole-tab"
        assert "--user" in command and "--scope" in command
        assert f"--unit=agent-session-{wake.spawn_token}" in command
        assert command[-2] == "_launch"
        assert Path(command[-1]).name == f"{wake.spawn_token}.json"
    else:
        assert command[0] == program
