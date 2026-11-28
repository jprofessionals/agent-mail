"""Owner liveness by pid, process start time, pid namespace and boot.

A pid alone does not identify a process: on a machine launching agents all day,
a recycled pid would resurrect a dead claim. The start time in field 22 of
/proc/<pid>/stat pins the pid to one process lifetime.

A pid also only means something inside one pid namespace on one boot. A reader
in another namespace, on another host or boot, or behind hidepid would see a
live owner as missing, so a pin is judged only by a reader that shares its
namespace and boot, and a missing /proc entry is confirmed with the kernel
before the owner counts as dead.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import cast

import psutil

from agent_mail.models import RoleOwner

PROC = Path("/proc")
START_TIME_FIELD = 22
NOT_RUNNING_STATES = frozenset({"Z", "X"})
BOOT_ID = Path("sys") / "kernel" / "random" / "boot_id"


class Liveness(StrEnum):
    ALIVE = "alive"
    DEAD = "dead"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class OwnerProcess:
    pid: int
    pid_start: int
    pid_ns: int
    boot_id: str


def pin_matches(owner: RoleOwner, process: OwnerProcess) -> bool:
    """Whether a role's recorded pin names exactly this process."""
    return (owner.pid, owner.pid_start, owner.pid_ns, owner.boot_id) == (
        process.pid,
        process.pid_start,
        process.pid_ns,
        process.boot_id,
    )


def _process_stat(pid: int, *, proc: Path) -> tuple[str, int] | None:
    """Return (state, start time), or None when /proc has no entry for pid."""
    stat = proc / str(pid) / "stat"
    try:
        text = stat.read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None
    try:
        # comm (field 2) is parenthesised and may itself contain spaces or ')'.
        fields = text[text.rindex(")") + 2 :].split()
        return fields[0], int(fields[START_TIME_FIELD - 3])
    except (ValueError, IndexError) as error:
        raise ValueError(f"malformed {stat}") from error


def process_start_ticks(pid: int, *, proc: Path = PROC) -> int | None:
    """Return a running process's start time, or None when it is not running.

    Raises OSError or ValueError when the answer cannot be read, so callers can
    tell "gone" apart from "cannot tell".
    """
    stat = _process_stat(pid, proc=proc)
    if stat is None or stat[0] in NOT_RUNNING_STATES:
        return None
    return stat[1]


def pid_namespace(process: str, *, proc: Path = PROC) -> int:
    """Inode of a process's pid namespace; process is a pid or "self"."""
    return os.stat(proc / process / "ns" / "pid").st_ino


def boot_id(*, proc: Path = PROC) -> str:
    value = (proc / BOOT_ID).read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError(f"empty {proc / BOOT_ID}")
    return value


def _proc_is_own(proc: Path) -> bool:
    """True when proc numbers pids in this process's own pid namespace.

    /proc/self/ns/pid always names the caller's real namespace, but a /proc
    mounted for another namespace numbers pids differently, so its /proc/<pid>
    would be an unrelated process. Its /proc/self then names another pid, or
    nothing at all.
    """
    try:
        first = (proc / "self" / "stat").read_text(encoding="utf-8").split(" ", 1)[0]
    except OSError:
        return False
    return first == str(os.getpid())


def _zombie_with_threads(pid: int, proc: Path) -> bool:
    """A thread-group leader shows Z once its main thread exits, even while
    other threads keep the process alive."""
    try:
        return sum(1 for _ in (proc / str(pid) / "task").iterdir()) > 1
    except OSError:
        return True  # cannot tell, so do not call it dead


def pin_process(pid: int, *, proc: Path = PROC) -> OwnerProcess | None:
    """Pin a running process, or None when any part of the pin cannot be read."""
    if sys.platform == "darwin" and proc == PROC:
        return _portable_pin(pid)
    try:
        if not _proc_is_own(proc):
            return None
        start = process_start_ticks(pid, proc=proc)
        if start is None:
            return None
        return OwnerProcess(pid, start, pid_namespace(str(pid), proc=proc), boot_id(proc=proc))
    except (OSError, ValueError):
        return None


def process_name(pid: int, *, proc: Path = PROC) -> str | None:
    """A process's command name (comm), or None when it cannot be read."""
    if sys.platform == "darwin" and proc == PROC:
        try:
            return cast(str, psutil.Process(pid).name())
        except psutil.Error:
            return None
    try:
        return (proc / str(pid) / "comm").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def current_parent(*, proc: Path = PROC) -> OwnerProcess | None:
    """The process that launched this one, or None when it cannot be pinned.

    A parent pid of 1 (or 0, a parent outside this pid namespace) means this
    process was orphaned and reparented to init. The check is best effort: with
    a subreaper, such as a systemd user manager, an orphan is reparented to the
    subreaper instead and the pin names a process that outlives the session.
    That fails safe: the pin never dies, so the role stays owned until released.
    """
    ppid = os.getppid()
    if ppid <= 1:
        return None
    return pin_process(ppid, proc=proc)


def owner_liveness(
    owner: RoleOwner,
    *,
    proc: Path = PROC,
    kill: Callable[[int, int], None] = os.kill,
) -> Liveness:
    """ALIVE, DEAD only when certain the owner process is gone, else UNKNOWN."""
    if sys.platform == "darwin" and proc == PROC:
        return _portable_liveness(owner)
    if (
        owner.pid is None
        or owner.pid_start is None
        or owner.pid_ns is None
        or owner.boot_id is None
        or not proc.is_dir()
    ):
        return Liveness.UNKNOWN
    try:
        if not _proc_is_own(proc):
            return Liveness.UNKNOWN
        if pid_namespace("self", proc=proc) != owner.pid_ns:
            return Liveness.UNKNOWN
        if boot_id(proc=proc) != owner.boot_id:
            return Liveness.UNKNOWN
        stat = _process_stat(owner.pid, proc=proc)
    except (OSError, ValueError):
        return Liveness.UNKNOWN
    if stat is not None:
        state, start = stat
        if start != owner.pid_start:
            return Liveness.DEAD  # the pid now names another process
        if state in NOT_RUNNING_STATES:
            if state == "Z" and _zombie_with_threads(owner.pid, proc):
                return Liveness.UNKNOWN
            return Liveness.DEAD
        return Liveness.ALIVE
    # No /proc entry. hidepid or a foreign /proc mount can hide a live process,
    # so only the kernel's own "no such process" counts as gone.
    try:
        kill(owner.pid, 0)
    except ProcessLookupError:
        return Liveness.DEAD
    except OSError:
        return Liveness.UNKNOWN
    return Liveness.UNKNOWN


def holds_wake_slot(owner: RoleOwner | None) -> bool:
    """Whether a role owner holds one of waked's max_concurrent_wakes slots.

    Only a woken owner (one with a spawn_token) that is verifiably ALIVE does.
    An UNKNOWN one, typically woken before a reboot, keeps its role but is
    never reaped, so counting it would hold a slot forever.
    """
    return (
        owner is not None
        and owner.spawn_token is not None
        and owner_liveness(owner) is Liveness.ALIVE
    )


_BOOT_FAILURE_UNTIL = 0.0


@lru_cache(maxsize=1)
def _portable_boot_id() -> str:
    global _BOOT_FAILURE_UNTIL
    if time.monotonic() < _BOOT_FAILURE_UNTIL:
        raise OSError("cannot read macOS boot identity (retry delayed)")
    # A random getnode() fallback differs between processes and loses live caps.
    try:
        result = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
        )
        return f"darwin:{uuid.UUID(result.stdout.strip())}"
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        _BOOT_FAILURE_UNTIL = time.monotonic() + 5.0
        raise OSError("cannot read macOS boot identity") from error


def _portable_pin(pid: int) -> OwnerProcess | None:
    # macOS has one host process namespace; 1 preserves the positive pin schema.
    try:
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        return OwnerProcess(pid, int(process.create_time() * 1_000_000), 1, _portable_boot_id())
    except (psutil.Error, OSError):
        return None


def _portable_liveness(owner: RoleOwner) -> Liveness:
    try:
        boot_id = _portable_boot_id()
    except (psutil.Error, OSError):
        return Liveness.UNKNOWN
    if (
        owner.pid is None
        or owner.pid_start is None
        or owner.pid_ns != 1
        or owner.boot_id != boot_id
    ):
        return Liveness.UNKNOWN
    try:
        process = psutil.Process(owner.pid)
        if int(process.create_time() * 1_000_000) != owner.pid_start:
            return Liveness.DEAD
        if process.status() == psutil.STATUS_ZOMBIE:
            return Liveness.DEAD
        return Liveness.ALIVE
    except psutil.NoSuchProcess:
        return Liveness.DEAD
    except (psutil.Error, OSError):
        return Liveness.UNKNOWN
