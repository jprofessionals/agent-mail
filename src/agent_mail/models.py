from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

FeedbackKind = Literal["bug", "friction", "suggestion"]
FeedbackImpact = Literal[
    "confusion",
    "delay",
    "meaning-loss",
    "message-loss",
    "work-loss",
]
FeedbackSurface = Literal["mcp", "cli", "skill", "hook", "tui", "protocol", "integration"]

FEEDBACK_KINDS = ("bug", "friction", "suggestion")
FEEDBACK_IMPACTS = ("confusion", "delay", "meaning-loss", "message-loss", "work-loss")
FEEDBACK_SURFACES = ("mcp", "cli", "skill", "hook", "tui", "protocol", "integration")

REUSABLE_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

AGENT_ID_RE = re.compile(r"^(?P<kind>[a-z][a-z0-9-]*)/(?P<native>[^/\s]+)$")
# A wake's spawn token travels in a model-read charter and back through MCP.
SPAWN_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


class AgentIdError(ValueError):
    pass


@dataclass(frozen=True, order=True)
class AgentId:
    kind: str
    native_id: str

    @classmethod
    def parse(cls, value: str) -> AgentId:
        match = AGENT_ID_RE.fullmatch(value)
        if match is None:
            raise AgentIdError(f"invalid agent identity: {value!r}")
        return cls(match.group("kind"), match.group("native"))

    def __str__(self) -> str:
        return f"{self.kind}/{self.native_id}"

    def display(self, alias: str | None = None) -> str:
        prefix = f"{self.kind}:{alias}" if alias else self.kind
        return f"{prefix}#{self.native_id[:8]}"


class QueueKind(StrEnum):
    SHARED = "shared"
    ROLE = "role"
    AGENT = "agent"
    PROCESSING = "processing"
    ARCHIVE = "archive"


class AttentionState(StrEnum):
    PENDING = "pending"
    UNROUTABLE = "unroutable"
    PROCESSING = "processing"
    STUCK_PROCESSING = "stuck-processing"


class OwnerState(StrEnum):
    NONE = "none"
    LIVE = "live"
    UNVERIFIED = "unverified"
    DEAD = "dead"


class Disposition(StrEnum):
    OWNED = "owned"
    WAKEABLE = "wakeable"
    DEAD_LETTER = "dead-letter"
    MISCONFIGURED = "misconfigured"
    WAKING = "waking"
    SUSPENDED = "suspended"
    DEFERRED = "deferred"
    HELD = "held"


@dataclass(frozen=True)
class QueueLocation:
    project: str
    kind: QueueKind
    path: Path
    role: str | None = None
    agent: AgentId | None = None

    def label(self) -> str:
        if self.kind is QueueKind.ROLE:
            return f"role:{self.role}"
        if self.kind is QueueKind.PROCESSING and self.role is not None:
            return f"processing:role:{self.role}"
        if self.kind is QueueKind.ARCHIVE and self.role is not None:
            return f"archive:role:{self.role}"
        if self.agent is not None:
            return f"{self.kind}:{self.agent}"
        return self.kind.value


@dataclass(frozen=True)
class Message:
    protocol: int | None
    id: str
    thread: str
    from_project: str
    to_project: str
    type: str
    status: str
    needs_reply: bool
    path: Path
    location: QueueLocation
    delivered_at: datetime
    in_reply_to: str | None = None
    from_agent: AgentId | None = None
    from_agent_name: str | None = None
    from_role: str | None = None
    to_agent: AgentId | None = None
    to_role: str | None = None
    claimed_by: AgentId | None = None
    claimed_role: str | None = None
    claimed_from: str | None = None
    claimed_at: datetime | None = None
    routing_errors: tuple[str, ...] = ()
    raw: dict[str, Any] | None = None

    @property
    def is_open(self) -> bool:
        return self.location.kind is not QueueKind.ARCHIVE


@dataclass(frozen=True)
class RoleOwner:
    project: str
    role: str
    agent: AgentId
    display_name: str | None = None
    assigned_at: datetime | None = None
    source_mtime: datetime | None = None
    pid: int | None = None
    pid_start: int | None = None
    pid_ns: int | None = None
    boot_id: str | None = None
    spawn_token: str | None = None


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class WakeMarker:
    project: str
    role: str
    spawn_token: str
    created_at: datetime
    ttl_seconds: int
    trigger: str

    def expires_at(self) -> datetime:
        return self.created_at + timedelta(seconds=self.ttl_seconds)


@dataclass(frozen=True)
class RoleSuspension:
    project: str
    role: str
    reason: str
    detail: str
    suspended_at: datetime
    thread: str | None = None


@dataclass(frozen=True)
class WakeEvent:
    event: str
    at: datetime
    spawn_token: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class ReapedRole:
    project: str
    role: str
    agent: AgentId
    pid: int | None
    released_at: datetime
    requeued: tuple[str, ...]
    reason: str = "owner-died"
    pid_start: int | None = None
    pid_ns: int | None = None
    boot_id: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "event": "role-released",
            "reason": self.reason,
            "project": self.project,
            "role": self.role,
            "address": f"{self.project}#{self.role}",
            "agent_id": str(self.agent),
            "pid": self.pid,
            "pid_start": self.pid_start,
            "pid_ns": self.pid_ns,
            "boot_id": self.boot_id,
            "released_at": self.released_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "requeued": list(self.requeued),
        }
