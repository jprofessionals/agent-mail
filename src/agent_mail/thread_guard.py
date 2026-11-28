"""Shared thread eligibility. Mail stays queued; only new processing is deferred.

Counts come from the spool, including archives and other projects. Incidents and
operator resets are atomic, flock-protected records, independent of daemon life.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent_mail.models import WakeEvent, utc_now
from agent_mail.store import AgentMailStore, StoreError

logger = logging.getLogger(__name__)


def wake_retry_at(events: list[WakeEvent], limit: int, now: datetime) -> datetime | None:
    resumed = max((event.at for event in events if event.event == "resumed"), default=None)
    recent = sorted(
        event.at
        for event in events
        if event.event == "wake"
        and now - timedelta(hours=1) < event.at <= now
        and (resumed is None or event.at > resumed)
    )
    return recent[-limit] + timedelta(hours=1) if len(recent) >= limit else None


@dataclass(frozen=True)
class GuardPolicy:
    limit: int = 20
    window_seconds: int = 1800
    burst_limit: int = 3
    burst_window_seconds: int = 86400

    @classmethod
    def configured(cls, store: AgentMailStore) -> GuardPolicy:
        options = store.config.read().get("wake", {})
        return cls(
            options.get("exchanges_per_thread", 20),
            options.get("thread_window_seconds", 1800),
            options.get("thread_burst_limit", 3),
            options.get("thread_burst_window_seconds", 86400),
        )


@dataclass(frozen=True)
class GuardDecision:
    state: str
    count: int
    limit: int
    window_seconds: int
    retry_at: str | None
    incident_count: int
    reason: str | None

    def payload(self) -> dict[str, Any]:
        return asdict(self)


class ThreadGuard:
    def __init__(self, store: AgentMailStore, policy: GuardPolicy | None = None) -> None:
        self.store = store
        self.policy = policy or GuardPolicy.configured(store)
        self.directory = store.root / ".agent-mail-thread-guards"
        if self.directory.is_symlink():
            raise StoreError("thread guard directory cannot be a symlink")

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.directory.mkdir(mode=0o700, exist_ok=True)
        # Read-only descriptors avoid spurious IN_CLOSE_WRITE watcher events.
        descriptor = os.open(self.directory / ".lock", os.O_RDONLY | os.O_CREAT, 0o600)
        with os.fdopen(descriptor) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def inspect(
        self, threads: set[str], *, now: datetime | None = None, persist: bool = False
    ) -> dict[str, GuardDecision]:
        timestamp = (now or utc_now()).astimezone(UTC)
        if not threads:
            return {}
        if persist:
            with self.locked():
                return self._inspect(threads, timestamp, persist=True)
        return self._inspect(threads, timestamp, persist=False)

    def _inspect(
        self, threads: set[str], now: datetime, *, persist: bool
    ) -> dict[str, GuardDecision]:
        try:
            times = self.store.thread_delivery_times(threads)
        except OSError as error:
            raise StoreError(f"thread scan incomplete: {error}") from error
        results = {}
        for thread in sorted(threads):
            try:
                state = self._read(thread)
            except StoreError as error:
                results[thread] = GuardDecision(
                    "held", 0, self.policy.limit, self.policy.window_seconds, None, 0, str(error)
                )
                continue
            original = dict(state)
            resumed = self._time(state["resumed_at"]) if state["resumed_at"] else None
            recent = sorted(
                at
                for at in times[thread].values()
                if now - timedelta(seconds=self.policy.window_seconds) < at <= now
                and (resumed is None or at > resumed)
            )
            incidents = [self._time(at) for at in state["incidents"]]
            retry = self._time(state["retry_at"]) if state["retry_at"] else None
            held = state["held"]
            new_incident = False
            if not held:
                incidents = [
                    at
                    for at in incidents
                    if at > now - timedelta(seconds=self.policy.burst_window_seconds)
                ]
                if len(recent) >= self.policy.limit:
                    if retry is None or now >= retry:
                        incidents.append(now)
                        new_incident = True
                    retry = recent[-self.policy.limit] + timedelta(
                        seconds=self.policy.window_seconds
                    )
                    held = len(incidents) >= self.policy.burst_limit
                else:
                    retry = None
            disposition = "held" if held else "deferred" if retry is not None else "ready"
            reason = (
                "repeated thread bursts; operator review required (agent-mail thread resume)"
                if held
                else f"{len(recent)} messages in {self.policy.window_seconds}s "
                f"(limit {self.policy.limit}); queued until {retry.isoformat()}"
                if retry is not None
                else None
            )
            results[thread] = GuardDecision(
                disposition,
                len(recent),
                self.policy.limit,
                self.policy.window_seconds,
                retry.isoformat() if retry is not None and not held else None,
                len(incidents),
                reason,
            )
            state.update(
                incidents=[at.isoformat() for at in incidents],
                retry_at=retry.isoformat() if retry is not None else None,
                held=held,
            )
            if persist and state != original:
                self._write(thread, state)
                if new_incident:
                    logger.warning("thread %s %s: %s", thread, disposition, reason)
        return results

    def resume(self, thread: str, *, now: datetime | None = None) -> None:
        """Operator-only budget reset; never exposed as an agent MCP tool."""
        with self.locked():
            self._write(
                thread,
                {
                    "schema": 1,
                    "thread": thread,
                    "incidents": [],
                    "retry_at": None,
                    "held": False,
                    "resumed_at": (now or utc_now()).astimezone(UTC).isoformat(),
                },
            )

    def _path(self, thread: str) -> Path:
        return self.directory / (hashlib.sha256(thread.encode()).hexdigest() + ".json")

    @staticmethod
    def _time(value: str) -> datetime:
        at = datetime.fromisoformat(value)
        if at.tzinfo is None:
            raise ValueError("guard timestamps must have a timezone")
        return at.astimezone(UTC)

    def _read(self, thread: str) -> dict[str, Any]:
        try:
            state = json.loads(self._path(thread).read_text(encoding="utf-8"))
            if (
                not isinstance(state, dict)
                or state.get("schema") != 1
                or state.get("thread") != thread
                or not isinstance(state.get("held"), bool)
                or not isinstance(state.get("incidents"), list)
                or any(not isinstance(at, str) for at in state["incidents"])
            ):
                raise ValueError("invalid guard record")
            for at in [*state["incidents"], state["retry_at"], state["resumed_at"]]:
                if at is not None:
                    self._time(at)
            return state
        except FileNotFoundError:
            return {
                "schema": 1,
                "thread": thread,
                "incidents": [],
                "retry_at": None,
                "held": False,
                "resumed_at": None,
            }
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise StoreError(f"thread guard unreadable for {thread}: {error}") from error

    def _write(self, thread: str, state: dict[str, Any]) -> None:
        descriptor, filename = tempfile.mkstemp(dir=self.directory, prefix=".tmp-")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump(state, output, sort_keys=True)
                output.flush()
                os.fsync(output.fileno())
            os.replace(filename, self._path(thread))
        finally:
            Path(filename).unlink(missing_ok=True)


def delivery_status(store: AgentMailStore, thread: str) -> dict[str, Any]:
    """A delivery receipt never implies processing, and never retries a send."""
    try:
        result = ThreadGuard(store).inspect({thread})[thread].payload()
        if result["state"] == "ready":
            result["state"] = "queued"
        return result
    except (StoreError, OSError, ValueError) as error:
        return {"state": "deferred", "retry_at": None, "reason": str(error)}
