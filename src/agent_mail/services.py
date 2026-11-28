from __future__ import annotations

import ctypes
import errno
import fcntl
import json
import logging
import os
import platform
import secrets
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from agent_mail.liveness import Liveness, OwnerProcess, owner_liveness
from agent_mail.models import (
    FEEDBACK_IMPACTS,
    FEEDBACK_KINDS,
    FEEDBACK_SURFACES,
    REUSABLE_SESSION_RE,
    AgentId,
    Message,
    QueueKind,
    QueueLocation,
    ReapedRole,
    RoleOwner,
    RoleSuspension,
    WakeMarker,
    utc_now,
)
from agent_mail.processing import processing_guard
from agent_mail.store import FRONT_MATTER_RE, AgentMailStore, ParseError, StoreError
from agent_mail.templates import ROLE_NAME_RE
from agent_mail.thread_guard import ThreadGuard


class OperationError(StoreError):
    pass


AT_FDCWD = -100
RENAME_NOREPLACE = 1
RELEASE_LOG = "release-log.jsonl"
WAKE_MARKER = "wake.yaml"
SUSPENSION = "suspended.yaml"
WAKE_LOG = "wake-log.jsonl"
# Past this size an append compacts the wake log. Compaction keeps the latest
# resume, which resets the loop caps, and every event inside the retention
# window, which covers the hourly cap and status's woken_today.
WAKE_LOG_MAX_BYTES = 256 * 1024
WAKE_LOG_RETENTION = timedelta(hours=48)


class MailOperations:
    def __init__(self, store: AgentMailStore) -> None:
        self.store = store

    def deliver(
        self,
        draft: Path,
        *,
        sender: AgentId | None = None,
        sender_role: str | None = None,
        now: datetime | None = None,
    ) -> Path:
        if not draft.is_file():
            raise OperationError(f"draft does not exist: {draft}")
        placeholder = QueueLocation("draft", QueueKind.SHARED, draft.parent)
        message = self.store.parse_message(draft, placeholder, draft=True)
        if message.routing_errors:
            raise OperationError("; ".join(message.routing_errors))
        if sender_role is not None and sender is None:
            raise OperationError("sender_role requires an exact sender")
        if sender is not None:
            if message.from_agent is not None and message.from_agent != sender:
                raise OperationError("draft from_agent does not match the signing agent")
            message = replace(message, from_agent=sender)
        if sender_role is not None:
            if message.from_role is not None and message.from_role != sender_role:
                raise OperationError("draft from_role does not match --as-role")
            message = replace(message, from_role=sender_role)
        if message.from_agent is None:
            raise OperationError("delivery requires from_agent")
        if message.to_role is not None and message.to_agent is not None:
            raise OperationError("new mail cannot target both role and agent")
        if message.from_role is not None:
            with self._locked_role(message.from_project, message.from_role, create=False):
                owner = self.store.role_owner(message.from_project, message.from_role)
                if owner is None or owner.agent != message.from_agent:
                    raise OperationError("from_agent does not own from_role")
                return self._guarded_delivery(message, draft, now=now)
        return self._guarded_delivery(message, draft, now=now)

    def _guarded_delivery(self, message: Message, draft: Path, *, now: datetime | None) -> Path:
        guard = ThreadGuard(self.store)
        with guard.locked():
            path = self._deliver(message, draft, now=now)
            try:
                guard._inspect({message.thread}, now or utc_now(), persist=True)
            except (StoreError, OSError, ValueError) as error:
                # Publication already succeeded. Never invite a duplicate send;
                # eligibility checks will fail closed until state is repaired.
                logging.getLogger(__name__).error(
                    "queued %s; guard unavailable: %s", message.id, error
                )
            return path

    def send(
        self,
        *,
        from_project: str,
        to: str,
        sender: AgentId,
        sender_role: str,
        body: str,
        subject: str | None = None,
        needs_reply: bool = False,
        message_type: str = "request",
        thread: str | None = None,
        now: datetime | None = None,
    ) -> Path:
        """Create, sign, and publish a message without a caller-managed draft file."""
        message_id = self.new_message_id(now=now)
        to_project, to_role, to_agent = self._parse_address(to)
        data: dict[str, Any] = {
            "protocol": 3,
            "id": message_id,
            "thread": thread or message_id,
            "from": from_project,
            "from_agent": str(sender),
            "from_role": sender_role,
            "to": to_project,
            "type": message_type,
            "status": "open",
            "needs_reply": needs_reply,
        }
        if subject:
            data["subject"] = subject
        if to_role:
            data["to_role"] = to_role
        if to_agent:
            data["to_agent"] = str(to_agent)
        return self._deliver_generated(data, body, sender, sender_role, now=now)

    def report_feedback(
        self,
        *,
        from_project: str,
        sender: AgentId,
        sender_role: str | None,
        kind: str,
        report: str,
        impacts: tuple[str, ...] = (),
        surface: str | None = None,
        title: str | None = None,
        observed_version: str | None = None,
        related_message_ids: tuple[str, ...] = (),
        reporter_interface: str,
        reporter_version: str,
        now: datetime | None = None,
    ) -> Path:
        """Send structured Agent Mail feedback without requiring a role."""
        report = report.strip()
        if not report:
            raise OperationError("feedback report cannot be empty")
        if kind not in FEEDBACK_KINDS:
            raise OperationError(f"unknown feedback type: {kind}")
        invalid_impacts = sorted(set(impacts) - set(FEEDBACK_IMPACTS))
        if invalid_impacts:
            raise OperationError(f"unknown feedback impact: {', '.join(invalid_impacts)}")
        if surface is not None and surface not in FEEDBACK_SURFACES:
            raise OperationError(f"unknown feedback surface: {surface}")
        if reporter_interface not in {"cli", "mcp"}:
            raise OperationError(f"unknown feedback reporter interface: {reporter_interface}")

        message_id = self.new_message_id(now=now)
        feedback: dict[str, Any] = {
            "schema": 1,
            "kind": kind,
            "impacts": list(dict.fromkeys(impacts)),
            "reporter_interface": reporter_interface,
            "reporter_agent_mail_version": reporter_version,
        }
        if surface is not None:
            feedback["surface"] = surface
        if observed_version is not None:
            feedback["observed_agent_mail_version"] = observed_version
        if related_message_ids:
            feedback["related_message_ids"] = list(dict.fromkeys(related_message_ids))
        data: dict[str, Any] = {
            "protocol": 3,
            "id": message_id,
            "thread": message_id,
            "from": from_project,
            "from_agent": str(sender),
            "from_role": sender_role,
            "to": "agent-mail",
            "to_role": "triage",
            "type": "feedback",
            "status": "open",
            "needs_reply": False,
            "subject": self._feedback_subject(kind, report, title),
            "feedback": feedback,
        }
        return self._deliver_generated(data, report, sender, sender_role, now=now)

    def reply(
        self,
        parent_id: str,
        *,
        sender: AgentId,
        sender_role: str | None,
        body: str,
        subject: str | None = None,
        needs_reply: bool = False,
        now: datetime | None = None,
    ) -> Path:
        """Reply using the parent's durable role address, or its exact actor fallback."""
        parent = self.store.find_message(parent_id)
        message_id = self.new_message_id(now=now)
        data: dict[str, Any] = {
            "protocol": 3,
            "id": message_id,
            "thread": parent.thread,
            "from": parent.to_project,
            "from_agent": str(sender),
            "from_role": sender_role,
            "to": parent.from_project,
            "type": "reply",
            "status": "open",
            "needs_reply": needs_reply,
            "in_reply_to": parent.id,
        }
        if subject:
            data["subject"] = subject
        # Roleless replies are a capability of this held parent, not general
        # send authority. Keep its queue locked through publication so release
        # or archive cannot race the ownership check.
        with self._locked_message(parent) if sender_role is None else nullcontext():
            if sender_role is None:
                parent = self.store.parse_message(parent.path, parent.location)
                if (
                    parent.location.kind is not QueueKind.PROCESSING
                    or parent.location.role is not None
                    or parent.location.agent != sender
                    or parent.to_agent not in (None, sender)
                    or parent.location.project != parent.to_project
                    or parent.claimed_role is not None
                    or parent.claimed_by not in (None, sender)
                    or parent.status in {"done", "rejected"}
                    or parent.routing_errors
                ):
                    raise OperationError(
                        "only the current exact processing owner may reply without a role"
                    )
            return self._deliver_generated(data, body, sender, sender_role, now=now)

    def claim_next(self, project: str, role: str, agent: AgentId) -> Path | None:
        """Claim the oldest eligible message for a role, retrying harmless claim races."""
        self._require_role_owner(project, role, agent)
        return self._claim_oldest(self._role_queued(project, role), agent, role)

    def claim_next_direct(self, project: str, agent: AgentId) -> Path | None:
        """Claim the oldest eligible message addressed to this exact session."""
        return self._claim_oldest(self._direct_queued(project, agent), agent, None)

    @staticmethod
    def _role_queued(project: str, role: str) -> Callable[[Message], bool]:
        return lambda message: (
            message.to_project == project
            and message.to_role == role
            and message.location.kind is QueueKind.ROLE
        )

    @staticmethod
    def _direct_queued(project: str, agent: AgentId) -> Callable[[Message], bool]:
        return lambda message: (
            message.to_project == project
            and message.to_agent == agent
            and message.location.kind is QueueKind.AGENT
            and message.location.agent == agent
        )

    def _claim_oldest(
        self, queued: Callable[[Message], bool], agent: AgentId, role: str | None
    ) -> Path | None:
        while True:
            candidates = sorted(
                filter(queued, self.store.messages()),
                key=lambda message: (message.delivered_at, message.id),
            )
            decisions = ThreadGuard(self.store).inspect(
                {message.thread for message in candidates}, now=utc_now(), persist=True
            )
            candidates = [
                message for message in candidates if decisions[message.thread].state == "ready"
            ]
            if not candidates:
                return None
            try:
                return self.claim(candidates[0].id, agent, role=role)
            except OperationError as error:
                if not any(
                    marker in str(error)
                    for marker in (
                        "concurrently",
                        "not found",
                        "already processing",
                        "thread deferred",
                    )
                ):
                    raise
                self.store.invalidate_index()

    def deferred_threads(self, project: str, role: str) -> dict[str, dict[str, Any]]:
        """Explain queued work left behind when no eligible next message exists."""
        return self._deferred(self._role_queued(project, role))

    def deferred_direct_threads(self, project: str, agent: AgentId) -> dict[str, dict[str, Any]]:
        """Explain direct mail left behind when no eligible next message exists."""
        return self._deferred(self._direct_queued(project, agent))

    def _deferred(self, queued: Callable[[Message], bool]) -> dict[str, dict[str, Any]]:
        decisions = ThreadGuard(self.store).inspect(
            {message.thread for message in filter(queued, self.store.messages())}
        )
        return {
            thread: decision.payload()
            for thread, decision in decisions.items()
            if decision.state != "ready"
        }

    @staticmethod
    def new_message_id(*, now: datetime | None = None) -> str:
        timestamp = (now or utc_now()).astimezone(UTC)
        ordered = timestamp.strftime("%Y%m%dT%H%M%S%fZ")
        return f"{ordered}-{secrets.token_hex(8)}"

    def _deliver_generated(
        self,
        data: dict[str, Any],
        body: str,
        sender: AgentId,
        sender_role: str | None,
        *,
        now: datetime | None,
    ) -> Path:
        message_id = str(data["id"])
        draft = self.store.root / f".draft-{message_id}.tmp"
        draft.write_text(
            f"---\n{yaml.safe_dump(data, sort_keys=False)}---\n{body.rstrip()}\n",
            encoding="utf-8",
        )
        try:
            return self.deliver(draft, sender=sender, sender_role=sender_role, now=now)
        finally:
            draft.unlink(missing_ok=True)

    @staticmethod
    def _feedback_subject(kind: str, report: str, title: str | None) -> str:
        if title is not None and title.strip():
            summary = " ".join(title.split())
        else:
            summary = next((line.strip() for line in report.splitlines() if line.strip()), kind)
        return f"[{kind}] {summary[:120]}"

    @staticmethod
    def _parse_address(value: str) -> tuple[str, str | None, AgentId | None]:
        if "#" in value and "@" in value:
            raise OperationError(f"invalid address: {value!r}")
        if "#" in value:
            project, role = value.split("#", 1)
            if not project or not role:
                raise OperationError(f"invalid role address: {value!r}")
            return project, role, None
        if "@" in value:
            project, agent = value.split("@", 1)
            if not project or not agent:
                raise OperationError(f"invalid agent address: {value!r}")
            return project, None, AgentId.parse(agent)
        if not value:
            raise OperationError("destination project cannot be empty")
        return value, None, None

    def _deliver(self, message: Message, draft: Path, *, now: datetime | None) -> Path:
        self.store.mutation_path(message.id)
        if self.store.message_exists(message.id):
            raise OperationError(f"message id already exists: {message.id}")
        self.store.mutation_path(message.to_project)
        shared_inbox = self.store.mutation_path(message.to_project, "inbox")
        if not shared_inbox.is_dir():
            raise OperationError(f"unknown destination project: {message.to_project}")

        updates: dict[str, Any] = {
            "protocol": 3,
            "delivered_at": self._iso(now or utc_now()),
            "status": "open",
            "from_agent": str(message.from_agent),
            "from_role": message.from_role,
        }
        if message.type == "reply":
            if message.in_reply_to is None:
                raise OperationError("reply requires in_reply_to")
            parent = self.store.find_message(message.in_reply_to)
            if parent.from_agent is None:
                raise OperationError("reply parent has no exact from_agent")
            if message.to_project != parent.from_project:
                raise OperationError("reply project does not match parent's sender project")
            if parent.protocol == 3 and parent.from_role is not None:
                if message.to_role is not None and message.to_role != parent.from_role:
                    raise OperationError("reply to_role does not match parent's from_role")
                if message.to_agent is not None:
                    raise OperationError("role reply cannot target an exact agent")
                updates.update({"to_role": parent.from_role, "to_agent": None})
                destination = self._role_directory(message.to_project, parent.from_role) / "inbox"
            else:
                if message.to_role is not None:
                    raise OperationError("exact reply cannot target a role")
                if message.to_agent is not None and message.to_agent != parent.from_agent:
                    raise OperationError("reply to_agent does not match parent's from_agent")
                target = parent.from_agent
                updates.update({"to_agent": str(target), "to_role": None})
                destination = self._agent_queue(message.to_project, target, "inbox")
        elif message.to_role is not None:
            destination = self._role_directory(message.to_project, message.to_role) / "inbox"
        elif message.to_agent is not None:
            destination = self._agent_queue(message.to_project, message.to_agent, "inbox")
        else:
            destination = shared_inbox
        destination.mkdir(parents=True, exist_ok=True)
        final = destination / f"{message.id}.md"
        temporary = destination / f"{message.id}.md.tmp"
        if temporary.exists():
            raise OperationError(f"delivery target already exists: {final}")
        temporary.write_text(self._updated_text(draft, updates), encoding="utf-8")
        try:
            try:
                self._rename_noreplace(temporary, final)
            except FileExistsError as error:
                raise OperationError(f"delivery target already exists: {final}") from error
        finally:
            temporary.unlink(missing_ok=True)
        self.store.invalidate_index()
        return final

    def claim(
        self,
        message_id: str,
        agent: AgentId,
        *,
        role: str | None = None,
        now: datetime | None = None,
    ) -> Path:
        message = self._find_for_operation(message_id)
        if message.location.kind is QueueKind.PROCESSING:
            raise OperationError(f"message is already processing: {message_id}")
        if message.location.kind is QueueKind.AGENT:
            if role is not None:
                raise OperationError("exact direct mail cannot be claimed as a role")
            if message.location.agent != agent or message.to_agent != agent:
                raise OperationError("foreign direct messages require explicit takeover")
        elif message.location.kind is QueueKind.ROLE:
            if message.to_role != message.location.role:
                raise OperationError("role queue does not match message to_role")
            queue_role = message.location.role or ""
            if role is not None and role != queue_role:
                raise OperationError("--as-role does not match the message role")
            with self._locked_role(message.to_project, queue_role, create=False):
                self._require_role_owner(message.to_project, queue_role, agent)
                return self._claim_transition(message, agent, role=queue_role, now=now)
        elif message.location.kind is QueueKind.SHARED:
            if message.to_agent is not None or message.to_role is not None:
                raise OperationError("routed mail cannot be claimed as shared")
            if role is not None:
                with self._locked_role(message.to_project, role, create=False):
                    self._require_role_owner(message.to_project, role, agent)
                    return self._claim_transition(message, agent, role=role, now=now)
        else:
            raise OperationError(f"message cannot be claimed from {message.location.kind}")
        return self._claim_transition(message, agent, role=None, now=now)

    def _claim_transition(
        self,
        message: Message,
        agent: AgentId,
        *,
        role: str | None,
        now: datetime | None,
    ) -> Path:
        destination = (
            self._role_directory(message.to_project, role) / "processing"
            if role is not None
            else self._agent_queue(message.to_project, agent, "processing")
        )
        guard = ThreadGuard(self.store)
        with processing_guard(self.store.root), guard.locked():
            decision = guard._inspect({message.thread}, now or utc_now(), persist=True)[
                message.thread
            ]
            if decision.state != "ready":
                raise OperationError(f"thread deferred ({decision.state}): {decision.reason}")
            return self._transition(
                message,
                destination,
                {
                    "status": "in-progress",
                    "claimed_by": str(agent),
                    "claimed_role": role,
                    "claimed_from": message.location.label(),
                    "claimed_at": self._iso(now or utc_now()),
                },
            )

    def takeover(
        self,
        message_id: str,
        agent: AgentId,
        *,
        approved: bool,
        now: datetime | None = None,
    ) -> Path:
        if not approved:
            raise OperationError("takeover requires explicit operator approval")
        message = self._find_for_operation(message_id)
        if message.location.kind not in {QueueKind.AGENT, QueueKind.PROCESSING}:
            raise OperationError("takeover applies only to direct inbox or processing mail")
        if message.location.agent is None:
            raise OperationError("role processing transfers through role transfer or reclaim")
        if message.location.agent == agent:
            raise OperationError("use ordinary claim for your own direct message")
        timestamp = now or utc_now()
        destination = self._agent_queue(message.to_project, agent, "processing")
        guard = ThreadGuard(self.store)
        with processing_guard(self.store.root), guard.locked():
            if message.location.kind is QueueKind.AGENT:
                decision = guard._inspect({message.thread}, timestamp, persist=True)[message.thread]
                if decision.state != "ready":
                    raise OperationError(f"thread deferred ({decision.state}): {decision.reason}")
            return self._transition(
                message,
                destination,
                {
                    "status": "in-progress",
                    "taken_over_from": str(message.location.agent),
                    "to_agent": str(agent),
                    "claimed_by": str(agent),
                    "claimed_role": None,
                    "claimed_from": message.claimed_from or self._infer_claim_source(message),
                    "claimed_at": self._iso(timestamp),
                },
            )

    def handoff(self, message_id: str, current: AgentId, target: AgentId) -> Path:
        message = self._find_for_operation(message_id)
        if message.location.kind is not QueueKind.PROCESSING:
            raise OperationError("only the current processing owner may hand off a message")
        if message.location.role is not None:
            with self._locked_role(message.to_project, message.location.role, create=False):
                self._require_role_owner(message.to_project, message.location.role, current)
                return self._handoff_transition(message, current, target)
        if message.location.agent != current:
            raise OperationError("only the current processing owner may hand off a message")
        return self._handoff_transition(message, current, target)

    def _handoff_transition(self, message: Message, current: AgentId, target: AgentId) -> Path:
        destination = self._agent_queue(message.to_project, target, "inbox")
        return self._transition(
            message,
            destination,
            {
                "status": "open",
                "to_agent": str(target),
                "to_role": None,
                "handed_off_from": str(current),
                "claimed_by": None,
                "claimed_role": None,
                "claimed_from": None,
                "claimed_at": None,
            },
        )

    def release(self, message_id: str, agent: AgentId) -> Path:
        message = self._find_for_operation(message_id)
        if message.location.kind is not QueueKind.PROCESSING:
            raise OperationError("only the current processing owner may mutate this message")
        if message.location.role is not None:
            with self._locked_role(message.to_project, message.location.role, create=False):
                self._require_role_owner(message.to_project, message.location.role, agent)
                return self._release_transition(message)
        if message.location.agent != agent:
            raise OperationError("only the current processing owner may mutate this message")
        return self._release_transition(message)

    def _release_transition(self, message: Message) -> Path:
        source = message.claimed_from or self._infer_claim_source(message)
        destination, restored_agent = self._claim_source_destination(message, source)
        return self._transition(
            message,
            destination,
            {
                "status": "open",
                "to_agent": str(restored_agent) if restored_agent else None,
                "claimed_by": None,
                "claimed_role": None,
                "claimed_from": None,
                "claimed_at": None,
            },
        )

    def archive(self, message_id: str, agent: AgentId, *, status: str = "done") -> Path:
        if status not in {"done", "rejected"}:
            raise OperationError("archive status must be done or rejected")
        message = self._find_for_operation(message_id)
        if message.location.kind is not QueueKind.PROCESSING:
            raise OperationError("only the current processing owner may mutate this message")
        if message.location.role is not None:
            with self._locked_role(message.to_project, message.location.role, create=False):
                self._require_role_owner(message.to_project, message.location.role, agent)
                return self._archive_transition(message, status=status)
        if message.location.agent != agent:
            raise OperationError("only the current processing owner may mutate this message")
        return self._archive_transition(message, status=status)

    def _archive_transition(self, message: Message, *, status: str) -> Path:
        if message.location.role is not None:
            destination = (
                self._role_directory(message.to_project, message.location.role) / "archive"
            )
        elif message.location.agent is not None:
            destination = self._agent_queue(message.to_project, message.location.agent, "archive")
        else:
            raise OperationError("processing message has no owner")
        return self._transition(message, destination, {"status": status})

    def forward(
        self, message_id: str, to_role: str, agent: AgentId, *, now: datetime | None = None
    ) -> Path:
        """Redirect pending role mail to another role of the same project.

        The repair for dead letters and typo'd role names. The redirect is kept
        as forward_history, never a quiet rewrite: reply routing and threading
        depend on the message's history. Mail a live owner or an in-flight wake
        controls is refused: that session decides where its mail goes.
        """
        if ROLE_NAME_RE.fullmatch(to_role) is None:
            raise OperationError(f"invalid role name: {to_role!r}")
        message = self._find_for_operation(message_id)
        if message.location.kind is not QueueKind.ROLE or message.location.role is None:
            raise OperationError("only pending role mail can be forwarded")
        source = message.location.role
        if to_role == source:
            raise OperationError("message is already addressed to that role")
        timestamp = (now or utc_now()).astimezone(UTC)
        destination = self._role_directory(message.to_project, to_role) / "inbox"
        with self._locked_role(message.to_project, source, create=False):
            owner = self.store.role_owner(message.to_project, source)
            if owner is not None and owner_liveness(owner) is not Liveness.DEAD:
                raise OperationError(
                    f"role {message.to_project}#{source} has an owner; "
                    "it decides where its mail goes"
                )
            try:
                marker = self.store.wake_marker(message.to_project, source)
            except StoreError as error:
                raise OperationError(
                    f"role {message.to_project}#{source} has an unreadable wake marker; "
                    "repair it with role resume before forwarding"
                ) from error
            if marker is not None and timestamp < marker.expires_at():
                raise OperationError(
                    f"a wake is in flight for {message.to_project}#{source}; "
                    "the woken session decides where its mail goes"
                )
            # Re-read under the lock: a concurrent forward may have moved the
            # message or extended its history since the unlocked lookup.
            try:
                message = self.store.parse_message(message.path, message.location)
            except StoreError as error:
                raise OperationError(
                    f"message ownership changed concurrently: {message_id}"
                ) from error
            raw_history = (message.raw or {}).get("forward_history")
            history = list(raw_history) if isinstance(raw_history, list) else []
            history.append(
                {
                    "from_role": source,
                    "to_role": to_role,
                    "by": str(agent),
                    "at": self._iso(timestamp),
                }
            )
            return self._transition(
                message, destination, {"to_role": to_role, "forward_history": history}
            )

    def role_acquire(
        self,
        project: str,
        role: str,
        agent: AgentId,
        *,
        display_name: str | None = None,
        now: datetime | None = None,
        process: OwnerProcess | None = None,
        spawn_token: str | None = None,
    ) -> Path:
        role_directory = self._role_directory(project, role)
        role_directory.mkdir(parents=True, exist_ok=True)
        path = role_directory / "owner.yaml"
        data = self._owner_data(agent, display_name, now or utc_now(), process, spawn_token)
        with self._locked_role(project, role):
            if path.exists():
                owner = self.store.role_owner(project, role)
                if owner is None or owner_liveness(owner) is not Liveness.DEAD:
                    raise OperationError(f"role already has an owner: {project}#{role}")
                self._reap_locked(owner, (now or utc_now()).astimezone(UTC))
            temporary = role_directory / f".owner-{os.getpid()}.yaml.tmp"
            temporary.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
            try:
                self._rename_noreplace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            # Only a daemon-authorized native claim may become reusable context.
            try:
                marker_for_context = self.store.wake_marker(project, role)
            except StoreError:
                marker_for_context = None
            if (
                spawn_token is not None
                and marker_for_context is not None
                and marker_for_context.spawn_token == spawn_token
                and not agent.native_id.startswith("wake-")
            ):
                try:
                    if not REUSABLE_SESSION_RE.fullmatch(agent.native_id):
                        raise ValueError("invalid reusable native session id")
                    sessions = {}
                    for kind in ("codex", "claude", *self.store.config.read().get("harnesses", {})):
                        native = self.store.last_session(project, role, kind)
                        if native is not None:
                            sessions[kind] = native
                    sessions[agent.kind] = agent.native_id
                    from agent_mail.registry import ProjectRegistry

                    checkout = ProjectRegistry(self.store).projects().get(project)
                    if checkout is not None:
                        saved = role_directory / ".sessions.yaml"
                        descriptor, temporary_name = tempfile.mkstemp(
                            prefix=".sessions-", dir=role_directory
                        )
                        try:
                            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                                yaml.safe_dump(
                                    {
                                        "schema": 1,
                                        "project": project,
                                        "role": role,
                                        "checkout": str(checkout.checkout.resolve()),
                                        "sessions": sessions,
                                    },
                                    stream,
                                )
                            os.replace(temporary_name, saved)
                        finally:
                            Path(temporary_name).unlink(missing_ok=True)
                except (OSError, StoreError, ValueError) as error:
                    logging.getLogger(__name__).warning(
                        "could not save reusable session for %s#%s: %s", project, role, error
                    )
            # A woken session releases and exits quickly; a marker left behind
            # would block the role's next wake for the whole TTL.
            if spawn_token is not None:
                try:
                    marker = self.store.wake_marker(project, role)
                except StoreError:
                    marker = None  # a corrupt marker must never block a claim
                if marker is not None and marker.spawn_token == spawn_token:
                    # The claim is already committed; a failed clean-up must not
                    # undo it, and the marker expires on its TTL anyway.
                    with suppress(OSError):
                        (role_directory / WAKE_MARKER).unlink(missing_ok=True)
                        self._append_wake_event(
                            project, role, "marker-cleared", (now or utc_now()).astimezone(UTC),
                            spawn_token, None,
                        )  # fmt: skip
        (role_directory / "inbox").mkdir(exist_ok=True)
        return path

    def role_release(self, project: str, role: str, agent: AgentId) -> None:
        with self._locked_role(project, role, create=False):
            owner = self.store.role_owner(project, role)
            if owner is None:
                raise OperationError(f"role has no owner: {project}#{role}")
            if owner.agent != agent:
                raise OperationError("only the current owner may release a role")
            (self._role_directory(project, role) / "owner.yaml").unlink()

    def role_reap(
        self, project: str, role: str, *, now: datetime | None = None
    ) -> ReapedRole | None:
        """Release a role whose recorded owner process has died.

        Never guesses: an owner with no recorded process, or whose liveness
        cannot be read, keeps the role.
        """
        with self._locked_role(project, role, create=False):
            owner = self.store.role_owner(project, role)
            if owner is None or owner_liveness(owner) is not Liveness.DEAD:
                return None
            return self._reap_locked(owner, (now or utc_now()).astimezone(UTC))

    def role_refresh_process(
        self, project: str, role: str, agent: AgentId, process: OwnerProcess
    ) -> bool:
        """Re-pin a role to the process now serving its owning session.

        A resumed session keeps its identity but runs in a new process. Only a
        missing, incomplete, unverifiable or dead pin is replaced: a live pin
        belongs to a process that is still serving this session.
        """
        with self._locked_role(project, role, create=False):
            owner = self.store.role_owner(project, role)
            if owner is None or owner.agent != agent:
                return False
            recorded = (owner.pid, owner.pid_start, owner.pid_ns, owner.boot_id)
            if recorded == (process.pid, process.pid_start, process.pid_ns, process.boot_id):
                return False
            if owner_liveness(owner) is Liveness.ALIVE:
                return False
            path = self._role_directory(project, role) / "owner.yaml"
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            data.update(self._pin_data(process))
            temporary = path.with_suffix(".yaml.tmp")
            temporary.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
            os.replace(temporary, path)
            return True

    def wake_begin(
        self,
        project: str,
        role: str,
        *,
        spawn_token: str,
        trigger: str,
        ttl_seconds: int,
        now: datetime | None = None,
    ) -> WakeMarker:
        """Record a wake in flight. Written before spawning, so a second pass
        sees the role as taken for the whole startup window."""
        if not spawn_token:
            raise OperationError("spawn_token must be a non-empty string")
        if not trigger:
            raise OperationError("trigger must be a non-empty string")
        if ttl_seconds < 1:
            raise OperationError(f"ttl_seconds must be at least 1, got {ttl_seconds}")
        timestamp = (now or utc_now()).astimezone(UTC)
        guard = ThreadGuard(self.store)
        with self._locked_role(project, role, create=False), guard.locked():
            owner = self.store.role_owner(project, role)
            if owner is not None and owner_liveness(owner) is not Liveness.DEAD:
                raise OperationError(f"role has an owner: {project}#{role}")
            if self.store.role_suspension(project, role) is not None:
                raise OperationError(f"role is suspended: {project}#{role}")
            existing = self.store.wake_marker(project, role)
            if existing is not None and timestamp < existing.expires_at():
                raise OperationError(f"a wake is already in flight: {project}#{role}")
            prefix = f"agent-mail:{project}#{role}:"
            if trigger.startswith(prefix):
                message = self.store.find_message(trigger.removeprefix(prefix))
                decision = guard._inspect({message.thread}, timestamp, persist=True)[message.thread]
                if decision.state != "ready":
                    raise OperationError(f"thread deferred ({decision.state}): {decision.reason}")
            marker = WakeMarker(project, role, spawn_token, timestamp, ttl_seconds, trigger)
            self._write_yaml(
                self._role_directory(project, role) / WAKE_MARKER,
                {
                    "spawn_token": spawn_token,
                    "created_at": self._iso(timestamp),
                    "ttl_seconds": ttl_seconds,
                    "trigger": trigger,
                },
            )
            self._append_wake_event(project, role, "wake", timestamp, spawn_token, trigger)
            return marker

    def wake_end(
        self,
        project: str,
        role: str,
        *,
        spawn_token: str,
        event: str,
        now: datetime | None = None,
    ) -> bool:
        """Remove the in-flight marker if it still carries spawn_token."""
        timestamp = (now or utc_now()).astimezone(UTC)
        with self._locked_role(project, role, create=False):
            marker = self.store.wake_marker(project, role)
            if marker is None or marker.spawn_token != spawn_token:
                return False
            (self._role_directory(project, role) / WAKE_MARKER).unlink()
            self._append_wake_event(project, role, event, timestamp, spawn_token, None)
            return True

    def record_wake_event(
        self,
        project: str,
        role: str,
        *,
        event: str,
        spawn_token: str | None = None,
        detail: str | None = None,
        now: datetime | None = None,
    ) -> None:
        timestamp = (now or utc_now()).astimezone(UTC)
        with self._locked_role(project, role, create=False):
            self._append_wake_event(project, role, event, timestamp, spawn_token, detail)

    def role_suspend(
        self,
        project: str,
        role: str,
        *,
        reason: str,
        detail: str,
        thread: str | None = None,
        now: datetime | None = None,
    ) -> RoleSuspension:
        if not reason:
            raise OperationError("reason must be a non-empty string")
        if not detail:
            raise OperationError("detail must be a non-empty string")
        if thread == "":
            raise OperationError("thread must be a non-empty string when given")
        timestamp = (now or utc_now()).astimezone(UTC)
        with self._locked_role(project, role, create=False):
            existing = self.store.role_suspension(project, role)
            if existing is not None:
                return existing
            data: dict[str, Any] = {
                "reason": reason,
                "detail": detail,
                "suspended_at": self._iso(timestamp),
            }
            if thread is not None:
                data["thread"] = thread
            self._write_yaml(self._role_directory(project, role) / SUSPENSION, data)
            self._append_wake_event(project, role, "suspended", timestamp, None, detail)
            return RoleSuspension(project, role, reason, detail, timestamp, thread)

    def role_resume(
        self, project: str, role: str, *, agent: AgentId, now: datetime | None = None
    ) -> None:
        """Only a human clears a suspension; a self-resuming loop breaker is not one.

        This is also the supported repair for corrupt wake state: a suspension
        is cleared whether or not it parses, and an unparseable wake marker,
        which would otherwise block every wake of the role, is removed.
        """
        timestamp = (now or utc_now()).astimezone(UTC)
        with self._locked_role(project, role, create=False):
            directory = self._role_directory(project, role)
            suspension_path = directory / SUSPENSION
            marker_path = directory / WAKE_MARKER
            suspended = suspension_path.exists()
            suspension_corrupt = False
            if suspended:
                try:
                    self.store.role_suspension(project, role)
                except StoreError:
                    suspension_corrupt = True
            marker_corrupt = False
            if marker_path.exists():
                try:
                    self.store.wake_marker(project, role)
                except StoreError:
                    marker_corrupt = True
            if not suspended and not marker_corrupt:
                raise OperationError(f"role is not suspended: {project}#{role}")
            if marker_corrupt:
                marker_path.unlink(missing_ok=True)
                self._append_wake_event(
                    project, role, "marker-cleared", timestamp, None,
                    f"corrupt marker removed by {agent}",
                )  # fmt: skip
            if suspended:
                suspension_path.unlink(missing_ok=True)
                detail = f"{agent} (corrupt suspension)" if suspension_corrupt else str(agent)
                self._append_wake_event(project, role, "resumed", timestamp, None, detail)

    def migrate_loop_suspensions(self, *, now: datetime | None = None) -> list[str]:
        """Operator migration for obsolete rate guards. Preserve every other hold.

        This deliberately does not emit 'resumed': crash/requeue budgets survive.
        """
        migrated = []
        for project in self.store.projects():
            for role in self.store.roles(project):
                with self._locked_role(project, role, create=False):
                    suspension = self.store.role_suspension(project, role)
                    if suspension is None or suspension.reason not in {
                        "exchanges-per-thread",
                        "wakes-per-role-per-hour",
                    }:
                        continue
                    (self._role_directory(project, role) / SUSPENSION).unlink()
                    self._append_wake_event(
                        project, role, "guard-migrated", now or utc_now(), None, suspension.reason
                    )
                    migrated.append(f"{project}#{role}")
        return migrated

    def _append_wake_event(
        self,
        project: str,
        role: str,
        event: str,
        at: datetime,
        spawn_token: str | None,
        detail: str | None,
    ) -> None:
        line = {"event": event, "at": self._iso(at)}
        if spawn_token is not None:
            line["spawn_token"] = spawn_token
        if detail is not None:
            line["detail"] = detail
        path = self._role_directory(project, role) / WAKE_LOG
        with path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(line, sort_keys=True) + "\n")
        # The event is recorded; a failed compaction leaves the log as it is.
        with suppress(OSError, ValueError):
            if path.stat().st_size > WAKE_LOG_MAX_BYTES:
                self._compact_wake_log(path, at)

    @staticmethod
    def _compact_wake_log(path: Path, now: datetime) -> None:
        """Rewrite the log with the latest resume and the recent events, in order.

        Callers hold the role lock. Malformed lines are dropped.
        """
        cutoff = now - WAKE_LOG_RETENTION
        entries: list[tuple[str, str, datetime]] = []
        for text in path.read_text(encoding="utf-8").splitlines():
            try:
                data = json.loads(text)
                event = data["event"]
                at = AgentMailStore._parse_datetime(data.get("at"), path, required=True)
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, ParseError):
                continue
            if isinstance(event, str) and at is not None:
                entries.append((text, event, at))
        resumes = [index for index, entry in enumerate(entries) if entry[1] == "resumed"]
        last_resume = max(resumes, key=lambda index: (entries[index][2], index), default=None)
        kept = [
            text
            for index, (text, _event, at) in enumerate(entries)
            if at >= cutoff or index == last_resume
        ]
        temporary = path.with_suffix(path.suffix + ".tmp")
        try:
            temporary.write_text("".join(text + "\n" for text in kept), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _write_yaml(path: Path, data: dict[str, Any]) -> None:
        temporary = path.with_suffix(path.suffix + ".tmp")
        try:
            temporary.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def reap_dead_owners(
        self,
        projects: set[str] | None = None,
        *,
        now: datetime | None = None,
        on_error: Callable[[str, str | None, Exception], None] | None = None,
    ) -> list[ReapedRole]:
        """Reap every dead owner. on_error(project, role, error) hears about each
        project or role the sweep had to skip; role is None for a whole project."""
        reaped: list[ReapedRole] = []
        for project in self.store.projects():
            if projects is not None and project not in projects:
                continue
            try:
                roles = self.store.roles(project)
            except OSError as error:
                # An unlistable project must not abort the sweep of the others.
                if on_error is not None:
                    on_error(project, None, error)
                continue
            for role in roles:
                try:
                    result = self.role_reap(project, role, now=now)
                except (StoreError, OSError) as error:
                    # An unreadable, vanished or unwritable role counts as owned;
                    # one failing role must not abort the sweep.
                    if on_error is not None:
                        on_error(project, role, error)
                    continue
                if result is not None:
                    reaped.append(result)
        return reaped

    def _reap_locked(self, owner: RoleOwner, timestamp: datetime) -> ReapedRole:
        # A dead owner can never finish what it claimed. Requeue it so the next
        # owner, or a woken session, sees it as pending again.
        role_directory = self._role_directory(owner.project, owner.role)
        processing = role_directory / "processing"
        location = QueueLocation(owner.project, QueueKind.PROCESSING, processing, role=owner.role)
        requeued: list[str] = []
        for path in sorted(processing.glob("*.md")) if processing.is_dir() else []:
            try:
                message = self.store.parse_message(path, location)
            except ParseError:
                continue  # stays put and shows as unroutable
            try:
                self._release_transition(message)
            except OperationError:
                continue  # cannot be moved back; stays visible in processing
            requeued.append(message.id)
        reaped = ReapedRole(
            owner.project,
            owner.role,
            owner.agent,
            owner.pid,
            timestamp,
            tuple(requeued),
            pid_start=owner.pid_start,
            pid_ns=owner.pid_ns,
            boot_id=owner.boot_id,
        )
        # Log first: a crash between the two steps must not lose the record.
        with (role_directory / RELEASE_LOG).open("a", encoding="utf-8") as log:
            log.write(json.dumps(reaped.payload(), sort_keys=True) + "\n")
        (role_directory / "owner.yaml").unlink()
        return reaped

    def role_transfer(
        self,
        project: str,
        role: str,
        current: AgentId,
        target: AgentId,
        *,
        display_name: str | None = None,
        now: datetime | None = None,
    ) -> Path:
        with self._locked_role(project, role, create=False):
            owner = self.store.role_owner(project, role)
            if owner is None or owner.agent != current:
                raise OperationError("only the current owner may transfer a role")
            path = self._role_directory(project, role) / "owner.yaml"
            temporary = path.with_suffix(".yaml.tmp")
            temporary.write_text(
                # No pin: this process is the transferrer, not the target. The target
                # re-pins the role on its next open_session.
                yaml.safe_dump(
                    self._owner_data(target, display_name, now or utc_now()),
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            os.replace(temporary, path)
            return path

    def role_reclaim(
        self,
        project: str,
        role: str,
        agent: AgentId,
        *,
        approved: bool,
        display_name: str | None = None,
        now: datetime | None = None,
        process: OwnerProcess | None = None,
    ) -> Path:
        if not approved:
            raise OperationError("role reclaim requires explicit operator approval")
        timestamp = (now or utc_now()).astimezone(UTC)
        observed = self.store.role_owner(project, role)
        if observed is None:
            raise OperationError(f"role has no owner: {project}#{role}")
        with self._locked_role(project, role, create=False):
            owner = self.store.role_owner(project, role)
            if owner is None:
                raise OperationError(f"role has no owner: {project}#{role}")
            if owner.agent != observed.agent or owner.source_mtime != observed.source_mtime:
                raise OperationError(f"role ownership changed concurrently: {project}#{role}")
            if owner.agent == agent:
                raise OperationError("agent already owns role")
            path = self._role_directory(project, role) / "owner.yaml"
            data = self._owner_data(agent, display_name, timestamp, process)
            data.update(
                {
                    "reclaimed_from": str(owner.agent),
                    "reclaimed_at": self._iso(timestamp),
                }
            )
            temporary = path.with_suffix(".yaml.tmp")
            temporary.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
            os.replace(temporary, path)
            return path

    def role_adopt(
        self,
        project: str,
        role: str,
        agent: AgentId,
        from_agent: AgentId,
        *,
        message_ids: tuple[str, ...] = (),
        approved: bool,
        now: datetime | None = None,
    ) -> list[Path]:
        if not approved:
            raise OperationError("role adoption requires explicit operator approval")
        timestamp = (now or utc_now()).astimezone(UTC)
        with self._locked_role(project, role, create=False):
            self._require_role_owner(project, role, agent)
            if message_ids:
                messages = [self._find_for_operation(message_id) for message_id in message_ids]
            else:
                messages = [
                    message
                    for message in self.store.messages()
                    if message.to_project == project
                    and message.to_role == role
                    and message.location.agent == from_agent
                    and message.location.kind in {QueueKind.AGENT, QueueKind.PROCESSING}
                ]
            if not messages:
                raise OperationError("no eligible messages to adopt")
            if len({message.id for message in messages}) != len(messages):
                raise OperationError("message ids for adoption must be unique")
            for message in messages:
                if message.to_project != project:
                    raise OperationError(f"message is outside project {project}: {message.id}")
                if message.protocol not in {2, 3} or message.from_agent is None:
                    raise OperationError(
                        f"message lacks a protocol-2/3 sender identity: {message.id}"
                    )
                if message.routing_errors:
                    raise OperationError(
                        f"message has invalid routing: {message.id}: "
                        + "; ".join(message.routing_errors)
                    )
                if message.location.kind not in {QueueKind.AGENT, QueueKind.PROCESSING}:
                    raise OperationError(f"message is not in an agent queue: {message.id}")
                if message.location.agent != from_agent:
                    raise OperationError(f"message is not owned by {from_agent}: {message.id}")
            adopted: list[Path] = []
            for message in messages:
                processing = message.location.kind is QueueKind.PROCESSING
                destination = self._role_directory(project, role) / (
                    "processing" if processing else "inbox"
                )
                updates: dict[str, Any] = {
                    "protocol": 3,
                    "to_role": role,
                    "to_agent": None,
                    "adopted_by_role": role,
                    "adopted_from_agent": str(from_agent),
                    "adopted_from_protocol": message.protocol,
                    "adopted_at": self._iso(timestamp),
                }
                if processing:
                    updates.update(
                        {
                            "status": "in-progress",
                            "claimed_by": str(agent),
                            "claimed_role": role,
                            "claimed_from": message.claimed_from or f"agent:{from_agent}",
                            "claimed_at": self._iso(timestamp),
                        }
                    )
                else:
                    updates.update(
                        {
                            "status": "open",
                            "claimed_by": None,
                            "claimed_role": None,
                            "claimed_from": None,
                            "claimed_at": None,
                        }
                    )
                adopted.append(self._transition(message, destination, updates))
            return adopted

    def _agent_queue(self, project: str, agent: AgentId, queue: str) -> Path:
        return self.store.mutation_path(project, "agents", agent.kind, agent.native_id, queue)

    def _role_directory(self, project: str, role: str) -> Path:
        return self.store.mutation_path(project, "roles", role)

    def _find_for_operation(self, message_id: str) -> Message:
        try:
            return self.store.find_message(message_id, include_archive=False)
        except StoreError as error:
            if str(error).startswith("message not found:"):
                raise OperationError(f"message not found: {message_id}") from error
            raise OperationError(f"message ownership changed concurrently: {message_id}") from error

    def _claim_source_destination(
        self, message: Message, source: str
    ) -> tuple[Path, AgentId | None]:
        if source == "shared":
            return self.store.mutation_path(message.to_project, "inbox"), None
        if source.startswith("role:"):
            role = source.removeprefix("role:")
            if not role or "/" in role or role in {".", ".."}:
                raise OperationError(f"invalid claimed_from role: {source}")
            return self.store.mutation_path(message.to_project, "roles", role, "inbox"), None
        if source.startswith("agent:"):
            original = AgentId.parse(source.removeprefix("agent:"))
            return self._agent_queue(message.to_project, original, "inbox"), original
        raise OperationError(f"invalid claimed_from queue: {source}")

    @staticmethod
    def _infer_claim_source(message: Message) -> str:
        if message.to_role is not None and message.to_agent is None:
            return f"role:{message.to_role}"
        if message.to_agent is not None:
            return f"agent:{message.to_agent}"
        return "shared"

    def _require_role_owner(self, project: str, role: str, agent: AgentId) -> None:
        owner = self.store.role_owner(project, role)
        if owner is None or owner.agent != agent:
            raise OperationError("only the current role owner may mutate role mail")

    @contextmanager
    def _locked_role(self, project: str, role: str, *, create: bool = True) -> Iterator[None]:
        directory = self._role_directory(project, role)
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        elif not directory.is_dir():
            raise OperationError(f"role has no owner: {project}#{role}")
        try:
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError as error:
            raise OperationError(f"role has no owner: {project}#{role}") from error
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    @contextmanager
    def _locked_message(self, message: Message) -> Iterator[None]:
        directory = message.path.parent
        try:
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError as error:
            raise OperationError(f"message ownership changed concurrently: {message.id}") from error
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            if not message.path.is_file():
                raise OperationError(f"message ownership changed concurrently: {message.id}")
            yield
        finally:
            os.close(descriptor)

    def _transition(self, message: Message, destination: Path, updates: dict[str, Any]) -> Path:
        with self._locked_message(message):
            original = message.path.read_text(encoding="utf-8")
            self._rewrite(message.path, updates)
            try:
                return self._atomic_move(message, destination)
            except BaseException:
                if message.path.exists():
                    temporary = message.path.with_suffix(message.path.suffix + ".rollback.tmp")
                    temporary.write_text(original, encoding="utf-8")
                    os.replace(temporary, message.path)
                raise

    def _atomic_move(self, message: Message, destination: Path) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        final = destination / message.path.name
        try:
            self._rename_noreplace(message.path, final)
        except FileNotFoundError as error:
            raise OperationError(f"message ownership changed concurrently: {message.id}") from error
        except FileExistsError as error:
            raise OperationError(f"destination already exists: {final}") from error
        self.store.invalidate_index()
        return final

    @staticmethod
    def _rename_noreplace(source: Path, destination: Path) -> None:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "darwin":
            rename = libc.renamex_np
            rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            if rename(os.fsencode(source), os.fsencode(destination), 4) == 0:
                return
            number = ctypes.get_errno()
            raise OSError(number, os.strerror(number), destination)
        prefix: list[int] = []
        try:
            renameat2 = libc.renameat2
        except AttributeError as error:
            # musl omits the wrapper; use the same atomic kernel operation.
            number = {"x86_64": 316, "aarch64": 276}.get(platform.machine())
            if sys.platform != "linux" or number is None:
                raise OperationError(
                    "atomic no-replace rename is unavailable on this host"
                ) from error
            renameat2 = libc.syscall
            prefix = [number]
        renameat2.argtypes = [
            *([ctypes.c_long] if prefix else []),
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int
        result = renameat2(
            *prefix,
            AT_FDCWD,
            os.fsencode(source),
            AT_FDCWD,
            os.fsencode(destination),
            RENAME_NOREPLACE,
        )
        if result == 0:
            return
        error_number = ctypes.get_errno()
        if error_number == errno.EEXIST:
            raise FileExistsError(error_number, os.strerror(error_number), destination)
        raise OSError(error_number, os.strerror(error_number), destination)

    @staticmethod
    def _owner_data(
        agent: AgentId,
        display_name: str | None,
        now: datetime,
        process: OwnerProcess | None = None,
        spawn_token: str | None = None,
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "agent_id": str(agent),
            "assigned_at": MailOperations._iso(now),
        }
        if display_name:
            data["display_name"] = display_name
        if process is not None:
            data.update(MailOperations._pin_data(process))
        if spawn_token:  # an empty token would make owner.yaml unreadable
            data["spawn_token"] = spawn_token
        return data

    @staticmethod
    def _pin_data(process: OwnerProcess) -> dict[str, Any]:
        return {
            "pid": process.pid,
            "pid_start": process.pid_start,
            "pid_ns": process.pid_ns,
            "boot_id": process.boot_id,
        }

    @staticmethod
    def _iso(value: datetime) -> str:
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _updated_text(path: Path, updates: dict[str, Any]) -> str:
        text = path.read_text(encoding="utf-8")
        match = FRONT_MATTER_RE.match(text)
        if match is None:
            raise ParseError(f"missing YAML front matter: {path}")
        loaded = yaml.safe_load(match.group("header"))
        if not isinstance(loaded, dict):
            raise ParseError(f"front matter is not a mapping: {path}")
        for key, value in updates.items():
            if value is None:
                loaded.pop(key, None)
            else:
                loaded[key] = value
        body = text[match.end() :]
        return f"---\n{yaml.safe_dump(loaded, sort_keys=False)}---\n{body}"

    @classmethod
    def _rewrite(cls, path: Path, updates: dict[str, Any]) -> None:
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(cls._updated_text(path, updates), encoding="utf-8")
        os.replace(temporary, path)
