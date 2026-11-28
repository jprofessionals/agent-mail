from __future__ import annotations

import errno
import json
import select
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

try:
    from inotify_simple import INotify, flags
except ImportError:  # inotify is an optional Linux acceleration, never an import requirement
    INotify = None
    flags = None

from agent_mail.processing import CONTROL_FILE
from agent_mail.status import StatusEngine
from agent_mail.store import StoreError

WATCH_MASK = (
    flags.CREATE | flags.MOVED_TO | flags.CLOSE_WRITE | flags.MOVED_FROM | flags.DELETE
    if flags is not None
    else 0
)


class InotifyWatcher:
    inotify: Any
    _root_watch: int

    def __init__(self, engine: StatusEngine) -> None:
        self.engine = engine
        if INotify is None or sys.platform != "linux":
            raise OSError(errno.ENOSYS, "inotify is unavailable; use polling")
        try:
            self.inotify = INotify(nonblocking=True)
        except (AttributeError, NotImplementedError) as error:
            raise OSError(errno.ENOSYS, "inotify is unavailable; use polling") from error
        try:
            self._root_watch = self.inotify.add_watch(engine.store.root, WATCH_MASK)
            self._watched: set[str] = set()
            self.refresh_directories()
        except BaseException:
            self.inotify.close()
            raise

    def refresh_directories(self) -> None:
        for directory in self.engine.store.canonical_watch_directories():
            key = str(directory)
            if key not in self._watched:
                self.inotify.add_watch(key, WATCH_MASK)
                self._watched.add(key)

    def wait(self, timeout_seconds: float | None) -> bool:
        deadline = None if timeout_seconds is None else time.monotonic() + max(0.0, timeout_seconds)
        while True:
            timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([self.inotify.fd], [], [], timeout)
            if not ready:
                return False
            relevant = False
            for event in self.inotify.read(timeout=0):
                if (
                    event.wd == self._root_watch
                    and event.name.startswith(".")
                    and event.name != CONTROL_FILE
                ):
                    continue
                if event.name and not event.name.endswith(".tmp"):
                    relevant = True
            if relevant:
                self.engine.store.invalidate_index()
                self.refresh_directories()
                return True
            # An ignored heartbeat must not end the wait and trigger another
            # daemon pass, which would write the next heartbeat immediately.
            if deadline is not None and time.monotonic() >= deadline:
                return False

    def close(self) -> None:
        self.inotify.close()


class QueueMonitor:
    """Read-only foreground monitor. It owns no durable or runtime state."""

    def __init__(
        self,
        engine: StatusEngine,
        watcher: InotifyWatcher | PollingWatcher,
        *,
        projects: set[str],
        rescan_interval: timedelta = timedelta(seconds=5),
        clock: Any = None,
    ) -> None:
        if not projects:
            raise ValueError("listen requires at least one project")
        self.engine = engine
        self.watcher = watcher
        self.projects = projects
        self.rescan_interval = rescan_interval
        self.clock = clock or (lambda: datetime.now(UTC))

    def events(self) -> Iterator[dict[str, Any]]:
        previous: str | None = None
        while True:
            now = self.clock()
            payload = self.engine.payload(now=now, projects=self.projects)
            signature = self._signature(payload)
            if signature != previous:
                yield {"event": "queue-state", "status": payload}
                previous = signature
            deadline = self.engine.next_deadline(now=now, projects=self.projects)
            timeout = None if deadline is None else (deadline - now).total_seconds()
            rescan_due = self.rescan_interval.total_seconds()
            timeout = rescan_due if timeout is None else min(timeout, rescan_due)
            try:
                self.watcher.refresh_directories()
                self.watcher.wait(timeout)
            except (OSError, StoreError):
                self.watcher.close()
                self.watcher = PollingWatcher(self.engine)

    @staticmethod
    def _signature(payload: dict[str, Any]) -> str:
        messages = [
            {
                key: value
                for key, value in message.items()
                if key not in {"age_seconds", "processing_age_seconds"}
            }
            for message in payload["messages"]
        ]
        roles = [
            {key: value for key, value in role.items() if key != "owner_age_seconds"}
            for role in payload["roles"]
        ]
        return json.dumps({"messages": messages, "roles": roles}, sort_keys=True)


class PollingWatcher:
    """Portable local sleeping scans; never dispatches model turns itself."""

    def __init__(self, engine: StatusEngine) -> None:
        self.engine = engine

    def refresh_directories(self) -> None:
        pass

    def wait(self, timeout_seconds: float | None) -> bool:
        time.sleep(5.0 if timeout_seconds is None else max(0.0, timeout_seconds))
        self.engine.store.invalidate_index()
        return False

    def close(self) -> None:
        pass


def polling_or_inotify(engine: StatusEngine) -> InotifyWatcher | PollingWatcher:
    try:
        return InotifyWatcher(engine)
    except (OSError, StoreError):
        return PollingWatcher(engine)
