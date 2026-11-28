"""Launch woken sessions with bundled workers or optional agent-sessions support."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_mail.config import Configuration
from agent_mail.identity import NATIVE_ID_VARIABLES
from agent_mail.templates import RoleTemplate
from agent_mail.wake import WakeRequest

# Per-session agent-sessions state must not reach a new wake. Other variables
# are subject to filtered_launch_environment's allowlist. DRY_RUN is stripped:
# inherited, it would silently turn a real wake into a dry run that still exits 0.
PER_SESSION_AGENT_SESSIONS = (
    "SPAWN_TOKEN",
    "TRIGGER",
    "WAKE_ROLE",
    "WAKE_PROJECT",
    "LIFECYCLE",
    "LAUNCHER",
    "IGNORE",
    "PARENT_PID",
    "SOURCED",
    "DRY_RUN",
    "DEFAULT_IDLE_TIMEOUT",
)
# The daemon may run inside an operator's session. Its identity, project and
# session state must not reach a woken session, whose MCP server would
# otherwise bind the operator's identity or the wrong project, and a woken
# claude must not think it is nested inside Claude Code.
SESSION_VARIABLES = frozenset(
    {
        "AGENT_MAIL_AGENT_ID",
        "AGENT_MAIL_PROJECT",
        "CLAUDE_ENV_FILE",
        "CLAUDECODE",
        *NATIVE_ID_VARIABLES.values(),
        *(f"AGENT_SESSIONS_{name}" for name in PER_SESSION_AGENT_SESSIONS),
    }
)
# Launcher names. tmux works on headless servers; konsole-tab requires the
# external agent-sessions backend and a graphical session.
LAUNCHERS = ("tmux", "headless", "konsole-tab")


def session_free_environment(inherited: Mapping[str, str]) -> dict[str, str]:
    """The inherited environment without the caller's own session identity."""
    return {
        name: value
        for name, value in inherited.items()
        if name not in SESSION_VARIABLES and not name.startswith("CLAUDE_CODE_")
    }


def filtered_launch_environment(
    inherited: Mapping[str, str], extra_names: tuple[str, ...] = ()
) -> dict[str, str]:
    allowed = {
        "HOME",
        "PATH",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "TERM",
        "COLORTERM",
        "LANG",
        "SSH_AUTH_SOCK",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "MCP_PROTOCOL_NEGOTIATION",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "DBUS_SESSION_BUS_ADDRESS",
        "XAUTHORITY",
    }
    allowed.update(extra_names)
    return {
        name: value
        for name, value in session_free_environment(inherited).items()
        if name in allowed or name.startswith(("LC_", "XDG_", "AGENT_MAIL_", "AGENT_SESSIONS_"))
    }


def launch_environment(request: WakeRequest, inherited: Mapping[str, str]) -> dict[str, str]:
    environment = filtered_launch_environment(inherited, request.template.environment)
    environment["AGENT_MAIL_PROJECT"] = request.project
    return environment


@dataclass(frozen=True)
class LaunchResult:
    ok: bool
    argv: tuple[str, ...]
    output: str


class AgentSessionsLauncher:
    def __init__(
        self,
        executable: str = "agent-sessions",
        *,
        launcher: str = "tmux",
        dry_run: bool = False,
        hold: bool = True,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.executable = executable
        self.launcher = launcher
        self.dry_run = dry_run
        self.hold = hold
        self.timeout_seconds = timeout_seconds

    @property
    def needs_display(self) -> bool:
        """Only a Konsole tab needs WAYLAND_DISPLAY or DISPLAY to appear."""
        return self.launcher == "konsole-tab"

    def argv(self, request: WakeRequest) -> list[str]:
        if request.resume_session is not None or request.template.adapter is not None:
            raise ValueError("context reuse and custom harnesses require wake.backend: builtin")
        argv = [self.executable]
        if self.dry_run:
            argv.append("--dry-run")
        argv += [
            "start",
            "--tool", request.template.tool,
            "--cwd", str(request.checkout),
            "--role", request.role,
            "--project", request.project,
            "--lifecycle", request.template.lifecycle,
        ]  # fmt: skip
        if request.template.lifecycle == "grace" and request.idle_timeout is not None:
            argv += ["--idle-timeout", request.idle_timeout]
        argv += [
            "--launcher", self.launcher,
            "--trigger", request.trigger,
            "--spawn-token", request.spawn_token,
        ]  # fmt: skip
        for tool_arg in request.template.launch_args():
            argv += ["--tool-arg", tool_arg]
        # A headless session has no window to keep open; agent-sessions refuses
        # --hold there with exit 2.
        if self.hold and self.launcher != "headless":
            argv.append("--hold")
        argv += ["--", request.charter]
        return argv

    def launch(self, request: WakeRequest) -> LaunchResult:
        try:
            argv = self.argv(request)
        except ValueError as error:
            return LaunchResult(False, (), str(error))
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
                env=launch_environment(request, os.environ),
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return LaunchResult(False, tuple(argv), str(error))
        output = (completed.stdout + completed.stderr).strip()
        return LaunchResult(completed.returncode == 0, tuple(argv), output)


def harness_command(
    template: RoleTemplate,
    prompt: str,
    *,
    headless: bool = False,
    resume_session: str | None = None,
) -> list[str]:
    """Build explicit argument vectors. No commands are interpreted by a shell."""
    from agent_mail.models import REUSABLE_SESSION_RE

    if resume_session is not None and not REUSABLE_SESSION_RE.fullmatch(resume_session):
        raise ValueError("invalid reusable native session id")
    if template.adapter is not None:
        adapter = template.adapter
        argv = list(adapter["command"])
        if headless:
            argv.extend(adapter.get("headless_args", []))
        if resume_session:
            if not adapter.get("resume_args"):
                raise ValueError(f"{template.tool} has no configured resume_args")
            argv.extend(
                arg.replace("{session_id}", resume_session) for arg in adapter["resume_args"]
            )
        argv.extend(template.launch_args())
        if adapter.get("prompt_mode", "argument") == "argument":
            argv.append(prompt)
        return argv
    if template.tool == "codex":
        argv = ["codex"]
        if headless:
            argv.append("exec")
        if resume_session:
            argv.extend(["resume", resume_session])
        argv.extend(template.launch_args())
        argv.append("-" if headless else prompt)
        return argv
    argv = ["claude"]
    if headless:
        argv.append("-p")
    if resume_session:
        argv.extend(["--resume", resume_session])
    argv.extend(template.launch_args())
    if not headless:
        argv.append(prompt)
    return argv


class BuiltinLauncher:
    """Portable tmux/headless launcher; agent-sessions remains an optional backend.

    Jobs and logs live privately in the spool, outside source checkouts. A worker
    owns the harness process lifetime; tmux and running agents survive daemon restarts.
    """

    needs_display = False

    def __init__(
        self, root: Path, *, launcher: str = "tmux", dry_run: bool = False, hold: bool = True
    ) -> None:
        self.root, self.launcher, self.dry_run, self.hold = root, launcher, dry_run, hold

    def launch(self, request: WakeRequest) -> LaunchResult:
        headless = self.launcher == "headless"
        try:
            argv = harness_command(
                request.template,
                request.charter,
                headless=headless,
                resume_session=request.resume_session,
            )
        except ValueError as error:
            return LaunchResult(False, (), str(error))
        if self.launcher not in {"tmux", "headless"}:
            return LaunchResult(False, tuple(argv), "konsole-tab needs the agent-sessions backend")
        if not shutil.which(argv[0]):
            return LaunchResult(False, tuple(argv), f"{argv[0]} is not installed or not on PATH")
        if not headless and not shutil.which("tmux"):
            return LaunchResult(False, tuple(argv), "tmux is not installed or not on PATH")
        if self.dry_run:
            return LaunchResult(
                True, tuple(argv), f"would run ({self.launcher}): {shlex.join(argv)}"
            )
        directory = self.root / ".launches"
        directory.mkdir(mode=0o700, exist_ok=True)
        job = directory / f"{request.spawn_token}.json"
        stdin = (headless and request.template.adapter is None) or (
            request.template.adapter is not None
            and request.template.adapter.get("prompt_mode", "argument") == "stdin"
        )
        payload = {
            "argv": argv,
            "environment": launch_environment(request, os.environ),
            "prompt": request.charter if stdin else None,
            "cwd": str(request.checkout),
            "project": request.project,
            "hold": self.hold and not headless,
            "role": request.role,
            "idle_seconds": idle_seconds(request.idle_timeout) if request.idle_timeout else None,
            "root": str(self.root),
            "config": str(Configuration().path) if Configuration().path.exists() else None,
        }
        descriptor = os.open(job, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
        worker = [sys.executable, "-I", "-m", "agent_mail.launcher", str(job)]
        environment = launch_environment(request, os.environ)
        try:
            if headless:
                log = directory / f"{request.spawn_token}.log"
                with log.open("a", encoding="utf-8") as stream:
                    os.chmod(log, 0o600)
                    subprocess.Popen(
                        worker,
                        stdin=subprocess.DEVNULL,
                        stdout=stream,
                        stderr=stream,
                        env=environment,
                        cwd=directory,
                        start_new_session=True,
                        close_fds=True,
                    )
                output = f"headless log: {log}"
            else:
                name = f"mail-{request.project}-{request.role}-{request.spawn_token[:8]}".replace(
                    ".", "_"
                )
                # tmux runs its final argument through a shell; quote every argument.
                completed = subprocess.run(
                    [
                        "tmux",
                        *(
                            ["-L", environment["AGENT_MAIL_TMUX_SOCKET"]]
                            if environment.get("AGENT_MAIL_TMUX_SOCKET")
                            else []
                        ),
                        "new-session",
                        "-d",
                        "-s",
                        name,
                        "-c",
                        str(directory),
                        "-e",
                        f"PATH={environment.get('PATH', '')}",
                        shlex.join(worker),
                    ],
                    env=environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if completed.returncode:
                    job.unlink(missing_ok=True)
                    return LaunchResult(False, tuple(argv), completed.stderr.strip())
                socket = environment.get("AGENT_MAIL_TMUX_SOCKET")
                prefix = shlex.join(["tmux", *(["-L", socket] if socket else [])])
                output = f"attach: {prefix} attach -t {name}"
        except (OSError, subprocess.TimeoutExpired) as error:
            job.unlink(missing_ok=True)
            return LaunchResult(False, tuple(argv), str(error))
        return LaunchResult(True, tuple(argv), output)


class AutoLauncher:
    """Choose bundled or external launch support for each request."""

    def __init__(self, root: Path, executable: str = "agent-sessions", **options: object) -> None:
        self.native = BuiltinLauncher(root, **options)  # type: ignore[arg-type]
        self.legacy = AgentSessionsLauncher(executable, **options)  # type: ignore[arg-type]
        self.executable = executable

    @property
    def needs_display(self) -> bool:
        return self.legacy.needs_display

    def launch(self, request: WakeRequest) -> LaunchResult:
        native = request.resume_session is not None or request.template.adapter is not None
        backend = self.native if native or not shutil.which(self.executable) else self.legacy
        return backend.launch(request)


def _run_job(path: Path) -> int:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    finally:
        path.unlink(missing_ok=True)
    environment = session_free_environment(payload["environment"])
    environment["AGENT_MAIL_PROJECT"] = payload["project"]
    environment["AGENT_MAIL_ROOT"] = payload["root"]
    if payload["config"]:
        environment["AGENT_MAIL_CONFIG"] = payload["config"]
    else:
        environment.pop("AGENT_MAIL_CONFIG", None)
    process = subprocess.Popen(
        payload["argv"],
        stdin=subprocess.PIPE if payload["prompt"] is not None else None,
        text=True,
        cwd=payload["cwd"],
        env=environment,
    )
    idle_since: float | None = None
    prompt = payload["prompt"]
    while True:
        try:
            process.communicate(input=prompt, timeout=1.0 if payload["idle_seconds"] else None)
            break
        except subprocess.TimeoutExpired:
            prompt = None  # communicate already sent the input before timing out
            from agent_mail.store import AgentMailStore

            try:
                store = AgentMailStore(Path(payload["root"]))
                folder = store.mutation_path(payload["project"], "roles", payload["role"])
                idle = (
                    store.role_owner(payload["project"], payload["role"]) is None
                    and store.wake_marker(payload["project"], payload["role"]) is None
                    and not any((folder / "inbox").glob("*.md"))
                    and not any((folder / "processing").glob("*.md"))
                )
            except (OSError, RuntimeError, ValueError):
                idle = False  # uncertainty never kills an agent doing work
            idle_since = (idle_since or time.monotonic()) if idle else None
            if idle_since is not None and time.monotonic() - idle_since >= payload["idle_seconds"]:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                break
    if payload["hold"] and sys.stdin.isatty():
        input(f"Agent exited ({process.returncode}). Press Enter to close. ")
    return process.returncode


def idle_seconds(value: str) -> float:
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([smh]?)", value)
    if match is None or float(match[1]) <= 0:
        raise ValueError("idle timeout must be positive seconds, or a duration such as 10m or 1h")
    return float(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[match[2]]


if __name__ == "__main__":
    raise SystemExit(_run_job(Path(sys.argv[1])))
