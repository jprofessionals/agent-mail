"""Running a role's template once, in the foreground, with no spool traffic.

`agent-mail role exec` resolves the same template the wake daemon does, so a
direct review and a woken one get the same charter and model policy. A
one-shot run cannot answer permission prompts, so the template's tool_args
must carry the sandbox or permission flags the role needs.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_mail.launcher import harness_command, session_free_environment
from agent_mail.templates import RoleTemplate


class DirectRunError(RuntimeError):
    """The tool could not be started at all."""


@dataclass(frozen=True)
class DirectRun:
    argv: tuple[str, ...]
    prompt: str
    cwd: Path


def direct_run(template: RoleTemplate, task: str, cwd: Path) -> DirectRun:
    """Build the command and stdin prompt for one run of the template's tool."""
    prompt = f"{template.prompt}\n\n{task}"
    if template.adapter is not None:
        argv = tuple(harness_command(template, prompt, headless=True))
        if template.adapter.get("prompt_mode", "argument") == "argument":
            prompt = ""
    elif template.tool == "codex":
        argv = ("codex", "exec", *template.launch_args(), "-C", str(cwd), "-")
    else:
        # With no positional prompt, claude -p reads it from stdin.
        argv = ("claude", "-p", *template.launch_args())
    return DirectRun(argv, prompt, cwd)


def direct_environment(inherited: Mapping[str, str], project: str | None) -> dict[str, str]:
    """The caller's environment, minus its session identity, bound to the project.

    Run from inside a Claude or Codex session, the child would otherwise bind
    the caller's agent identity or think it is nested in the caller's session.
    """
    environment = session_free_environment(inherited)
    if project is not None:
        environment["AGENT_MAIL_PROJECT"] = project
    return environment


def execute(run: DirectRun, environment: Mapping[str, str] | None = None) -> int:
    """Run the tool with inherited stdout and stderr; return its exit code."""
    try:
        completed = subprocess.run(
            run.argv,
            input=run.prompt,
            text=True,
            cwd=run.cwd,
            env=dict(os.environ if environment is None else environment),
            check=False,
        )
    except FileNotFoundError:
        raise DirectRunError(f"{run.argv[0]} is not installed or not on PATH") from None
    except OSError as error:
        raise DirectRunError(f"cannot start {run.argv[0]}: {error}") from None
    # A child killed by a signal reports -N; a shell would report 128 + N.
    return completed.returncode if completed.returncode >= 0 else 128 - completed.returncode
