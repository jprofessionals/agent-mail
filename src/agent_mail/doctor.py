"""Focused local diagnostics; never dumps credentials or message bodies."""

from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from agent_mail import __version__
from agent_mail.config import Configuration
from agent_mail.launcher import filtered_launch_environment
from agent_mail.services import MailOperations
from agent_mail.store import AgentMailStore


def diagnose(root: Path | None = None) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []

    def add(name: str, state: str, detail: str) -> None:
        checks.append(dict(name=name, state=state, detail=detail))

    add("platform", "ok" if sys.platform in {"linux", "darwin"} else "error", platform.platform())
    add("python", "ok", sys.version.split()[0])
    add("version", "ok", __version__)
    if shutil.which("git"):
        try:
            version = subprocess.run(
                ["git", "--version"], capture_output=True, text=True, timeout=5, check=True
            ).stdout.strip()
            parts = re.search(r"(\d+)\.(\d+)", version)
            valid = parts is not None and tuple(map(int, parts.groups())) >= (2, 31)
            add("git", "ok" if valid else "error", version + "; >=2.31 for linked worktrees")
        except (OSError, subprocess.SubprocessError) as error:
            add("git", "error", str(error))
    else:
        add("git", "warning", "optional; required to resolve linked Git worktrees")
    config = Configuration()
    try:
        data = config.read()
        add("configuration", "ok", str(config.path))
        spool = root or config.spool()
        if spool is None:
            raise ValueError("run agent-mail config init or set AGENT_MAIL_ROOT")
        store = AgentMailStore(spool)
        if stat.S_IMODE(store.root.stat().st_mode) & 0o077:
            add(
                "spool privacy",
                "warning",
                f"use chmod 700 {shlex.quote(str(store.root))}; mail may be sensitive",
            )
        with tempfile.TemporaryDirectory(prefix=".doctor-", dir=store.root) as folder:
            source, target = Path(folder) / "a", Path(folder) / "b"
            source.write_text("probe")
            MailOperations._rename_noreplace(source, target)
            source.write_text("other")
            try:
                MailOperations._rename_noreplace(source, target)
            except FileExistsError:
                pass
            else:
                raise ValueError("filesystem does not provide exclusive rename")
        add("spool", "ok", f"{store.root}; atomic exclusive rename works")
        heartbeat = store.root / ".agent-mail-waked.yaml"
        if heartbeat.is_file():
            state = yaml.safe_load(heartbeat.read_text())
            if isinstance(state, dict) and state.get("version") != __version__:
                add("wake daemon version", "warning", "restart waked after upgrading")
    except (ValueError, RuntimeError, OSError, yaml.YAMLError, KeyError) as error:
        add("configuration/spool", "error", str(error))
        return checks
    from agent_mail.registry import ProjectRegistry
    from agent_mail.templates import BUILTIN_ROLES, TemplateError, load_template

    add(
        "environment:baseline",
        "ok",
        "inherited names withheld by default (this doctor's environment): "
        + (
            ", ".join(sorted(os.environ.keys() - filtered_launch_environment(os.environ).keys()))
            or "none"
        ),
    )
    for project, registered in ProjectRegistry(store).projects().items():
        directory = registered.checkout / ".agent-mail/roles"
        roles = {
            *BUILTIN_ROLES,
            *(p.stem for p in directory.glob("*.yaml")),
            *data.get("roles", {}),
            *data.get("projects", {}).get(project, {}).get("roles", {}),
        }
        for role in sorted(roles):
            try:
                template = load_template(
                    registered.checkout, role, project=project, config=config, unattended=True
                )
                if template is not None and template.environment:
                    dropped = sorted(
                        os.environ.keys()
                        - filtered_launch_environment(os.environ, template.environment).keys()
                    )
                    add(
                        f"environment:{project}#{role}",
                        "ok",
                        "declared names only: "
                        + (", ".join(template.environment) or "none")
                        + "; inherited names withheld (this doctor's environment): "
                        + (", ".join(dropped) or "none"),
                    )
            except (TemplateError, OSError) as error:
                add(
                    f"role:{project}#{role}",
                    "error",
                    f"{error}; review agent-mail config import-roles --project "
                    f"{shlex.quote(project)} before using --apply",
                )
    wake = data.get("wake", {})
    backend = wake.get("backend", "auto")
    launcher = wake.get("launcher", "tmux")
    required: set[str] = set()
    for project in (None, *data.get("projects", {})):
        specific = data.get("projects", {}).get(project, {})
        roles = {"default", *data.get("roles", {}), *specific.get("roles", {})}
        for role in roles:
            policy = config.role_policy(project, role)
            if policy.get("auto_launch", True):
                required.add(policy.get("tool", "codex"))
                required.update(rule["tool"] for rule in policy.get("sender_rules", []))
    external = shutil.which("agent-sessions")
    if required and backend == "agent-sessions" and not external:
        add("agent-sessions", "error", "external backend requires agent-sessions on PATH")
    if required and launcher == "tmux":
        add("tmux", "ok" if shutil.which("tmux") else "error", "needed for interactive auto-launch")
    if required and launcher == "konsole-tab":
        add(
            "konsole",
            "ok"
            if external
            and shutil.which("konsole")
            and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
            else "error",
            "requires agent-sessions, Konsole and a graphical session",
        )
    tools = {"codex", "claude", *data.get("harnesses", {})}
    for tool in sorted(tools):
        command = data.get("harnesses", {}).get(tool, {}).get("command", [tool])[0]
        add(
            f"harness:{tool}",
            "ok" if shutil.which(command) else "error" if tool in required else "warning",
            f"{command}: needed only by roles configured to use it; authenticate separately",
        )
        if shutil.which(command) and tool in {"claude", "codex"}:
            try:
                version = subprocess.run(
                    [command, "--version"], capture_output=True, text=True, timeout=10, check=True
                ).stdout.strip()
                add(f"version:{tool}", "ok", version)
            except (OSError, subprocess.SubprocessError) as error:
                add(f"version:{tool}", "error", str(error))
    return checks
