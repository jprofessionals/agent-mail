"""Deliver hints through T3's CLI to an explicitly bound existing conversation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from uuid import UUID

from agent_mail.codex_app_server import RPC_TIMEOUT_SECONDS, DeliveryError


def validate_thread_id(value: str) -> str:
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise ValueError(
        "t3_thread_id must be the exact T3 conversation UUID, not the Codex session ID"
    )


class T3Code:
    def __init__(self, environment: Mapping[str, str], thread_id: str) -> None:
        self.thread_id = validate_thread_id(thread_id)
        self.environment = dict(environment)
        self.command = (
            environment.get("AGENT_MAIL_T3_CLI")
            or environment.get("T3CODE_CLI_PATH")
            or shutil.which("t3", path=environment.get("PATH", os.defpath))
            or str(Path(environment.get("HOME") or Path.home()) / ".t3/bin/t3")
        )

    def _run(self, *args: str, output: str | None = None) -> str:
        command = [self.command, "thread", *args, "--json"]
        if home := self.environment.get("T3CODE_HOME"):
            command.extend(["--base-dir", home])
        dispatched = output is not None
        try:
            result = subprocess.run(
                command,
                input=output,
                capture_output=True,
                text=True,
                env=self.environment,
                timeout=RPC_TIMEOUT_SECONDS,
                check=False,
            )
        except OSError:
            raise DeliveryError(
                "Cannot start T3 CLI; install t3 or set AGENT_MAIL_T3_CLI to its executable"
            ) from None
        except subprocess.TimeoutExpired:
            raise DeliveryError(
                "T3 CLI timed out" + ("; notification acceptance is unknown" if dispatched else ""),
                uncertain=dispatched,
                attempted=dispatched,
            ) from None
        if result.returncode:
            # A send may have reached the server before the CLI failed. Never expose
            # CLI output: authentication diagnostics can contain credentials.
            raise DeliveryError(
                "T3 CLI failed; "
                + (
                    "notification acceptance is unknown; check the mailbox"
                    if dispatched
                    else "check T3 is running and the conversation is accessible"
                ),
                uncertain=dispatched,
                attempted=dispatched,
            )
        return result.stdout

    def notify(self, output: str, still_current: Callable[[], bool]) -> bool:
        raw = self._run("show", self.thread_id, "--messages", "0")
        try:
            thread = json.loads(raw)["thread"]
            if (
                not isinstance(thread, dict)
                or thread.get("threadId") != self.thread_id
                or thread.get("archived") is not False
            ):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise DeliveryError("T3 conversation is unknown, archived, or mismatched") from None
        if not still_current():
            return False
        # Stdin keeps hint metadata out of the process arguments. No --wait: T3
        # queues the next turn without interrupting a busy conversation.
        self._run("send", self.thread_id, "-", output=output)
        return True
