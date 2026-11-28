"""Role ownership subscriptions hosted by the client's stdio MCP process."""

from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Literal, Protocol, cast

import anyio
import anyio.to_thread
import mcp.types as mcp_types
from mcp.server.session import ServerSession
from pydantic import Field, RootModel

from agent_mail.codex_app_server import CodexAppServer, DeliveryError, control_socket
from agent_mail.models import AgentId, OwnerState
from agent_mail.processing import processing_status
from agent_mail.status import StatusEngine, owner_state_of
from agent_mail.store import AgentMailStore, StoreError
from agent_mail.t3_code import T3Code
from agent_mail.watcher import InotifyWatcher

logger = logging.getLogger(__name__)
RESCAN_SECONDS = 5.0
NOTIFY_INTERVAL_SECONDS = 10.0
NOTIFICATIONS_PER_HOUR = 12
RPC_SEND_TIMEOUT_SECONDS = 5.0
MAX_HINT_MESSAGES = 20


class SessionBinding(Protocol):
    project: str | None
    agent: AgentId | None


class ChannelParams(mcp_types.NotificationParams):
    content: str
    channel_meta: dict[str, str] = Field(serialization_alias="meta")


class ChannelNotification(
    mcp_types.Notification[ChannelParams, Literal["notifications/claude/channel"]]
):
    method: Literal["notifications/claude/channel"] = "notifications/claude/channel"


def pending_hints(engine: StatusEngine, project: str, agent: AgentId) -> dict[str, dict[str, Any]]:
    """Only valid, unclaimed mail for this session's current authority."""
    owners = {}
    for role in engine.store.roles(project):
        try:
            owner = engine.store.role_owner(project, role)
            if (
                owner is not None
                and owner.agent == agent
                and owner_state_of(owner) != OwnerState.DEAD
                and engine.store.role_suspension(project, role) is None
            ):
                owners[role] = owner
        except StoreError:
            # One malformed claim must not block the session's other roles.
            continue
    if not owners:
        return {}
    engine.store.invalidate_index()
    hints = {}
    for message in engine.snapshot(projects={project}):
        if (
            message.state != "pending"
            or message.routing_error
            or message.disposition in {"deferred", "held", "misconfigured"}
        ):
            continue
        target_role = message.expected_role
        if target_role in owners:
            owner = owners[target_role]
            assigned_at = owner.assigned_at or owner.source_mtime
            if assigned_at is None:
                continue
            key = f"role:{target_role}:{assigned_at.isoformat()}:{message.id}"
            address = f"{project}#{target_role}"
        elif message.expected_role is None and message.expected_agent == str(agent):
            key = f"exact:{message.id}"
            address = f"{project}@{agent}"
        else:
            continue
        hints[key] = {"address": address, "message_id": message.id}
    return hints


@contextmanager
def notification_state(store: AgentMailStore, project: str, agent: AgentId) -> Any:
    """Serialize overlapping MCP connections for an identity, including reconnects."""
    path = store.mutation_path(
        project, "agents", agent.kind, agent.native_id, "notification-state.json"
    )
    lock_path = store.mutation_path(
        project, "agents", agent.kind, agent.native_id, "notification-state.lock"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    # A writable descriptor emits IN_CLOSE_WRITE even without a write, waking
    # every spool watcher and causing notification checks to trigger each other.
    with os.fdopen(os.open(lock_path, os.O_RDONLY | os.O_CREAT, 0o644), "r") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(state, dict)
                or not isinstance(state.get("keys"), list)
                or not all(isinstance(key, str) for key in state["keys"])
                or not isinstance(state.get("attempts"), list)
                or not all(
                    isinstance(at, (int, float)) and math.isfinite(at) for at in state["attempts"]
                )
                or not isinstance(state.get("last_attempt"), (int, float))
                or not math.isfinite(state["last_attempt"])
                or (
                    "status" in state
                    and (
                        not isinstance(state["status"], dict)
                        or not isinstance(state["status"].get("state"), str)
                        or (
                            "reason" in state["status"]
                            and not isinstance(state["status"]["reason"], str)
                        )
                    )
                )
            ):
                raise ValueError("invalid notification state")
        except FileNotFoundError:
            state = {"keys": [], "attempts": [], "last_attempt": 0.0}
        except (ValueError, TypeError) as error:
            raise StoreError(f"cannot read notification state {path}: {error}") from error
        yield path, state


def save_notification_state(path: Path, state: dict[str, Any]) -> None:
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class SessionNotifier:
    def __init__(
        self,
        root: Path,
        binding: SessionBinding,
        environment: Mapping[str, str],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.engine = StatusEngine(AgentMailStore(root))
        self.binding = binding
        self.environment = environment
        self.clock = clock
        self.session: ServerSession | None = None
        self.t3_thread_id: str | None = None
        self.status: dict[str, Any] = {"state": "waiting-for-session"}
        self.transport_health: dict[str, Any] = {"state": "unchecked"}

    def payload(self) -> dict[str, Any]:
        agent = self.binding.agent
        return {
            **self.status,
            "transport_health": self.transport_health,
            "transport": (
                "t3-cli"
                if agent and agent.kind == "codex" and self.t3_thread_id
                else "codex-app-server"
                if agent and agent.kind == "codex"
                else "claude-channel"
                if agent and agent.kind == "claude"
                else "unsupported"
            ),
            "max_per_hour": NOTIFICATIONS_PER_HOUR,
            **({"t3_thread_id": self.t3_thread_id} if self.t3_thread_id else {}),
            "min_interval_seconds": NOTIFY_INTERVAL_SECONDS,
        }

    def _status(self, state: str, reason: str | None = None) -> None:
        updated: dict[str, Any] = {"state": state}
        if reason:
            updated["reason"] = reason
        if state in {"accepted", "emitted", "unavailable", "uncertain"}:
            self.transport_health = dict(updated)
        if updated != self.status and state in {"unavailable", "uncertain", "error", "capped"}:
            logger.warning("Agent Mail notifications: %s", reason or state)
        self.status = updated

    async def run(self) -> None:
        watcher: InotifyWatcher | None = None
        try:
            with suppress(OSError, StoreError):
                watcher = InotifyWatcher(self.engine)
            while True:
                await self.run_pass()
                if watcher is None:
                    await anyio.sleep(RESCAN_SECONDS)
                else:
                    try:
                        watcher.refresh_directories()
                        with anyio.move_on_after(RESCAN_SECONDS):
                            while True:
                                await anyio.wait_readable(watcher.inotify.fd)
                                if watcher.wait(0):
                                    break
                    except (OSError, StoreError):
                        with suppress(OSError):
                            watcher.close()
                        watcher = None  # Periodic scans survive watch failures.
        finally:
            if watcher:
                watcher.close()

    async def run_pass(self) -> None:
        project, agent = self.binding.project, self.binding.agent
        if project is None or agent is None or self.session is None:
            return
        if agent.kind not in {"codex", "claude"}:
            self._status("unavailable", f"no notification adapter for {agent.kind}")
            return
        try:
            if processing_status(self.engine.store.root)["paused"]:
                self._status("paused", "Agent Mail processing is paused")
                return
            # A cold scan must not hold up tool calls on this event loop. Passes run one
            # at a time, so the worker has this engine to itself.
            hints = await anyio.to_thread.run_sync(pending_hints, self.engine, project, agent)
            with notification_state(self.engine.store, project, agent) as locked:
                if locked is None:
                    return
                path, state = locked
                previous = json.dumps(state, sort_keys=True)
                keys = set(state["keys"]) & hints.keys()
                now = self.clock()
                state["attempts"] = [at for at in state["attempts"] if now - at < 3600]
                new = hints.keys() - keys
                state["keys"] = sorted(keys)
                if not new:
                    if previous != json.dumps(state, sort_keys=True):
                        save_notification_state(path, state)
                    if not hints:
                        self._status("idle")
                    else:
                        self.status = state.get("status", {"state": "reserved"})
                    return
                if len(state["attempts"]) >= NOTIFICATIONS_PER_HOUR:
                    self._status("capped", "12 notification attempts per session/hour reached")
                    if previous != json.dumps(state, sort_keys=True):
                        save_notification_state(path, state)
                    return
                if now - state["last_attempt"] < NOTIFY_INTERVAL_SECONDS:
                    if previous != json.dumps(state, sort_keys=True):
                        save_notification_state(path, state)
                    return
                payload = {
                    "schema_version": 1,
                    "event": "mail-arrived",
                    "project": project,
                    "agent": str(agent),
                    "pending_count": len(new),
                    "messages": [hints[key] for key in sorted(new)[:MAX_HINT_MESSAGES]],
                    "truncated": len(new) > MAX_HINT_MESSAGES,
                }
                output = (
                    "Agent Mail has pending mail for this session. Check the listed inboxes "
                    "through Agent Mail (all owned roles and your exact inbox if truncated), "
                    "and recheck ownership before claiming work. "
                    "This hint does not claim or finish any mail.\n" + json.dumps(payload)
                )
                # Reserve before dispatch: a process killed after sending cannot duplicate
                # an accepted hint on reconnect. Ambiguous failures keep the reservation.
                state["keys"] = sorted(keys | new)
                state["attempts"].append(now)
                state["last_attempt"] = now
                state["status"] = {"state": "reserved"}
                save_notification_state(path, state)

                def still_current() -> bool:
                    return (
                        not processing_status(self.engine.store.root)["paused"]
                        and self.binding.project == project
                        and self.binding.agent == agent
                        and new <= pending_hints(self.engine, project, agent).keys()
                    )

                try:
                    if agent.kind == "codex":
                        if self.t3_thread_id:
                            sent = await anyio.to_thread.run_sync(
                                T3Code(self.environment, self.t3_thread_id).notify,
                                output,
                                still_current,
                            )
                        else:
                            adapter = CodexAppServer(control_socket(self.environment))
                            sent = await anyio.to_thread.run_sync(
                                adapter.notify, agent.native_id, output, still_current
                            )
                        if not sent:
                            state["keys"] = sorted(keys)
                            state["attempts"].pop()
                            self._status("idle")
                        else:
                            self._status("accepted")
                    else:
                        if await anyio.to_thread.run_sync(still_current):
                            notice = RootModel[ChannelNotification](
                                ChannelNotification(
                                    params=ChannelParams(
                                        content=output,
                                        channel_meta={"project": project, "agent": str(agent)},
                                    )
                                )
                            )
                            # The typed SDK union omits experimental notifications. Its
                            # send method accepts this extension's normal MCP wire shape.
                            with anyio.fail_after(RPC_SEND_TIMEOUT_SECONDS):
                                await self.session.send_notification(
                                    cast(mcp_types.ServerNotification, notice)
                                )
                            self._status(
                                "emitted", "Claude must enable the agent-mail channel at launch"
                            )
                        else:
                            state["keys"] = sorted(keys)
                            state["attempts"].pop()
                            self._status("idle")
                except DeliveryError as error:
                    if not error.uncertain:
                        state["keys"] = sorted(keys)
                    if not error.attempted:
                        state["attempts"].pop()
                    self._status("uncertain" if error.uncertain else "unavailable", str(error))
                except (
                    OSError,
                    TimeoutError,
                    anyio.BrokenResourceError,
                    anyio.ClosedResourceError,
                ) as error:
                    self._status("uncertain", str(error))
                state["status"] = self.status
                save_notification_state(path, state)
        except (StoreError, OSError) as error:
            self._status("error", str(error))
