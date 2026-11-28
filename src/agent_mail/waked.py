"""The wake daemon: reap, snapshot, decide, act, stamp a heartbeat.

Its only writes are wake markers, suspensions and the wake log (through
MailOperations), thread guard records, claim reaping, and its heartbeat file.
It never changes message contents.
A dry run writes none of them: it plans and asks the launcher what it would run.
"""

from __future__ import annotations

import fcntl
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from itertools import zip_longest
from pathlib import Path
from typing import Any, Protocol

import yaml

from agent_mail import __version__
from agent_mail.config import ConfigError
from agent_mail.launcher import LaunchResult
from agent_mail.models import utc_now
from agent_mail.processing import ProcessingPaused, processing_guard, processing_status
from agent_mail.services import MailOperations, OperationError
from agent_mail.status import HEARTBEAT, StatusEngine
from agent_mail.store import StoreError
from agent_mail.thread_guard import ThreadGuard
from agent_mail.wake import WakeConfig, WakeRequest, plan_wakes
from agent_mail.watcher import InotifyWatcher

__all__ = [
    "HEARTBEAT",
    "LOCK_FILE",
    "DaemonLockError",
    "Launcher",
    "PassReport",
    "WakeDaemon",
    "instance_lock",
]

FALLBACK_INTERVAL_SECONDS = 5.0
LOCK_FILE = ".agent-mail-waked.lock"


class DaemonLockError(RuntimeError):
    pass


@contextmanager
def instance_lock(root: Path) -> Iterator[None]:
    """Hold <spool>/.agent-mail-waked.lock for the duration: one daemon per spool.

    Two daemons would each fill the concurrency cap and overwrite each other's
    heartbeat. The kernel drops the lock when the process dies.
    """
    path = root / LOCK_FILE
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DaemonLockError(
                f"another agent-mail waked is already running on this spool (lock {path})"
            ) from None
        os.ftruncate(descriptor, 0)
        os.write(descriptor, f"{os.getpid()}\n".encode())
        yield
    finally:
        os.close(descriptor)


class Launcher(Protocol):
    def launch(self, request: WakeRequest) -> LaunchResult: ...


@dataclass(frozen=True)
class PassReport:
    reaped: tuple[str, ...] = ()
    woken: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    suspended: tuple[str, ...] = ()
    expired: tuple[str, ...] = ()
    deferred: int = 0
    outputs: tuple[str, ...] = ()
    # "project#role: reason" for a wake refused since the snapshot (expected).
    skipped: tuple[str, ...] = ()
    # "project#role: what: error" for state the pass could not read or write.
    errors: tuple[str, ...] = ()
    # The reason for each entry of suspended, in the same order.
    suspension_reasons: tuple[str, ...] = ()
    # The roles holding concurrency slots, named when roles were deferred.
    holders: tuple[str, ...] = ()
    dry_run: bool = False
    paused: bool = False
    rate_limits: tuple[dict[str, Any], ...] = ()

    def lines(self) -> list[str]:
        would = self.dry_run
        lines = [f"reaped {address}" for address in self.reaped]
        if self.paused:
            lines.append("Agent Mail processing is paused")
        lines.extend(f"{'would wake' if would else 'woke'} {a}" for a in self.woken)
        lines.extend(f"spawn failed {address}" for address in self.failed)
        for address, reason in zip_longest(self.suspended, self.suspension_reasons):
            if address is None:
                break
            label = "would suspend" if would else "suspended"
            lines.append(f"{label} {address}" + (f" ({reason})" if reason else ""))
        label = "would expire marker" if would else "marker expired"
        lines.extend(f"{label} {address}" for address in self.expired)
        lines.extend(f"skipped {entry}" for entry in self.skipped)
        if self.deferred:
            held = f" (slots held by {', '.join(self.holders)})" if self.holders else ""
            lines.append(f"deferred {self.deferred} role(s) at the concurrency cap{held}")
        lines.extend(f"error {entry}" for entry in self.errors)
        lines.extend(line for output in self.outputs for line in output.splitlines())
        return lines


class WakeDaemon:
    def __init__(
        self,
        engine: StatusEngine,
        operations: MailOperations,
        launcher: Launcher,
        config: WakeConfig,
        *,
        clock: Callable[[], datetime] = utc_now,
        new_token: Callable[[], str] | None = None,
        interval_seconds: float = 5.0,
        dry_run: bool = False,
        reload: Callable[[], None] | None = None,
    ) -> None:
        self.engine = engine
        self.operations = operations
        self.launcher = launcher
        self.config = config
        self.clock = clock
        self.new_token = new_token
        self.interval_seconds = interval_seconds
        self.dry_run = dry_run
        self.reload = reload
        self.started_at = clock()

    def run_pass(self) -> PassReport:
        try:
            with self.engine.store.config.snapshot():
                if self.reload is not None:
                    self.reload()
                return self._run_configured_pass()
        except ConfigError as error:
            report = PassReport(errors=(f"configuration reload: {error}",), dry_run=self.dry_run)
            if not self.dry_run:
                self._stamp(self.clock(), report)
            return report

    def _run_configured_pass(self) -> PassReport:
        try:
            with processing_guard(self.engine.store.root) if not self.dry_run else nullcontext():
                if processing_status(self.engine.store.root)["paused"]:
                    raise ProcessingPaused("Agent Mail processing is paused")
                return self._run_pass()
        except ProcessingPaused:
            state = processing_status(self.engine.store.root)
            report = PassReport(
                paused=True,
                dry_run=self.dry_run,
                errors=(state["reason"],) if state.get("reason") else (),
            )
            if not self.dry_run:
                self._stamp(self.clock(), report)
            return report

    def _run_pass(self) -> PassReport:
        dry_run = self.dry_run
        errors: list[str] = []
        now = self.clock()
        projects = set(self.config.projects) if self.config.projects is not None else None

        def reap_failed(project: str, role: str | None, error: Exception) -> None:
            address = project if role is None else f"{project}#{role}"
            errors.append(f"{address}: reap: {error}")

        reaped = (
            []
            if dry_run
            else self.operations.reap_dead_owners(projects, now=now, on_error=reap_failed)
        )
        snapshot = self.engine.snapshot(now=now, projects=projects)
        if not dry_run:
            try:
                ThreadGuard(self.engine.store, self.config.guard_policy()).inspect(
                    {item.thread for item in snapshot if item.state == "pending"},
                    now=now,
                    persist=True,
                )
            except (StoreError, OSError, ValueError) as error:
                errors.append(f"thread guard: {error}")
        options: dict[str, Any] = {} if self.new_token is None else {"new_token": self.new_token}
        plan = plan_wakes(self.engine.store, snapshot, self.config, now, **options)
        # Unreadable state is an error of this pass, not the concurrency cap.
        errors.extend(
            f"{candidate.project}#{candidate.role}: not woken: {reason}"
            for candidate, reason in plan.unreadable
        )

        expired: list[str] = []
        for marker in plan.expired_markers:
            address = f"{marker.project}#{marker.role}"
            if dry_run:
                expired.append(address)
                continue
            try:
                ended = self.operations.wake_end(
                    marker.project,
                    marker.role,
                    spawn_token=marker.spawn_token,
                    event="marker-expired",
                    now=now,
                )
            except (StoreError, OSError) as error:
                errors.append(f"{address}: wake_end: {error}")
                continue
            if ended:  # False: a newer wake replaced the marker since the plan
                expired.append(address)

        suspended: list[str] = []
        reasons: list[str] = []
        for suspension in plan.suspensions:
            address = f"{suspension.project}#{suspension.role}"
            if not dry_run:
                try:
                    self.operations.role_suspend(
                        suspension.project,
                        suspension.role,
                        reason=suspension.reason,
                        detail=suspension.detail,
                        thread=suspension.thread,
                        now=now,
                    )
                except (StoreError, OSError) as error:
                    errors.append(f"{address}: suspend: {error}")
                    continue
            suspended.append(address)
            reasons.append(suspension.reason)

        woken: list[str] = []
        failed: list[str] = []
        skipped: list[str] = []
        outputs: list[str] = []
        for request in plan.wakes:
            outputs.append(
                f"launch policy: {request.project}#{request.role} "
                f"tool={request.template.tool} model={request.template.model} "
                f"effort={request.template.effort} context={request.template.context} "
                f"trigger={request.trigger} routing={request.template.routing_reason} "
                f"declared_environment={','.join(request.template.environment) or '(none)'}"
            )
            address = f"{request.project}#{request.role}"
            if not dry_run:
                try:
                    self.operations.wake_begin(
                        request.project,
                        request.role,
                        spawn_token=request.spawn_token,
                        trigger=request.trigger,
                        ttl_seconds=self.config.in_flight_ttl_seconds,
                        now=self.clock(),
                    )
                except OperationError as error:
                    # Expected: claimed, suspended or woken since the snapshot.
                    skipped.append(f"{address}: {error}")
                    continue
                except (StoreError, OSError) as error:
                    errors.append(f"{address}: wake_begin: {error}")
                    continue
            result = self.launcher.launch(request)
            if not dry_run:
                # The marker stays until the session claims the role or the TTL
                # runs out: a failed spawn retries after the TTL, and repeated
                # failures trip the hourly cap.
                event = "spawned" if result.ok else "spawn-failed"
                try:
                    self.operations.record_wake_event(
                        request.project,
                        request.role,
                        event=event,
                        spawn_token=request.spawn_token,
                        detail=(
                            f"tool={request.template.tool} context={request.template.context} "
                            f"trigger={request.trigger} routing={request.template.routing_reason} "
                            "declared_environment="
                            f"{','.join(request.template.environment) or '(none)'}; "
                            f"{result.output[-350:]}"
                        ),
                        now=self.clock(),
                    )
                except (StoreError, OSError) as error:
                    errors.append(f"{address}: record {event}: {error}")
            (woken if result.ok else failed).append(address)
            if result.output:
                outputs.append(result.output)

        report = PassReport(
            reaped=tuple(f"{r.project}#{r.role}" for r in reaped),
            woken=tuple(woken),
            failed=tuple(failed),
            suspended=tuple(suspended),
            expired=tuple(expired),
            deferred=len(plan.deferred),
            outputs=tuple(outputs),
            skipped=tuple(skipped),
            errors=tuple(errors),
            suspension_reasons=tuple(reasons),
            holders=plan.holders,
            dry_run=dry_run,
            rate_limits=tuple(asdict(item) for item in plan.rate_limited),
        )
        if dry_run:
            return report
        try:
            self._stamp(self.clock(), report)
        except (OSError, yaml.YAMLError) as error:
            # Report it with the pass rather than lose the lines of what it did.
            report = replace(report, errors=(*report.errors, f"heartbeat: {error}"))
        return report

    def run_forever(self, *, stop: Callable[[], bool] = lambda: False) -> None:
        """Pass until stop() is true. Raises DaemonLockError if another daemon runs."""
        with instance_lock(self.engine.store.root):
            self._loop(stop)

    def _loop(self, stop: Callable[[], bool]) -> None:
        has_display = os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")
        # getattr: test launchers and other Launcher implementations need no display.
        needs_display = getattr(self.launcher, "needs_display", False)
        if not self.dry_run and needs_display and not has_display:
            # Konsole inherits this environment; without a display every spawn
            # "succeeds" (exit 0) and nothing appears.
            _warn(
                "warning: neither WAYLAND_DISPLAY nor DISPLAY is set; "
                "woken sessions will not appear"
            )
        watcher = self._open_watcher()
        try:
            while not stop():
                try:
                    report = self.run_pass()
                except Exception as error:  # a wedged pass must not kill the loop
                    _warn(f"pass failed: {error}")
                else:
                    for line in report.lines():
                        print(line, flush=True)
                self._wait(watcher)
        finally:
            if watcher is not None:
                try:
                    watcher.close()
                except OSError as error:
                    _warn(f"closing the watcher failed: {error}")

    def _open_watcher(self) -> InotifyWatcher | None:
        try:
            return InotifyWatcher(self.engine)
        except (OSError, StoreError) as error:
            if sys.platform == "linux":
                _warn(f"inotify unavailable ({error}); polling every {self.interval_seconds}s")
            return None

    def _wait(self, watcher: InotifyWatcher | None) -> None:
        if watcher is not None:
            try:
                watcher.refresh_directories()
                # inotify wakes us instantly; the timeout is the rescan safety net.
                watcher.wait(self.interval_seconds)
                return
            except (OSError, StoreError, ValueError, OverflowError) as error:
                _warn(f"watch failed: {error}")
        try:
            time.sleep(self.interval_seconds)
        except (OSError, ValueError, OverflowError) as error:
            # A bad interval must not end the loop, nor turn it into a busy loop.
            _warn(f"sleep failed ({error}); waiting {FALLBACK_INTERVAL_SECONDS}s")
            time.sleep(FALLBACK_INTERVAL_SECONDS)

    def _stamp(self, now: datetime, report: PassReport) -> None:
        path = self.engine.store.root / HEARTBEAT
        data = {
            "schema": 1,
            "version": __version__,
            "pid": os.getpid(),
            "started_at": _iso(self.started_at),
            "last_pass_at": _iso(now),
            "interval_seconds": self.interval_seconds,
            "max_concurrent_wakes": self.config.max_concurrent_wakes,
            "dry_run": self.dry_run,
            "paused": report.paused,
            "last_pass": {
                "reaped": len(report.reaped),
                "woken": len(report.woken),
                "failed": len(report.failed),
                "suspended": len(report.suspended),
                "deferred": report.deferred,
                "errors": len(report.errors),
                "rate_limits": list(report.rate_limits),
            },
        }
        temporary = path.with_suffix(".yaml.tmp")
        try:
            temporary.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _warn(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")
