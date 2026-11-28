import subprocess
import sys
from pathlib import Path

import pytest

from agent_mail.services import MailOperations
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore
from agent_mail.watcher import polling_or_inotify


@pytest.mark.skipif(sys.platform != "darwin", reason="native macOS boot identity")
def test_mac_boot_identity_is_stable_between_processes() -> None:
    from agent_mail.liveness import _portable_boot_id

    observed = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "from agent_mail.liveness import _portable_boot_id; print(_portable_boot_id())",
        ],
        text=True,
    ).strip()
    assert observed == _portable_boot_id()


def test_native_woken_owner_is_alive_until_process_exit() -> None:
    from agent_mail.liveness import Liveness, holds_wake_slot, owner_liveness, pin_process
    from agent_mail.models import AgentId, RoleOwner

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        pin = pin_process(child.pid)
        assert pin is not None
        owner = RoleOwner(
            "sample",
            "reviewer",
            AgentId.parse("codex/native"),
            pid=pin.pid,
            pid_start=pin.pid_start,
            pid_ns=pin.pid_ns,
            boot_id=pin.boot_id,
            spawn_token="abcdef0123456789",
        )
        assert owner_liveness(owner) == Liveness.ALIVE
        assert holds_wake_slot(owner)
    finally:
        child.terminate()
        child.wait(timeout=5)
    assert owner_liveness(owner) == Liveness.DEAD
    assert not holds_wake_slot(owner)


@pytest.mark.parametrize("platform,maximum", [("darwin", 103), ("linux", 107)])
def test_socket_length_is_checked_in_bytes(
    monkeypatch: pytest.MonkeyPatch, platform: str, maximum: int
) -> None:
    from agent_mail.codex_app_server import DeliveryError, _validate_socket

    monkeypatch.setattr("agent_mail.codex_app_server.sys.platform", platform)
    _validate_socket(Path("/" + "x" * (maximum - 1)))
    with pytest.raises(DeliveryError, match="shorter CODEX_HOME"):
        _validate_socket(Path("/" + "x" * maximum))
    with pytest.raises(DeliveryError, match="shorter CODEX_HOME"):
        _validate_socket(Path("/" + "é" * maximum))


def test_watch_fallback_rescans_without_inotify(
    spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(*args: object, **kwargs: object) -> None:
        raise OSError("not Linux or watch limit exhausted")

    monkeypatch.setattr("agent_mail.watcher.INotify", unavailable)
    engine = StatusEngine(AgentMailStore(spool))
    watcher = polling_or_inotify(engine)
    assert not watcher.wait(0.001)
    watcher.refresh_directories()
    watcher.close()


def test_darwin_exclusive_rename_uses_atomic_kernel_primitive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    class Function:
        def __call__(self, *args: object) -> int:
            calls.append(args)
            return 0

    class Libc:
        renamex_np = Function()

    monkeypatch.setattr("agent_mail.services.sys.platform", "darwin")
    monkeypatch.setattr("agent_mail.services.ctypes.CDLL", lambda *a, **k: Libc())
    MailOperations._rename_noreplace(tmp_path / "a", tmp_path / "b")
    assert calls == [(bytes(tmp_path / "a"), bytes(tmp_path / "b"), 4)]


@pytest.mark.parametrize("entrypoint", ["cli", "mcp"])
def test_windows_entrypoints_explain_wsl2(monkeypatch: pytest.MonkeyPatch, entrypoint: str) -> None:
    from agent_mail import entry

    monkeypatch.setattr(entry.sys, "platform", "win32")
    with pytest.raises(SystemExit, match="WSL2"):
        getattr(entry, entrypoint)()


def test_mac_liveness_retains_full_process_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from agent_mail import liveness
    from agent_mail.models import AgentId, RoleOwner

    monkeypatch.setattr(liveness.sys, "platform", "darwin")
    monkeypatch.setattr(liveness, "_portable_boot_id", lambda: "darwin:host:boot")

    class Process:
        def create_time(self) -> float:
            return 12.25

        def status(self) -> str:
            return "running"

    monkeypatch.setattr(liveness.psutil, "Process", lambda pid: Process())
    pin = liveness.pin_process(123)
    assert pin is not None and pin.pid_start == 12250000 and pin.pid_ns == 1
    owner = RoleOwner(
        "sample",
        "reviewer",
        AgentId.parse("codex/test"),
        pid=pin.pid,
        pid_start=pin.pid_start,
        pid_ns=pin.pid_ns,
        boot_id=pin.boot_id,
        spawn_token="abcdef0123456789",
    )
    assert liveness.owner_liveness(owner) == liveness.Liveness.ALIVE
    assert liveness.holds_wake_slot(owner)
    assert liveness.owner_liveness(replace(owner, pid_start=1)) == liveness.Liveness.DEAD
    assert liveness.owner_liveness(replace(owner, boot_id="different")) == liveness.Liveness.UNKNOWN

    def denied(pid: int) -> None:
        raise liveness.psutil.AccessDenied(pid)

    monkeypatch.setattr(liveness.psutil, "Process", denied)
    assert liveness.owner_liveness(owner) == liveness.Liveness.UNKNOWN


def test_non_oserror_watch_failure_falls_back(spool: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unsupported(**kwargs: object) -> None:
        raise AttributeError("libc has no inotify_init")

    monkeypatch.setattr("agent_mail.watcher.INotify", unsupported)
    watcher = polling_or_inotify(StatusEngine(AgentMailStore(spool)))
    assert not watcher.wait(0.001)
    watcher.close()


def test_mac_process_pin_survives_owner_storage(
    spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_mail import liveness
    from agent_mail.models import AgentId

    native_platform = liveness.sys.platform
    monkeypatch.setattr(liveness.sys, "platform", "darwin")
    monkeypatch.setattr(liveness, "_portable_boot_id", lambda: "darwin:test:boot")

    class Process:
        def create_time(self) -> float:
            return 12.25

        def status(self) -> str:
            return "running"

    monkeypatch.setattr(liveness.psutil, "Process", lambda pid: Process())
    pin = liveness.pin_process(123)
    assert pin is not None
    monkeypatch.setattr(liveness.sys, "platform", native_platform)
    store = AgentMailStore(spool)
    MailOperations(store).role_acquire(
        "sample",
        "reviewer",
        AgentId.parse("codex/test"),
        process=pin,
        spawn_token="abcdef0123456789",
    )
    owner = store.role_owner("sample", "reviewer")
    assert owner is not None
    monkeypatch.setattr(liveness.sys, "platform", "darwin")
    assert liveness.owner_liveness(owner) == liveness.Liveness.ALIVE
    assert liveness.holds_wake_slot(owner)


def test_linux_musl_uses_kernel_renameat2_without_libc_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    class Syscall:
        def __call__(self, *args: object) -> int:
            calls.append(args)
            return 0

    class Libc:
        syscall = Syscall()

    monkeypatch.setattr("agent_mail.services.sys.platform", "linux")
    monkeypatch.setattr("agent_mail.services.platform.machine", lambda: "x86_64")
    monkeypatch.setattr("agent_mail.services.ctypes.CDLL", lambda *a, **k: Libc())
    MailOperations._rename_noreplace(tmp_path / "a", tmp_path / "b")
    assert calls == [(316, -100, bytes(tmp_path / "a"), -100, bytes(tmp_path / "b"), 1)]
