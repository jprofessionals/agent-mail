"""Deliver mail hints to a loaded thread in the existing local Codex server."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from websockets.exceptions import WebSocketException
from websockets.sync.client import unix_connect
from websockets.sync.connection import Connection

from agent_mail import __version__

RPC_TIMEOUT_SECONDS = 5.0


class DeliveryError(RuntimeError):
    def __init__(self, reason: str, *, uncertain: bool = False, attempted: bool = False) -> None:
        super().__init__(reason)
        self.uncertain = uncertain
        self.attempted = attempted


def control_socket(environment: Mapping[str, str]) -> Path:
    configured = environment.get("AGENT_MAIL_CODEX_SOCKET")
    if configured:
        path = Path(configured)
        if not path.is_absolute():
            raise DeliveryError("AGENT_MAIL_CODEX_SOCKET must be an absolute path")
        return path
    home = Path(environment.get("CODEX_HOME") or Path.home() / ".codex")
    path = home / "app-server-control" / "app-server-control.sock"
    return path


def _validate_socket(path: Path) -> None:
    maximum = 103 if sys.platform == "darwin" else 107
    if len(os.fsencode(path)) > maximum:
        raise DeliveryError(f"Codex socket path exceeds {maximum} bytes; use a shorter CODEX_HOME")
    if path.exists() and path.stat().st_uid != os.getuid():
        raise DeliveryError("Codex socket target must be owned by you")


class CodexAppServer:
    def __init__(self, path: Path) -> None:
        self.path = path

    def notify(self, thread_id: str, output: str, still_current: Callable[[], bool]) -> bool:
        """Return False if ownership changed; never load or resume a closed thread."""
        dispatched = False
        try:
            _validate_socket(self.path)
            with unix_connect(
                path=str(self.path),
                uri="ws://localhost/",
                open_timeout=RPC_TIMEOUT_SECONDS,
                close_timeout=1,
                max_size=1024 * 1024,
            ) as connection:
                self._request(
                    connection,
                    1,
                    "initialize",
                    {
                        "clientInfo": {"name": "agent_mail", "version": __version__},
                        "capabilities": {"experimentalApi": True},
                    },
                )
                connection.send(json.dumps({"method": "initialized", "params": {}}))
                result = self._request(
                    connection, 2, "thread/read", {"threadId": thread_id, "includeTurns": False}
                )
                thread = result.get("thread", {})
                if (
                    not isinstance(thread, dict)
                    or not isinstance(thread.get("status"), dict)
                    or thread.get("id") != thread_id
                    or thread.get("status", {}).get("type") not in {"active", "idle"}
                    or thread.get("ephemeral")
                    or thread.get("archived")
                ):
                    raise DeliveryError("Codex thread is not loaded and persistent")
                if not still_current():
                    return False
                # A lost response after sending cannot prove the turn wasn't queued.
                dispatched = True
                self._request(
                    connection,
                    3,
                    "turn/start",
                    {
                        "threadId": thread_id,
                        "input": [],
                        "toolOutput": {
                            "name": "mail_arrived",
                            "namespace": "agent_mail",
                            "output": output,
                        },
                    },
                    dispatched=True,
                )
                return True
        except DeliveryError:
            raise
        except (OSError, TimeoutError, WebSocketException, ValueError, TypeError) as error:
            raise DeliveryError(str(error), uncertain=dispatched, attempted=dispatched) from error

    @staticmethod
    def _request(
        connection: Connection,
        rpc_id: int,
        method: str,
        params: dict[str, Any],
        *,
        dispatched: bool = False,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + RPC_TIMEOUT_SECONDS
        connection.send(json.dumps({"id": rpc_id, "method": method, "params": params}))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"App Server {method} timed out")
            message = json.loads(connection.recv(timeout=remaining))
            if not isinstance(message, dict):
                raise DeliveryError(
                    "invalid App Server response", uncertain=dispatched, attempted=dispatched
                )
            if message.get("id") != rpc_id:
                continue
            if "error" in message:
                raise DeliveryError(
                    f"App Server rejected {method}: {message['error']}", attempted=dispatched
                )
            result = message.get("result")
            if not isinstance(result, dict):
                raise DeliveryError(
                    f"invalid {method} result", uncertain=dispatched, attempted=dispatched
                )
            return result
