from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from agent_mail.liveness import Liveness, holds_wake_slot, owner_liveness
from agent_mail.models import (
    AgentId,
    AttentionState,
    Disposition,
    Message,
    OwnerState,
    QueueKind,
    QueueLocation,
    RoleOwner,
    utc_now,
)
from agent_mail.processing import processing_status
from agent_mail.registry import ProjectRegistry
from agent_mail.store import AgentMailStore, ParseError, StoreError
from agent_mail.templates import TemplateError, load_template
from agent_mail.thread_guard import ThreadGuard, wake_retry_at

# The wake daemon stamps this file at the spool root after every pass.
HEARTBEAT = ".agent-mail-waked.yaml"


@dataclass(frozen=True)
class Thresholds:
    aging_after: timedelta = timedelta(minutes=15)
    stale_after: timedelta = timedelta(hours=1)
    stuck_processing_after: timedelta = timedelta(hours=1)


@dataclass(frozen=True)
class MessageStatus:
    protocol: int | None
    id: str
    project: str
    thread: str
    type: str | None
    feedback: dict[str, Any] | None
    needs_reply: bool | None
    sender_project: str
    sender_agent: str | None
    sender_role: str | None
    expected_project: str
    expected_role: str | None
    expected_agent: str | None
    current_role_owner: str | None
    role_owner_changed: bool
    in_reply_to: str | None
    age_seconds: int
    age_bucket: str
    processing_age_seconds: int | None
    processing_role: str | None
    claimed_by: str | None
    queue: str
    state: str
    path: str
    routing_error: str | None
    owner_state: str | None = None
    disposition: str | None = None
    disposition_reason: str | None = None
    thread_guard: dict[str, Any] | None = None
    wake_retry_at: str | None = None


@dataclass(frozen=True)
class RoleStatus:
    project: str
    role: str
    owner: str
    owner_age_seconds: int
    state: str
    owner_state: str = OwnerState.UNVERIFIED.value


OWNER_STATES = {
    Liveness.ALIVE: OwnerState.LIVE,
    Liveness.DEAD: OwnerState.DEAD,
    Liveness.UNKNOWN: OwnerState.UNVERIFIED,
}


def owner_state_of(owner: RoleOwner | None) -> OwnerState:
    return OwnerState.NONE if owner is None else OWNER_STATES[owner_liveness(owner)]


def _heartbeat_age(heartbeat: dict[str, Any], now: datetime) -> int | None:
    """Seconds since the daemon's last pass, or None when that cannot be told."""
    stamp = heartbeat.get("last_pass_at")
    if isinstance(stamp, datetime):  # YAML may hand back an unquoted timestamp
        last = stamp
    elif isinstance(stamp, str):
        try:
            last = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if last.tzinfo is None or last.utcoffset() is None:
        return None  # a naive time has no defined age
    try:
        return max(0, int((now - last.astimezone(UTC)).total_seconds()))
    except (OverflowError, ValueError):
        return None  # a date at the edge of the calendar has no usable age


def wake_status(
    store: AgentMailStore, *, now: datetime, projects: set[str] | None = None
) -> dict[str, Any]:
    """The wake daemon's heartbeat plus which roles are waking or suspended.

    Nothing in here may raise: a broken heartbeat or spool degrades to
    "unknown" so status keeps working when it matters most."""
    heartbeat: dict[str, Any] | None = None
    age: int | None = None
    try:
        loaded = yaml.safe_load((store.root / HEARTBEAT).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        loaded = None
    if isinstance(loaded, dict):
        age = _heartbeat_age(loaded, now)
        try:
            # Keep the payload JSON-safe whatever a hand-edited file holds.
            heartbeat = json.loads(json.dumps(loaded, default=str))
        except (TypeError, ValueError):
            heartbeat = None
            age = None
    waking: list[str] = []
    suspended: list[dict[str, Any]] = []
    woken_today = 0
    # Counted exactly as plan_wakes counts slots toward max_concurrent_wakes.
    in_flight = 0
    try:
        project_names = store.projects()
    except OSError:
        project_names = []
    for project in project_names:
        if projects is not None and project not in projects:
            continue
        try:
            roles = store.roles(project)
        except OSError:
            continue
        for role in roles:
            address = f"{project}#{role}"
            try:
                owner = store.role_owner(project, role)
                marker = store.wake_marker(project, role)
            except Exception:  # the daemon assumes unreadable state holds a slot
                in_flight += 1
                continue
            if holds_wake_slot(owner):
                in_flight += 1
            if marker is not None and now < marker.expires_at():
                waking.append(address)
                in_flight += 1
            try:
                suspension = store.role_suspension(project, role)
                events = store.wake_events(project, role)
            except Exception:  # an unreadable role must not hide the others
                continue
            if suspension is not None:
                suspended.append(
                    {
                        "address": address,
                        "reason": suspension.reason,
                        "detail": suspension.detail,
                        "thread": suspension.thread,
                    }
                )
            woken_today += sum(
                1
                for event in events
                if event.event == "wake" and event.at.astimezone(UTC).date() == now.date()
            )
    return {
        "heartbeat": heartbeat,
        "heartbeat_age_seconds": age,
        "waking": waking,
        "in_flight": in_flight,
        "suspended": suspended,
        "woken_today": woken_today,
    }


class _RoleView:
    """Per-snapshot cache of who holds each role and whether its mail can wake."""

    def __init__(self, store: AgentMailStore, now: datetime) -> None:
        self.store = store
        self.now = now
        self._owners: dict[tuple[str, str], OwnerState] = {}
        self._checkouts: dict[str, Path] | None = None
        self._dispositions: dict[tuple[str, str], tuple[Disposition, str | None]] = {}
        self._wake_retries: dict[tuple[str, str], str] = {}

    def owner_state(self, project: str, role: str) -> OwnerState:
        key = (project, role)
        if key not in self._owners:
            try:
                self._owners[key] = owner_state_of(self.store.role_owner(project, role))
            except StoreError:
                # A claim that cannot be read is still a claim: never wake on it.
                self._owners[key] = OwnerState.UNVERIFIED
        return self._owners[key]

    def disposition(self, project: str, role: str) -> tuple[Disposition, str | None]:
        key = (project, role)
        if key not in self._dispositions:
            self._dispositions[key] = self._resolve_disposition(project, role)
        return self._dispositions[key]

    def _resolve_disposition(self, project: str, role: str) -> tuple[Disposition, str | None]:
        if self.owner_state(project, role) in {OwnerState.LIVE, OwnerState.UNVERIFIED}:
            return Disposition.OWNED, None
        try:
            template = load_template(
                self._checkout(project),
                role,
                project=project,
                config=self.store.config,
                unattended=True,
            )
        except TemplateError as error:
            return Disposition.MISCONFIGURED, str(error)
        except Exception as error:  # a broken checkout must never break status
            return Disposition.MISCONFIGURED, f"cannot load template: {error}"
        if template is None:
            return Disposition.DEAD_LETTER, None
        if not template.auto_launch:
            return Disposition.SUSPENDED, "automatic launch disabled by configuration"
        try:
            suspension = self.store.role_suspension(project, role)
            marker = self.store.wake_marker(project, role)
        except Exception as error:  # a broken spool must never break status
            return Disposition.MISCONFIGURED, " ".join(str(error).split())
        if suspension is not None:
            return Disposition.SUSPENDED, f"{suspension.reason}: {suspension.detail}"
        if marker is not None and self.now < marker.expires_at():
            return Disposition.WAKING, None
        try:
            limit = self.store.config.read().get("wake", {}).get("wakes_per_role_per_hour", 12)
            retry = wake_retry_at(self.store.wake_events(project, role), limit, self.now)
        except (StoreError, OSError, ValueError) as error:
            return Disposition.MISCONFIGURED, str(error)
        if retry is not None:
            self._wake_retries[(project, role)] = retry.isoformat()
            return (
                Disposition.DEFERRED,
                f"wake rate limit {limit}/hour; retry at {retry.isoformat()}",
            )
        return Disposition.WAKEABLE, None

    def annotate(self, status: MessageStatus) -> MessageStatus:
        role = status.processing_role or status.expected_role
        if role is None or status.state == AttentionState.UNROUTABLE.value:
            return status
        project = status.expected_project
        disposition: str | None = None
        reason: str | None = None
        if status.state == AttentionState.PENDING.value:
            resolved, reason = self.disposition(project, role)
            disposition = resolved.value
        return replace(
            status,
            owner_state=self.owner_state(project, role).value,
            disposition=disposition,
            disposition_reason=reason,
            wake_retry_at=self._wake_retries.get((project, role)),
        )

    def _checkout(self, project: str) -> Path | None:
        if self._checkouts is None:
            try:
                registered = ProjectRegistry(self.store).projects()
            except StoreError:
                registered = {}
            self._checkouts = {name: item.checkout for name, item in registered.items()}
        return self._checkouts.get(project)


class StatusEngine:
    def __init__(self, store: AgentMailStore, *, thresholds: Thresholds | None = None) -> None:
        self.store = store
        self.thresholds = thresholds or Thresholds()

    def snapshot(
        self,
        *,
        now: datetime | None = None,
        projects: set[str] | None = None,
        archived: bool = False,
    ) -> list[MessageStatus]:
        timestamp = (now or utc_now()).astimezone(UTC)
        self.store.invalidate_index()
        statuses: list[MessageStatus] = []
        roles = _RoleView(self.store, timestamp)
        for path, location in self.store.iter_message_paths(include_archive=archived):
            if (location.kind is QueueKind.ARCHIVE) != archived:
                continue
            if projects is not None and location.project not in projects:
                continue
            try:
                message = self.store.parse_message(path, location)
            except StoreError as error:
                failure = self._parse_failure(path, location, timestamp, error)
                if failure is not None:
                    statuses.append(failure)
                continue
            if archived or message.is_open:
                status = self._classify(message, timestamp)
                statuses.append(status if archived else roles.annotate(status))
        pending = {item.thread for item in statuses if item.state == "pending"}
        if pending:
            try:
                decisions = ThreadGuard(self.store).inspect(pending, now=timestamp)
            except (StoreError, OSError, ValueError) as error:
                statuses = [
                    replace(item, disposition="misconfigured", disposition_reason=str(error))
                    if item.state == "pending"
                    else item
                    for item in statuses
                ]
            else:
                statuses = [
                    replace(
                        item,
                        thread_guard=decisions[item.thread].payload(),
                        disposition=(
                            decisions[item.thread].state
                            if decisions[item.thread].state != "ready"
                            and item.disposition
                            in {None, "owned", "wakeable", "waking", "deferred"}
                            else item.disposition
                        ),
                        disposition_reason=(
                            decisions[item.thread].reason
                            if decisions[item.thread].state != "ready"
                            and item.disposition
                            in {None, "owned", "wakeable", "waking", "deferred"}
                            else item.disposition_reason
                        ),
                    )
                    if item.state == "pending"
                    else item
                    for item in statuses
                ]
        return sorted(statuses, key=lambda item: (item.project, item.path))

    def payload(
        self,
        *,
        now: datetime | None = None,
        projects: set[str] | None = None,
        archived: bool = False,
    ) -> dict[str, Any]:
        timestamp = (now or utc_now()).astimezone(UTC)
        messages = self.snapshot(now=timestamp, projects=projects, archived=archived)
        counts: dict[str, dict[str, int]] = {}
        for message in messages:
            project = counts.setdefault(message.project, self._empty_project_counts())
            if archived:
                project["archived"] = project.get("archived", 0) + 1
            else:
                project["outstanding"] += 1
                project[message.state.replace("-", "_")] += 1
            if message.age_bucket == "stale":
                project["stale"] += 1
            project["oldest_age_seconds"] = max(project["oldest_age_seconds"], message.age_seconds)
        project_names = self.store.projects()
        if projects is not None:
            project_names = [project for project in project_names if project in projects]
        return {
            "schema_version": 5,
            "generated_at": timestamp.isoformat().replace("+00:00", "Z"),
            "root": str(self.store.root),
            "projects": [
                {"project": project, **counts.get(project, self._empty_project_counts())}
                for project in project_names
            ],
            "roles": [
                asdict(role) for role in self.role_statuses(now=timestamp, projects=projects)
            ],
            "messages": [asdict(message) for message in messages],
            "waked": wake_status(self.store, now=timestamp, projects=projects),
            "processing": processing_status(self.store.root),
        }

    @staticmethod
    def _empty_project_counts() -> dict[str, int]:
        return {
            "outstanding": 0,
            "pending": 0,
            "processing": 0,
            "stuck_processing": 0,
            "unroutable": 0,
            "stale": 0,
            "oldest_age_seconds": 0,
        }

    def role_statuses(
        self, *, now: datetime | None = None, projects: set[str] | None = None
    ) -> list[RoleStatus]:
        timestamp = (now or utc_now()).astimezone(UTC)
        result: list[RoleStatus] = []
        for project in self.store.projects():
            if projects is not None and project not in projects:
                continue
            for role, owner in self.store.role_owners(project).items():
                reference = self._owner_reference(owner)
                result.append(
                    RoleStatus(
                        project=project,
                        role=role,
                        owner=str(owner.agent),
                        owner_age_seconds=max(0, int((timestamp - reference).total_seconds())),
                        state="owned",
                        owner_state=owner_state_of(owner).value,
                    )
                )
        return sorted(result, key=lambda item: (item.project, item.role))

    def next_deadline(
        self, *, now: datetime | None = None, projects: set[str] | None = None
    ) -> datetime | None:
        timestamp = (now or utc_now()).astimezone(UTC)
        deadlines: list[datetime] = []
        for path, location in self.store.iter_message_paths():
            if projects is not None and location.project not in projects:
                continue
            try:
                message = self.store.parse_message(path, location)
            except ParseError:
                try:
                    delivered_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
                except FileNotFoundError:
                    continue
                for delta in (self.thresholds.aging_after, self.thresholds.stale_after):
                    deadline = delivered_at + delta
                    if deadline > timestamp:
                        deadlines.append(deadline)
                continue
            if not message.is_open:
                continue
            for delta in (self.thresholds.aging_after, self.thresholds.stale_after):
                deadline = message.delivered_at + delta
                if deadline > timestamp:
                    deadlines.append(deadline)
            if message.location.kind is QueueKind.PROCESSING:
                claimed_at = message.claimed_at or message.delivered_at
                deadline = claimed_at + self.thresholds.stuck_processing_after
                if deadline > timestamp:
                    deadlines.append(deadline)
        return min(deadlines) if deadlines else None

    def _parse_failure(
        self,
        path: Path,
        location: QueueLocation,
        now: datetime,
        error: StoreError,
    ) -> MessageStatus | None:
        try:
            delivered_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        except FileNotFoundError:
            return None
        age_seconds = max(0, int((now - delivered_at).total_seconds()))
        age_bucket = (
            "stale"
            if age_seconds >= self.thresholds.stale_after.total_seconds()
            else "aging"
            if age_seconds >= self.thresholds.aging_after.total_seconds()
            else "fresh"
        )
        return MessageStatus(
            protocol=None,
            id=path.stem,
            project=location.project,
            thread="",
            type=None,
            feedback=None,
            needs_reply=None,
            sender_project="",
            sender_agent=None,
            sender_role=None,
            expected_project=location.project,
            expected_role=location.role,
            expected_agent=str(location.agent) if location.agent else None,
            current_role_owner=None,
            role_owner_changed=False,
            in_reply_to=None,
            age_seconds=age_seconds,
            age_bucket=age_bucket,
            processing_age_seconds=None,
            processing_role=location.role if location.kind is QueueKind.PROCESSING else None,
            claimed_by=None,
            queue=location.label(),
            state=AttentionState.UNROUTABLE.value,
            path=str(path.resolve()),
            routing_error=str(error),
        )

    def _classify(self, message: Message, now: datetime) -> MessageStatus:
        archived = message.location.kind is QueueKind.ARCHIVE
        expected_agent, routing_error, current_owner, owner_changed = (
            (message.to_agent, None, None, False) if archived else self._resolve(message)
        )
        raw_feedback = (message.raw or {}).get("feedback")
        age = now - message.delivered_at
        age_bucket = (
            "stale"
            if age >= self.thresholds.stale_after
            else "aging"
            if age >= self.thresholds.aging_after
            else "fresh"
        )
        processing_age_seconds: int | None = None
        if routing_error is not None:
            state = AttentionState.UNROUTABLE
        elif message.location.kind is QueueKind.PROCESSING:
            claimed_at = message.claimed_at or message.delivered_at
            processing_age = now - claimed_at
            processing_age_seconds = max(0, int(processing_age.total_seconds()))
            state = (
                AttentionState.STUCK_PROCESSING
                if processing_age >= self.thresholds.stuck_processing_after
                else AttentionState.PROCESSING
            )
        else:
            state = AttentionState.PENDING
        return MessageStatus(
            protocol=message.protocol,
            id=message.id,
            project=message.location.project,
            thread=message.thread,
            type=message.type,
            feedback=dict(raw_feedback) if isinstance(raw_feedback, dict) else None,
            needs_reply=message.needs_reply,
            sender_project=message.from_project,
            sender_agent=str(message.from_agent) if message.from_agent else None,
            sender_role=message.from_role,
            expected_project=message.to_project,
            expected_role=message.to_role,
            expected_agent=str(expected_agent) if expected_agent else None,
            current_role_owner=str(current_owner) if current_owner else None,
            role_owner_changed=owner_changed,
            in_reply_to=message.in_reply_to,
            age_seconds=max(0, int(age.total_seconds())),
            age_bucket=age_bucket,
            processing_age_seconds=processing_age_seconds,
            processing_role=(
                message.location.role if message.location.kind is QueueKind.PROCESSING else None
            ),
            claimed_by=str(message.claimed_by) if message.claimed_by else None,
            queue=message.location.label(),
            state=(message.status if message.status in {"done", "rejected"} else "archived")
            if archived
            else state.value,
            path=str(message.path),
            routing_error=routing_error,
        )

    def _resolve(self, message: Message) -> tuple[AgentId | None, str | None, AgentId | None, bool]:
        location_error = self._location_error(message)
        if message.routing_errors:
            return None, "; ".join(message.routing_errors), None, False
        if message.type == "reply":
            current_owner = self._current_role_owner(message)
            legacy = (
                message.protocol is None
                and message.from_agent is None
                and message.to_agent is None
                and message.to_role is None
                and message.in_reply_to is None
            )
            if legacy:
                return None, None, current_owner, False
            if message.in_reply_to is None:
                return None, "reply is missing in_reply_to", current_owner, False
            try:
                parent = self.store.find_message(message.in_reply_to)
            except StoreError:
                return (
                    None,
                    f"parent message not found: {message.in_reply_to}",
                    current_owner,
                    False,
                )
            if parent.from_agent is None:
                return None, "parent message has no exact from_agent", current_owner, False
            if message.to_project != parent.from_project:
                return (
                    None,
                    "reply project does not match parent's sender project",
                    current_owner,
                    False,
                )
            adopted_role = message.raw.get("adopted_by_role") if message.raw else None
            adopted_from = message.raw.get("adopted_from_agent") if message.raw else None
            if (
                message.protocol == 3
                and adopted_role == message.to_role
                and adopted_from == str(parent.from_agent)
                and message.to_agent is None
            ):
                if location_error is not None:
                    return None, location_error, current_owner, False
                return None, None, current_owner, False
            if parent.protocol == 3 and parent.from_role is not None:
                if message.to_role != parent.from_role or message.to_agent is not None:
                    return (
                        None,
                        "reply target does not match parent's from_role",
                        current_owner,
                        False,
                    )
                if location_error is not None:
                    return None, location_error, current_owner, False
                return None, None, current_owner, False
            if message.to_agent != parent.from_agent or (
                message.protocol == 3 and message.to_role is not None
            ):
                return (
                    parent.from_agent,
                    "reply target does not match parent's from_agent",
                    current_owner,
                    False,
                )
            if location_error is not None:
                return parent.from_agent, location_error, current_owner, False
            owner_changed = (
                message.protocol != 3
                and message.to_role is not None
                and current_owner != message.to_agent
            )
            return parent.from_agent, None, current_owner, owner_changed
        if location_error is not None:
            return None, location_error, None, False
        if message.location.kind is QueueKind.PROCESSING and message.location.role is not None:
            return None, None, self._current_role_owner(message), False
        if message.to_role is not None:
            try:
                owner = self.store.role_owner(message.to_project, message.to_role)
            except StoreError as error:
                return message.to_agent, str(error), None, False
            current = owner.agent if owner is not None else None
            if message.protocol == 3:
                return None, None, current, False
            if message.to_agent is not None:
                return message.to_agent, None, current, current != message.to_agent
            return current, None, current, False
        return message.to_agent, None, None, False

    @staticmethod
    def _location_error(message: Message) -> str | None:
        location = message.location
        if message.to_project != location.project:
            return (
                f"message target project {message.to_project!r} does not match "
                f"queue project {location.project!r}"
            )
        if message.status in {"done", "rejected"}:
            return f"terminal status {message.status!r} is outside an archive queue"
        if location.kind is QueueKind.SHARED:
            if message.to_agent is not None or message.to_role is not None:
                return "routed message is stored in the shared queue"
        elif location.kind is QueueKind.ROLE:
            if message.to_role != location.role or message.to_agent is not None:
                return "message routing does not match its role queue"
        elif location.kind is QueueKind.AGENT:
            if message.to_agent != location.agent:
                return "message target agent does not match its direct queue"
        elif location.kind is QueueKind.PROCESSING:
            if location.role is not None:
                if message.claimed_role != location.role:
                    return "claimed_role does not match the role processing queue"
                if message.to_agent is not None:
                    return "role processing mail cannot target an exact agent"
                if message.protocol == 3 and message.claimed_by is None:
                    return "protocol 3 role processing mail is missing claimed_by"
            else:
                if message.to_agent is not None and message.to_agent != location.agent:
                    return "message target agent does not match its processing queue"
                if message.claimed_role is not None:
                    return "agent processing mail cannot declare claimed_role"
                if message.claimed_by is not None and message.claimed_by != location.agent:
                    return "claimed_by does not match the processing queue owner"
        return None

    def _current_role_owner(self, message: Message) -> AgentId | None:
        role = message.location.role or message.to_role
        if role is None:
            return None
        try:
            owner = self.store.role_owner(message.to_project, role)
        except StoreError:
            return None
        return owner.agent if owner is not None else None

    @staticmethod
    def _owner_reference(owner: RoleOwner) -> datetime:
        assigned = owner.assigned_at or owner.source_mtime
        if assigned is None:
            raise ParseError(f"role owner has no timestamp: {owner.project}#{owner.role}")
        return assigned
