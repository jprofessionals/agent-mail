from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from agent_mail.cli import parser, run
from agent_mail.models import AgentId, QueueKind
from agent_mail.processing import (
    CONTROL_FILE,
    ProcessingPaused,
    processing_guard,
    processing_status,
    set_processing_paused,
)
from agent_mail.services import MailOperations
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore
from agent_mail.tui import AgentMailTUI
from agent_mail.watcher import InotifyWatcher
from tests.test_status import write_message
from tests.test_waked import Clock, Recorder, daemon, mail, register, wake_state


@pytest.mark.parametrize("queue", ["shared", "role", "direct"])
def test_pause_blocks_new_claims_but_current_work_can_finish(
    make_project: Any, spool: Path, queue: str
) -> None:
    project = make_project("receiver")
    agent = AgentId.parse("codex/operator")
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("receiver", "reviewer", agent)
    directory, routing = {
        "shared": (project / "inbox", {}),
        "role": (project / "roles/reviewer/inbox", {"to_role": "reviewer"}),
        "direct": (project / "agents/codex/operator/inbox", {"to_agent": str(agent)}),
    }[queue]
    for message_id in ("current", "pending"):
        write_message(directory, message_id, to="receiver", **routing)
    service.claim("current", agent)
    set_processing_paused(spool, True)

    # A separate client sees the same durable control.
    other_client = MailOperations(AgentMailStore(spool))
    with pytest.raises(ProcessingPaused, match="paused"):
        other_client.claim("pending", agent)
    service.archive("current", agent)
    assert service.store.find_message("current").location.kind is QueueKind.ARCHIVE
    assert (directory / "pending.md").is_file()
    set_processing_paused(spool, False)
    other_client.claim("pending", agent)


def test_pause_blocks_operator_takeover(make_project: Any, spool: Path) -> None:
    project = make_project("receiver")
    write_message(
        project / "agents/codex/other/inbox", "direct", to="receiver", to_agent="codex/other"
    )
    set_processing_paused(spool, True)
    with pytest.raises(ProcessingPaused):
        MailOperations(AgentMailStore(spool)).takeover(
            "direct", AgentId.parse("codex/operator"), approved=True
        )


def test_pause_waits_for_a_started_claim_or_launch(spool: Path) -> None:
    entered, release = Event(), Event()

    def active_work() -> None:
        with processing_guard(spool):
            entered.set()
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=2) as workers:
        active = workers.submit(active_work)
        assert entered.wait(5)
        pause = workers.submit(set_processing_paused, spool, True)
        try:
            with pytest.raises(TimeoutError):
                pause.result(timeout=0.05)
        finally:
            release.set()
        active.result(timeout=5)
        assert pause.result(timeout=5)["paused"] is True
    with pytest.raises(ProcessingPaused), processing_guard(spool):
        pytest.fail("new work must be blocked")


def test_corrupt_control_fails_closed_and_resume_repairs_it(spool: Path) -> None:
    (spool / CONTROL_FILE).write_text("paused: false\n")
    assert processing_status(spool)["paused"] is True
    with pytest.raises(ProcessingPaused, match="schema"), processing_guard(spool):
        pass
    assert set_processing_paused(spool, False)["paused"] is False


def test_paused_daemon_stays_healthy_and_resumes_backlog(
    make_project: Any, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")
    register(spool, tmp_path, "receiver")
    mail(spool, "receiver", "reviewer", "pending")
    recorder = Recorder()
    wake = daemon(spool, recorder, Clock())
    set_processing_paused(spool, True)
    report = wake.run_pass()
    assert report.paused and not report.errors
    assert recorder.requests == []
    assert [path.name for path in wake_state(spool)] == [".agent-mail-waked.yaml"]
    assert StatusEngine(AgentMailStore(spool)).payload()["processing"]["paused"]
    set_processing_paused(spool, False)
    assert wake.run_pass().woken == ("receiver#reviewer",)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify integration")
def test_pause_wakes_watchers_without_heartbeat_feedback(spool: Path) -> None:
    watcher = InotifyWatcher(StatusEngine(AgentMailStore(spool)))
    try:
        set_processing_paused(spool, True)
        assert watcher.wait(0)
        (spool / ".agent-mail-waked.yaml").write_text("schema: 1\n")
        assert not watcher.wait(0)
    finally:
        watcher.close()


def test_cli_and_tui_pause_confirm_cancel_and_read_only(
    spool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = StatusEngine(AgentMailStore(spool))
    readonly = AgentMailTUI(engine)
    readonly.keypress("P")
    assert not processing_status(spool)["paused"]
    app = AgentMailTUI(engine, allow_actions=True, agent=AgentId.parse("codex/operator"))
    app.keypress("P")
    assert app.mode == "processing-confirm"
    app.keypress("n")
    assert not processing_status(spool)["paused"]
    app.keypress("P")
    app.keypress("y")
    assert processing_status(spool)["changed_by"] == "codex/operator"
    assert "PAUSED" in app.header.text
    assert run(parser().parse_args(["--root", str(spool), "resume", "--json"])) == 0
    assert '"paused": false' in capsys.readouterr().out
    app.refresh()
    assert "PAUSED" not in app.header.text


def test_history_includes_all_archives_and_keeps_open_counts_separate(
    make_project: Any, spool: Path
) -> None:
    project = make_project("receiver")
    for directory, message_id, status in (
        (project / "archive", "legacy", "done"),
        (project / "roles/reviewer/archive", "role", "rejected"),
        (project / "agents/codex/old/archive", "exact", "done"),
    ):
        write_message(directory, message_id, to="receiver", status=status)
    write_message(project / "inbox", "pending")
    engine = StatusEngine(AgentMailStore(spool))
    app = AgentMailTUI(engine, allow_actions=True, agent=AgentId.parse("codex/operator"))
    assert app.selected_id == "pending"
    app.keypress("h")
    assert {item["id"] for item in app._visible_messages()} == {"legacy", "role", "exact"}
    assert {item["state"] for item in app._visible_messages()} == {"done", "rejected"}
    assert app._payload["projects"][0]["archived"] == 3
    app.keypress("f")
    assert "Rejected" in app._filter_text()
    app.keypress("r")
    assert [item["id"] for item in app._visible_messages()] == ["role"]
    app.keypress("a")
    app.keypress("x")
    assert app.mode == "normal"
    assert "History is read-only" in app.footer.text
    assert engine.payload()["projects"][0]["outstanding"] == 1
    # Exercise layout and selection without a live terminal.
    assert app.frame.render((140, 35), focus=True).rows() == 35
    app.keypress("h")
    assert app.selected_id == "pending"
