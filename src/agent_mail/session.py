from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_mail.identity import IdentityError, resolve_identity
from agent_mail.liveness import Liveness, owner_liveness
from agent_mail.models import AgentId
from agent_mail.registry import ProjectRegistry
from agent_mail.services import OperationError
from agent_mail.status import MessageStatus, StatusEngine
from agent_mail.store import AgentMailStore, StoreError
from agent_mail.watcher import InotifyWatcher


@dataclass(frozen=True)
class SessionRole:
    role: str
    owner: str | None
    owned_by_session: bool


@dataclass(frozen=True)
class SessionContext:
    schema_version: int
    event: str
    project: str
    agent: str
    role: str | None
    state: str
    writable: bool
    required_action: str | None
    reason: str
    owned_roles: tuple[str, ...]
    roles: tuple[SessionRole, ...]

    def payload(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MailboxScope:
    project: str
    agent: AgentId
    role: str | None

    @property
    def kind(self) -> str:
        return "role" if self.role is not None else "exact-agent"

    def payload(self) -> dict[str, str | None]:
        return {
            "kind": self.kind,
            "project": self.project,
            "agent": str(self.agent),
            "role": self.role,
        }


def resolve_project(
    explicit: str | None,
    *,
    cwd: Path | None = None,
    store: AgentMailStore | None = None,
) -> str:
    if explicit:
        return explicit
    working_directory = cwd or Path.cwd()
    if store is not None:
        registered = ProjectRegistry(store).resolve_checkout(working_directory)
        if registered is not None:
            return registered
    try:
        result = subprocess.run(
            ["hindsight-project"],
            cwd=working_directory,
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise OperationError(
            "supply --project because hindsight-project could not resolve this repository"
        ) from error
    projects = [
        line.removeprefix("project:").strip()
        for line in result.stdout.splitlines()
        if line.startswith("project:") and line.removeprefix("project:").strip()
    ]
    if result.returncode != 0 or len(projects) != 1:
        raise OperationError(
            "supply --project because hindsight-project did not return one project tag"
        )
    return projects[0]


def resolve_agent(explicit: str | None) -> AgentId:
    if explicit:
        return AgentId.parse(explicit)
    try:
        return resolve_identity(os.environ)
    except IdentityError as error:
        raise OperationError(str(error)) from error


def session_context(
    store: AgentMailStore,
    project: str,
    agent: AgentId,
    *,
    role: str | None = None,
) -> SessionContext:
    if project not in store.projects():
        raise StoreError(f"unknown project: {project}")
    role_names = set(store.roles(project))
    if role is not None:
        role_names.add(role)
    roles: list[SessionRole] = []
    owned: list[str] = []
    for name in sorted(role_names):
        owner = store.role_owner(project, name)
        owner_text = str(owner.agent) if owner else None
        is_owner = owner is not None and owner.agent == agent
        roles.append(SessionRole(name, owner_text, is_owner))
        if is_owner:
            owned.append(name)

    selected = role
    state: str
    writable: bool
    required_action: str | None
    reason: str
    if selected is not None:
        owner = store.role_owner(project, selected)
        if owner is None:
            state = "available"
            writable = False
            required_action = "acquire"
            reason = f"role {project}#{selected} is unowned"
        elif owner.agent == agent:
            state = "selected"
            writable = True
            required_action = None
            reason = f"session owns {project}#{selected}"
        elif owner_liveness(owner) is Liveness.DEAD:
            state = "available"
            writable = False
            required_action = "acquire"
            reason = (
                f"role {project}#{selected} was held by {owner.agent}, which is no longer running"
            )
        else:
            state = "owned-by-other"
            writable = False
            required_action = "reclaim"
            reason = f"role {project}#{selected} is owned by {owner.agent}"
    elif len(owned) == 1:
        selected = owned[0]
        state = "selected"
        writable = True
        required_action = None
        reason = f"session owns one role: {project}#{selected}"
    elif len(owned) > 1:
        state = "selection-required"
        writable = False
        required_action = "select-role"
        reason = "session owns multiple roles; select one explicitly"
    else:
        state = "role-required"
        writable = False
        required_action = "select-or-define-role"
        reason = "session owns no role; select an existing role or define one"
    return SessionContext(
        schema_version=1,
        event="session-context",
        project=project,
        agent=str(agent),
        role=selected,
        state=state,
        writable=writable,
        required_action=required_action,
        reason=reason,
        owned_roles=tuple(owned),
        roles=tuple(roles),
    )


def mailbox_scope(
    store: AgentMailStore,
    project: str,
    agent: AgentId,
    *,
    role: str | None,
    exact: bool,
) -> MailboxScope:
    if exact:
        if role is not None:
            raise OperationError("--exact cannot be combined with --role")
        if project not in store.projects():
            raise StoreError(f"unknown project: {project}")
        return MailboxScope(project, agent, None)
    context = session_context(store, project, agent, role=role)
    if not context.writable or context.role is None:
        raise OperationError(f"{context.reason}; run agent-mail context --json")
    return MailboxScope(project, agent, context.role)


def check_mailbox(
    engine: StatusEngine,
    scope: MailboxScope,
    *,
    reply_to: str | None = None,
    thread: str | None = None,
    message_type: str | None = None,
) -> dict[str, Any]:
    _verify_scope_owner(engine.store, scope)
    messages = _matching_messages(
        engine,
        scope,
        reply_to=reply_to,
        thread=thread,
        message_type=message_type,
    )
    exact_ids = (
        sorted(
            message.id
            for message in engine.snapshot(projects={scope.project})
            if message.state == "pending" and message.queue == f"agent:{scope.agent}"
        )
        if scope.role is not None
        else []
    )
    _verify_scope_owner(engine.store, scope)
    return {
        "schema_version": 1,
        "event": "mail-check",
        "generated_at": _timestamp(),
        "scope": scope.payload(),
        "filters": {
            "in_reply_to": reply_to,
            "thread": thread,
            "type": message_type,
        },
        "count": len(messages),
        "messages": [asdict(message) for message in messages],
        "exact_mail": (
            {
                "address": f"{scope.project}@{scope.agent}",
                "pending_count": len(exact_ids),
                "message_ids": exact_ids,
            }
            if exact_ids
            else None
        ),
    }


# A wait sleeps in slices this long, so it notices its deadline soon after a resume.
WAIT_SLICE_SECONDS = 5.0
logger = logging.getLogger(__name__)


def boottime() -> float:
    """Seconds on a clock that keeps counting while the machine is suspended."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is None:
        return time.monotonic()
    return time.clock_gettime(clock)


def wait_for_mail(
    engine: StatusEngine,
    scope: MailboxScope,
    *,
    reply_to: str | None = None,
    thread: str | None = None,
    message_type: str | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    if timeout_seconds is not None and timeout_seconds < 0:
        raise OperationError("wait timeout cannot be negative")
    started = boottime()
    watcher: InotifyWatcher | None = None
    watch_failed = False
    try:
        while True:
            engine.store.invalidate_index()
            _verify_scope_owner(engine.store, scope)
            matches = _matching_messages(
                engine,
                scope,
                reply_to=reply_to,
                thread=thread,
                message_type=message_type,
                pending_only=True,
            )
            if matches:
                _verify_scope_owner(engine.store, scope)
                return {
                    "schema_version": 1,
                    "event": "mail-arrived",
                    "generated_at": _timestamp(),
                    "scope": scope.payload(),
                    "message": asdict(matches[0]),
                }
            remaining = (
                None if timeout_seconds is None else timeout_seconds - (boottime() - started)
            )
            if remaining is not None and remaining <= 0:
                return wait_timeout_payload(scope)
            duration = (
                WAIT_SLICE_SECONDS if remaining is None else min(remaining, WAIT_SLICE_SECONDS)
            )
            if watch_failed:
                # This is one native tool call. Local scans never re-arm a
                # model turn, and sleeping prevents a failed watch busy loop.
                time.sleep(duration)
                continue
            try:
                if watcher is None:
                    watcher = InotifyWatcher(engine)
                    # Recheck after installing watches: mail may have arrived
                    # between the first scan and watch setup.
                    continue
                watcher.refresh_directories()
                watcher.wait(duration)
            except (OSError, StoreError) as error:
                if sys.platform == "linux":
                    logger.warning("mail wait watch unavailable; using local scans: %s", error)
                if watcher is not None:
                    watcher.close()
                    watcher = None
                watch_failed = True
    finally:
        if watcher is not None:
            watcher.close()


def wait_timeout_payload(scope: MailboxScope) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "event": "mail-wait-timeout",
        "generated_at": _timestamp(),
        "scope": scope.payload(),
    }


def _matching_messages(
    engine: StatusEngine,
    scope: MailboxScope,
    *,
    reply_to: str | None,
    thread: str | None,
    message_type: str | None,
    pending_only: bool = False,
) -> list[MessageStatus]:
    result: list[MessageStatus] = []
    for message in engine.snapshot(projects={scope.project}):
        # A wait looks for new mail. A message already claimed stays in
        # processing and would otherwise end every wait on its thread at once.
        if pending_only and message.queue.startswith("processing:"):
            continue
        if scope.role is not None:
            addressed = message.expected_role == scope.role or message.processing_role == scope.role
        else:
            addressed = message.expected_agent == str(scope.agent) or message.queue in {
                f"agent:{scope.agent}",
                f"processing:{scope.agent}",
            }
        if not addressed:
            continue
        if reply_to is not None and message.in_reply_to != reply_to:
            continue
        if thread is not None and message.thread != thread:
            continue
        if message_type is not None and message.type != message_type:
            continue
        result.append(message)
    return result


def _verify_scope_owner(store: AgentMailStore, scope: MailboxScope) -> None:
    if scope.role is None:
        return
    owner = store.role_owner(scope.project, scope.role)
    if owner is None or owner.agent != scope.agent:
        raise OperationError(
            f"session no longer owns {scope.project}#{scope.role}; background wait stopped"
        )


def _timestamp() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")
