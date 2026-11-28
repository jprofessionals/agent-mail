from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from agent_mail.liveness import (
    Liveness,
    OwnerProcess,
    current_parent,
    owner_liveness,
    pin_process,
    process_name,
    process_start_ticks,
)
from agent_mail.models import AgentId, RoleOwner

AGENT = AgentId.parse("codex/liveness")
BOOT = "6f1c2c4e-0000-4000-8000-000000000001"


def make_proc(tmp_path: Path, *, boot_id: str = BOOT) -> Path:
    """A fake /proc with the reader's pid namespace and the boot id."""
    proc = tmp_path / "proc"
    (proc / "self" / "ns").mkdir(parents=True)
    (proc / "self" / "ns" / "pid").write_text("", encoding="utf-8")
    (proc / "self" / "stat").write_text(f"{os.getpid()} (pytest) S\n", encoding="utf-8")
    (proc / "sys" / "kernel" / "random").mkdir(parents=True)
    (proc / "sys" / "kernel" / "random" / "boot_id").write_text(boot_id + "\n", encoding="utf-8")
    return proc


def reader_ns(proc: Path) -> int:
    return (proc / "self" / "ns" / "pid").stat().st_ino


def write_stat(proc: Path, pid: int, *, comm: str = "agent", state: str = "S", start: int) -> None:
    # Fields 4..21 are 18 filler values, so the start time lands in field 22.
    fields = [str(pid), f"({comm})", state, *["0"] * 18, str(start), *["0"] * 5]
    (proc / str(pid)).mkdir(parents=True)
    (proc / str(pid) / "stat").write_text(" ".join(fields) + "\n", encoding="utf-8")


def owner(
    pid: int | None,
    pid_start: int | None,
    pid_ns: int | None = None,
    boot_id: str | None = BOOT,
) -> RoleOwner:
    return RoleOwner(
        "receiver",
        "reviewer",
        AGENT,
        pid=pid,
        pid_start=pid_start,
        pid_ns=pid_ns,
        boot_id=boot_id,
    )


def gone(pid: int, signal: int) -> None:
    raise ProcessLookupError(pid)


def forbidden(pid: int, signal: int) -> None:
    raise PermissionError(pid)


def exists(pid: int, signal: int) -> None:
    return None


def test_start_ticks_survive_parenthesised_command_names(tmp_path: Path) -> None:
    write_stat(tmp_path, 321, comm="bad) (name", start=4242)

    assert process_start_ticks(321, proc=tmp_path) == 4242


def test_process_name_reads_comm_or_none_when_gone(tmp_path: Path) -> None:
    (tmp_path / "321").mkdir()
    (tmp_path / "321" / "comm").write_text("claude\n", encoding="utf-8")

    assert process_name(321, proc=tmp_path) == "claude"
    assert process_name(322, proc=tmp_path) is None


@pytest.mark.parametrize("state", ["Z", "X"])
def test_missing_zombie_and_dead_processes_are_not_running(tmp_path: Path, state: str) -> None:
    write_stat(tmp_path, 322, state=state, start=4242)

    assert process_start_ticks(999, proc=tmp_path) is None
    assert process_start_ticks(322, proc=tmp_path) is None


def test_matching_start_time_is_alive(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    write_stat(proc, 323, start=4242)

    assert owner_liveness(owner(323, 4242, reader_ns(proc)), proc=proc) is Liveness.ALIVE


def test_recycled_pid_is_dead(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    write_stat(proc, 324, start=9999)

    assert owner_liveness(owner(324, 4242, reader_ns(proc)), proc=proc) is Liveness.DEAD


def test_a_zombie_without_a_readable_task_list_is_unknown(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    write_stat(proc, 324, state="Z", start=4242)  # no task/ directory to count threads in

    assert owner_liveness(owner(324, 4242, reader_ns(proc)), proc=proc) is Liveness.UNKNOWN


def test_vanished_pid_is_dead_only_when_the_kernel_confirms(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    pinned = owner(325, 4242, reader_ns(proc))

    assert owner_liveness(pinned, proc=proc, kill=gone) is Liveness.DEAD
    assert owner_liveness(pinned, proc=proc, kill=forbidden) is Liveness.UNKNOWN
    assert owner_liveness(pinned, proc=proc, kill=exists) is Liveness.UNKNOWN


def test_another_pid_namespace_is_unknown(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)

    other_namespace = owner(325, 4242, reader_ns(proc) + 1)

    assert owner_liveness(other_namespace, proc=proc, kill=gone) is Liveness.UNKNOWN


def test_another_boot_is_unknown(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)

    other_boot = owner(325, 4242, reader_ns(proc), boot_id="another-boot")

    assert owner_liveness(other_boot, proc=proc, kill=gone) is Liveness.UNKNOWN


def test_pin_without_namespace_or_boot_is_unknown(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)

    assert owner_liveness(owner(325, 4242, None), proc=proc, kill=gone) is Liveness.UNKNOWN
    assert (
        owner_liveness(owner(325, 4242, reader_ns(proc), boot_id=None), proc=proc, kill=gone)
        is Liveness.UNKNOWN
    )


def test_uncertainty_is_unknown_never_dead(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    namespace = reader_ns(proc)
    (proc / "326").mkdir()
    (proc / "326" / "stat").write_text("garbage\n", encoding="utf-8")

    assert owner_liveness(owner(None, None), proc=proc, kill=gone) is Liveness.UNKNOWN
    assert owner_liveness(owner(325, None, namespace), proc=proc, kill=gone) is Liveness.UNKNOWN
    assert (
        owner_liveness(owner(325, 4242, namespace), proc=tmp_path / "absent", kill=gone)
        is Liveness.UNKNOWN
    )
    assert owner_liveness(owner(326, 4242, namespace), proc=proc, kill=gone) is Liveness.UNKNOWN


def test_unreadable_reader_namespace_is_unknown(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    namespace = reader_ns(proc)
    (proc / "self" / "ns" / "pid").unlink()

    assert owner_liveness(owner(325, 4242, namespace), proc=proc, kill=gone) is Liveness.UNKNOWN


def test_real_processes(live_process: OwnerProcess, dead_process: OwnerProcess) -> None:
    alive = RoleOwner(
        "receiver",
        "reviewer",
        AGENT,
        pid=live_process.pid,
        pid_start=live_process.pid_start,
        pid_ns=live_process.pid_ns,
        boot_id=live_process.boot_id,
    )
    dead = RoleOwner(
        "receiver",
        "reviewer",
        AGENT,
        pid=dead_process.pid,
        pid_start=dead_process.pid_start,
        pid_ns=dead_process.pid_ns,
        boot_id=dead_process.boot_id,
    )

    assert owner_liveness(alive) is Liveness.ALIVE
    assert owner_liveness(dead) is Liveness.DEAD


def test_current_parent_pins_the_launching_process() -> None:
    parent = current_parent()

    assert parent is not None
    assert parent.pid == os.getppid()
    if sys.platform == "darwin":
        import psutil

        assert parent.pid_start == int(psutil.Process(parent.pid).create_time() * 1_000_000)
        assert parent.pid_ns == 1
        assert parent.boot_id.startswith("darwin:")
        return
    assert parent.pid_start == process_start_ticks(os.getppid())
    assert parent.pid_ns == os.stat(f"/proc/{os.getppid()}/ns/pid").st_ino
    assert parent.boot_id == Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def test_current_parent_is_unpinned_without_namespace_or_boot(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    ppid = os.getppid()
    write_stat(proc, ppid, start=4242)

    assert current_parent(proc=proc) is None  # no ns/pid for the parent

    (proc / str(ppid) / "ns").mkdir()
    (proc / str(ppid) / "ns" / "pid").write_text("", encoding="utf-8")
    pinned = current_parent(proc=proc)
    assert pinned is not None
    assert (pinned.pid, pinned.pid_start, pinned.boot_id) == (ppid, 4242, BOOT)
    assert pinned.pid_ns == (proc / str(ppid) / "ns" / "pid").stat().st_ino

    (proc / "sys" / "kernel" / "random" / "boot_id").unlink()
    assert current_parent(proc=proc) is None


def test_a_proc_mounted_for_another_namespace_is_unknown(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    write_stat(proc, 330, start=4242)
    (proc / "330" / "ns").mkdir()
    (proc / "330" / "ns" / "pid").write_text("", encoding="utf-8")
    assert pin_process(330, proc=proc) is not None  # pinnable while /proc is our own

    (proc / "self" / "stat").write_text(f"{os.getpid() + 1} (pytest) S\n", encoding="utf-8")

    assert owner_liveness(owner(330, 9999, reader_ns(proc)), proc=proc, kill=gone) is (
        Liveness.UNKNOWN
    )
    assert pin_process(330, proc=proc) is None


def test_a_zombie_leader_with_live_threads_is_unknown(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    write_stat(proc, 331, state="Z", start=4242)
    (proc / "331" / "task" / "331").mkdir(parents=True)
    (proc / "331" / "task" / "332").mkdir()

    assert owner_liveness(owner(331, 4242, reader_ns(proc)), proc=proc, kill=gone) is (
        Liveness.UNKNOWN
    )


def test_a_recycled_pid_is_dead_even_as_a_threaded_zombie(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    write_stat(proc, 334, state="Z", start=9999)
    (proc / "334" / "task" / "334").mkdir(parents=True)
    (proc / "334" / "task" / "335").mkdir()

    assert owner_liveness(owner(334, 4242, reader_ns(proc)), proc=proc, kill=gone) is (
        Liveness.DEAD
    )


def test_a_zombie_leader_alone_is_dead(tmp_path: Path) -> None:
    proc = make_proc(tmp_path)
    write_stat(proc, 333, state="Z", start=4242)
    (proc / "333" / "task" / "333").mkdir(parents=True)

    assert owner_liveness(owner(333, 4242, reader_ns(proc)), proc=proc, kill=gone) is (
        Liveness.DEAD
    )


def test_portable_boot_failure_is_briefly_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_mail.liveness as liveness

    calls = []
    now = [10.0]

    def unavailable(*args: object, **kwargs: object) -> None:
        calls.append(True)
        raise OSError("sysctl unavailable")

    liveness._portable_boot_id.cache_clear()
    monkeypatch.setattr(liveness, "_BOOT_FAILURE_UNTIL", 0.0)
    monkeypatch.setattr(liveness.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(liveness.subprocess, "run", unavailable)
    for _ in range(3):
        with pytest.raises(OSError):
            liveness._portable_boot_id()
    assert len(calls) == 1
    now[0] = 16.0
    with pytest.raises(OSError):
        liveness._portable_boot_id()
    assert len(calls) == 2
