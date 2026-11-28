from __future__ import annotations

import gc
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import urwid

from agent_mail import __version__
from agent_mail.cli import main, parser, run, selected_root
from agent_mail.liveness import OwnerProcess
from agent_mail.models import AgentId, QueueKind
from agent_mail.registry import ProjectRegistry
from agent_mail.services import MailOperations, OperationError
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore, StoreError
from agent_mail.tui import DISPOSITION_GUIDANCE, AgentMailTUI
from tests.test_status import write_message


def test_cli_reports_installed_version(capsys: object) -> None:
    with pytest.raises(SystemExit, match="0"):
        parser().parse_args(["--version"])

    assert capsys.readouterr().out == f"agent-mail {__version__}\n"  # type: ignore[attr-defined]


def test_skill_wait_selectors_parse() -> None:
    skill = (Path(__file__).parents[1] / "skills/agent-mail/SKILL.md").read_text()
    guidance = next(line for line in skill.splitlines() if "Narrow CLI waits" in line)
    selectors = re.findall(r"`(--[a-z-]+)`", guidance)
    assert selectors
    for selector in selectors:
        arguments = parser().parse_args(["wait", "--mine", selector, "expected", "--timeout", "0"])
        assert arguments.reply_to == "expected" or arguments.thread == "expected"


def test_role_check_displays_exact_backlog_when_role_is_empty(
    make_project: object, spool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    agent = AgentId.parse("codex/receiver")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", agent)
    write_message(
        project / "agents" / agent.kind / agent.native_id / "inbox",
        "direct",
        protocol=3,
        to="receiver",
        to_agent=str(agent),
        from_agent="claude/sender",
    )
    arguments = [
        "--root",
        str(spool),
        "check",
        "--mine",
        "--project",
        "receiver",
        "--agent-id",
        str(agent),
        "--role",
        "reviewer",
    ]

    assert run(parser().parse_args(arguments)) == 0
    output = capsys.readouterr().out
    assert "1 pending direct-session message(s)" in output
    assert "agent-mail check --mine --exact" in output
    assert "omit --role" in output
    assert run(parser().parse_args([*arguments, "--json"])) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 0
    assert payload["exact_mail"]["message_ids"] == ["direct"]


@pytest.mark.parametrize(
    "removed_command",
    ["watch", "heartbeat", "listener-remove", "adapter-event", "acknowledge", "snooze"],
)
def test_parser_rejects_removed_presence_commands(removed_command: str) -> None:
    with pytest.raises(SystemExit, match="2"):
        parser().parse_args([removed_command])


def test_listen_requires_explicit_project() -> None:
    with pytest.raises(SystemExit, match="2"):
        parser().parse_args(["listen"])


def test_listen_rejects_unknown_project(spool: Path) -> None:
    args = parser().parse_args(["--root", str(spool), "listen", "--project", "typo", "--json"])

    with pytest.raises(StoreError, match="unknown project: typo"):
        run(args)


def test_selected_root_accepts_explicit_root(spool: Path) -> None:
    args = parser().parse_args(["--root", str(spool), "status"])

    assert selected_root(args) == spool


def test_context_resolves_registered_checkout_before_hindsight(
    make_project: object,
    spool: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: object,
) -> None:
    make_project("receiver")  # type: ignore[operator]
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    agent = AgentId.parse("claude/registered-session")
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", agent)
    monkeypatch.chdir(checkout)
    args = parser().parse_args(
        [
            "--root",
            str(spool),
            "context",
            "--agent-id",
            str(agent),
            "--json",
        ]
    )

    assert run(args) == 0
    payload = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert payload["project"] == "receiver"
    assert payload["role"] == "reviewer"


def test_cli_report_sends_structured_feedback_without_owned_role(
    make_project: object,
    spool: Path,
    capsys: object,
) -> None:
    make_project("reporter")  # type: ignore[operator]
    make_project("agent-mail")  # type: ignore[operator]
    agent = AgentId.parse("claude/reporting-session")
    args = parser().parse_args(
        [
            "--root",
            str(spool),
            "report",
            "--project",
            "reporter",
            "--agent-id",
            str(agent),
            "--type",
            "friction",
            "--report",
            "The wait lifecycle was unclear.",
            "--impact",
            "delay",
            "--surface",
            "skill",
            "--json",
        ]
    )

    assert run(args) == 0
    payload = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert payload["event"] == "feedback-reported"
    assert payload["from_agent"] == str(agent)
    assert payload["from_role"] is None
    assert payload["to_project"] == "agent-mail"
    assert payload["to_role"] == "triage"
    assert payload["needs_reply"] is False
    assert payload["feedback"]["kind"] == "friction"
    assert payload["feedback"]["impacts"] == ["delay"]


def test_reply_infers_sole_role_and_finish_accepts_consistency_flags(
    make_project: object,
    spool: Path,
    capsys: object,
) -> None:
    make_project("sender")  # type: ignore[operator]
    receiver = make_project("receiver")  # type: ignore[operator]
    agent = AgentId.parse("claude/responder-session")
    operations = MailOperations(AgentMailStore(spool))
    operations.role_acquire("receiver", "responder", agent)
    write_message(
        receiver / "roles" / "responder" / "inbox",
        "request",
        protocol=3,
        from_agent="codex/requester-session",
        from_role="requester",
        to="receiver",
        to_role="responder",
    )
    assert operations.claim_next("receiver", "responder", agent) is not None

    reply_args = parser().parse_args(
        [
            "--root",
            str(spool),
            "reply",
            "request",
            "--agent-id",
            str(agent),
            "--body",
            "Acknowledged.",
            "--json",
        ]
    )
    assert run(reply_args) == 0
    reply = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert reply["from_role"] == "responder"
    assert reply["to_role"] == "requester"

    finish_args = parser().parse_args(
        [
            "--root",
            str(spool),
            "finish",
            "request",
            "--agent-id",
            str(agent),
            "--as-role",
            "responder",
            "--json",
        ]
    )
    assert run(finish_args) == 0
    finished = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert finished["event"] == "finished"
    assert finished["status"] == "done"


def test_cli_roleless_claim_reply_finish(make_project: object, spool: Path, capsys: object) -> None:
    make_project("sender")  # type: ignore[operator]
    receiver = make_project("receiver")  # type: ignore[operator]
    agent = AgentId.parse("claude/shared-owner")
    write_message(
        receiver / "inbox",
        "shared",
        protocol=3,
        to="receiver",
        from_agent="codex/requester-session",
    )
    for command in (
        ["claim", "shared"],
        ["reply", "shared", "--body", "Handled", "--json"],
        ["finish", "shared", "--json"],
    ):
        args = parser().parse_args(["--root", str(spool), *command, "--agent-id", str(agent)])
        assert run(args) == 0
        output = capsys.readouterr().out  # type: ignore[attr-defined]
        if command[0] == "reply":
            reply = json.loads(output)
            assert reply["from_role"] is None
            assert reply["to_agent"] == "codex/requester-session"
    assert AgentMailStore(spool).find_message("shared").status == "done"


def test_empty_agent_mail_root_is_treated_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MAIL_ROOT", "")
    args = parser().parse_args(["status"])

    with pytest.raises(StoreError, match="supply --root or AGENT_MAIL_ROOT"):
        selected_root(args)


def test_cli_and_tui_use_identical_status_payload(
    make_project: object, spool: Path, tmp_path: Path, capsys: object
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "legacy")
    args = parser().parse_args(
        [
            "--root",
            str(spool),
            "status",
            "--all",
            "--json",
        ]
    )

    assert run(args) == 0
    cli_payload = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    tui_payload = AgentMailTUI(StatusEngine(AgentMailStore(spool))).snapshot()

    cli_payload.pop("generated_at")
    tui_payload.pop("generated_at")
    assert cli_payload == tui_payload


def test_tui_refresh_keeps_replaced_rows_out_of_the_canvas_cache(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    for index in range(5):
        write_message(project / "inbox", f"message-{index}", to="receiver")
    urwid.CanvasCache.clear()
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    def refresh_and_draw() -> tuple[urwid.Canvas, int]:
        tui.refresh()
        # A screen keeps its last canvas, which is what keeps urwid's cache entries alive.
        canvas = tui.frame.render((120, 40), focus=True)
        gc.collect()
        return canvas, sum(len(parents) for parents in urwid.CanvasCache._deps.values())

    drawn = [refresh_and_draw() for _ in range(10)]

    assert drawn[-1][1] == drawn[1][1]


def test_tui_mutation_keys_fail_closed_without_allow_actions(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    tui.keypress("x")

    assert "Read-only" in tui.footer.text
    assert tui.mode == "normal"


def test_enabled_tui_claim_uses_checked_service(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "claimable", to="receiver")
    store = AgentMailStore(spool)
    engine = StatusEngine(store)
    agent = AgentId.parse("codex/operator")
    tui = AgentMailTUI(
        engine,
        allow_actions=True,
        operations=MailOperations(store),
        agent=agent,
    )

    tui.keypress("x")
    tui.keypress("c")

    assert store.find_message("claimable").location.kind is QueueKind.PROCESSING


def test_cli_claim_as_role_uses_durable_role_processing(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    agent = AgentId.parse("codex/operator")
    service = MailOperations(AgentMailStore(spool))
    service.role_acquire("receiver", "deployer", agent)
    write_message(project / "inbox", "shared-role-claim", to="receiver")
    args = parser().parse_args(
        [
            "--root",
            str(spool),
            "claim",
            "shared-role-claim",
            "--agent-id",
            str(agent),
            "--as-role",
            "deployer",
        ]
    )

    assert run(args) == 0
    message = AgentMailStore(spool).find_message("shared-role-claim")
    assert message.location.role == "deployer"
    assert message.claimed_role == "deployer"


def test_cli_role_adopt_moves_predecessor_bound_mail(
    make_project: object, spool: Path, capsys: object
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    predecessor = AgentId.parse("claude/predecessor")
    successor = AgentId.parse("codex/successor")
    direct = project / "agents" / predecessor.kind / predecessor.native_id / "inbox"
    write_message(
        direct,
        "old-role-mail",
        protocol=2,
        to="receiver",
        from_agent="gemini/sender",
        to_role="deployer",
        to_agent=str(predecessor),
    )
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "deployer", successor)
    args = parser().parse_args(
        [
            "--root",
            str(spool),
            "role",
            "adopt",
            "deployer",
            "--project",
            "receiver",
            "--agent-id",
            str(successor),
            "--from-agent",
            str(predecessor),
            "--approve",
        ]
    )

    assert run(args) == 0
    output = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert output == [str(project / "roles" / "deployer" / "inbox" / "old-role-mail.md")]


def test_tui_role_work_follows_role_transfer(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    first = AgentId.parse("codex/first")
    successor = AgentId.parse("claude/successor")
    role_inbox = project / "roles" / "deployer" / "inbox"
    write_message(
        role_inbox,
        "durable-role-work",
        protocol=3,
        to="receiver",
        to_role="deployer",
        from_agent="gemini/sender",
    )
    store = AgentMailStore(spool)
    operations = MailOperations(store)
    operations.role_acquire("receiver", "deployer", first)
    first_tui = AgentMailTUI(
        StatusEngine(store), allow_actions=True, operations=operations, agent=first
    )
    first_tui.keypress("x")
    first_tui.keypress("c")
    operations.role_transfer("receiver", "deployer", first, successor)

    successor_tui = AgentMailTUI(
        StatusEngine(store), allow_actions=True, operations=operations, agent=successor
    )
    successor_tui.keypress("x")
    successor_tui.keypress("d")
    successor_tui.keypress("y")

    message = store.find_message("durable-role-work")
    assert message.location.kind is QueueKind.ARCHIVE
    assert message.location.role == "deployer"


def test_tui_snapshot_refreshes_index_before_action(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "first", to="receiver")
    store = AgentMailStore(spool)
    engine = StatusEngine(store)
    agent = AgentId.parse("codex/operator")
    tui = AgentMailTUI(
        engine,
        allow_actions=True,
        operations=MailOperations(store),
        agent=agent,
    )
    store.find_message("first")
    write_message(project / "inbox", "second", to="receiver")

    tui.refresh()
    tui.selected_id = "second"
    tui.keypress("x")
    tui.keypress("c")

    assert store.find_message("second").location.kind is QueueKind.PROCESSING


def test_rejected_tui_action_is_reported_without_raising(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    owner = AgentId.parse("claude/owner")
    direct = project / "agents" / owner.kind / owner.native_id / "inbox"
    write_message(direct, "foreign", to="receiver", to_agent=str(owner))
    store = AgentMailStore(spool)
    engine = StatusEngine(store)
    tui = AgentMailTUI(
        engine,
        allow_actions=True,
        operations=MailOperations(store),
        agent=AgentId.parse("codex/operator"),
    )

    tui.keypress("x")
    tui.keypress("c")

    assert "Action unavailable:" in tui.footer.text
    assert store.find_message("foreign").location.kind is QueueKind.AGENT


def test_tui_action_notice_survives_refresh_then_expires(
    make_project: object,
    spool: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    monkeypatch.setattr("agent_mail.tui.monotonic", lambda: now[0])
    project = make_project("receiver")  # type: ignore[operator]
    owner = AgentId.parse("claude/owner")
    direct = project / "agents" / owner.kind / owner.native_id / "inbox"
    write_message(direct, "foreign", to="receiver", to_agent=str(owner))
    store = AgentMailStore(spool)
    engine = StatusEngine(store)
    tui = AgentMailTUI(
        engine,
        allow_actions=True,
        operations=MailOperations(store),
        agent=AgentId.parse("codex/operator"),
    )
    tui.keypress("x")
    tui.keypress("c")

    tui.refresh()

    assert "Action unavailable:" in tui.footer.text

    now[0] += 9
    tui.refresh()

    assert "Tab pane" in tui.footer.text


def test_tui_confirmation_never_switches_to_another_message(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    owner = AgentId.parse("claude/owner")
    direct = project / "agents" / owner.kind / owner.native_id / "inbox"
    write_message(direct, "alpha", to="receiver", to_agent=str(owner))
    write_message(direct, "bravo", to="receiver", to_agent=str(owner))
    store = AgentMailStore(spool)
    engine = StatusEngine(store)
    owner_operations = MailOperations(store)
    tui = AgentMailTUI(
        engine,
        allow_actions=True,
        operations=MailOperations(store),
        agent=AgentId.parse("codex/operator"),
    )
    assert tui.selected_id == "alpha"
    tui.keypress("x")
    tui.keypress("t")
    assert tui.mode == "confirm"

    owner_operations.claim("alpha", owner)
    owner_operations.archive("alpha", owner)
    tui.refresh()

    assert tui.selected_id == "alpha"
    assert "Message: alpha" in tui.detail_walker[0].text

    tui.keypress("y")

    assert "no longer available" in tui.footer.text
    assert store.find_message("bravo").location.kind is QueueKind.AGENT


def test_tui_run_schedules_periodic_refresh(
    make_project: object,
    spool: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make_project("receiver")  # type: ignore[operator]
    scheduled: list[float] = []

    class FakeLoop:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def set_alarm_in(self, seconds: float, _callback: object) -> None:
            scheduled.append(seconds)

        def run(self) -> None:
            pass

    monkeypatch.setattr("agent_mail.tui.urwid.MainLoop", FakeLoop)
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    tui.run()

    assert scheduled == [5.0]


def test_cli_has_no_implicit_spool_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MAIL_ROOT", raising=False)
    args = parser().parse_args(["status", "--all", "--json"])

    with pytest.raises(StoreError, match="no default spool"):
        run(args)


def test_enabled_tui_can_archive_owned_processing(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    agent = AgentId.parse("codex/operator")
    processing = project / "agents" / agent.kind / agent.native_id / "processing"
    write_message(processing, "done", to="receiver", to_agent=str(agent))
    store = AgentMailStore(spool)
    engine = StatusEngine(store)
    tui = AgentMailTUI(
        engine,
        allow_actions=True,
        operations=MailOperations(store),
        agent=agent,
    )

    tui.keypress("x")
    tui.keypress("d")

    assert store.find_message("done").location.kind is QueueKind.PROCESSING

    tui.keypress("y")

    assert store.find_message("done").location.kind is QueueKind.ARCHIVE


def test_tui_shows_empty_projects_and_navigates_with_vi_keys(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("alpha")  # type: ignore[operator]
    make_project("beta")  # type: ignore[operator]
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    assert tui.selected_project == "alpha"

    tui.keypress("j")

    assert tui.selected_project == "beta"
    assert "0 open" in tui.project_walker[1].original_widget.label
    assert tui.project_walker[1].original_widget.label.startswith("beta")
    assert tui.project_walker[0].attr_map == {None: "quiet"}
    assert tui.project_walker[1].attr_map == {None: "selected"}


def test_tui_message_selection_renders_body_and_guidance(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    message = write_message(project / "inbox", "review", to="receiver")
    message.write_text(
        message.read_text(encoding="utf-8") + "# Review deployment\n\n## Ask\n\nCheck it.\n",
        encoding="utf-8",
    )

    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    detail = tui.detail_walker[0].text
    assert tui.project_walker[0].attr_map == {None: "selected"}
    assert tui.message_walker[0].attr_map == {None: "selected"}
    assert tui.message_walker[0].original_widget.label.startswith("*")
    assert "Review deployment" in detail
    assert "## Ask" in detail
    assert "Needs reply: yes" in detail
    assert "Meaning:" in detail
    assert "Next:" in detail


def test_tui_help_explains_claim_and_filter_menu(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    tui.keypress("?")

    assert "Claim never starts an agent" in tui.detail_walker[0].text

    tui.keypress("f")

    assert "[n] Pending" in tui.detail_walker[0].text
    assert "[o] Long processing" in tui.detail_walker[0].text


def test_tui_traffic_view_is_explicitly_limited_to_open_messages(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    receiver = make_project("receiver")  # type: ignore[operator]
    make_project("sender")  # type: ignore[operator]
    write_message(receiver / "inbox", "flow", to="receiver", **{"from": "sender"})
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    tui.keypress("g")

    traffic = tui.detail_walker[0].text
    assert "sender -> receiver: 1" in traffic
    assert "not historical traffic" in traffic


def test_cli_signs_role_delivery_and_returns_reply_selector(
    make_project: object, spool: Path, tmp_path: Path, capsys: object
) -> None:
    make_project("sender")  # type: ignore[operator]
    make_project("receiver")  # type: ignore[operator]
    agent = AgentId.parse("codex/sender-session")
    MailOperations(AgentMailStore(spool)).role_acquire("sender", "requester", agent)
    draft = tmp_path / "draft.md"
    draft.write_text(
        """---
id: signed-request
thread: deploy
from: sender
to: receiver
to_role: deployer
type: request
status: open
needs_reply: true
---
""",
        encoding="utf-8",
    )
    args = parser().parse_args(
        [
            "--root",
            str(spool),
            "deliver",
            str(draft),
            "--agent-id",
            str(agent),
            "--as-role",
            "requester",
            "--json",
        ]
    )

    assert run(args) == 0
    output = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    delivered = AgentMailStore(spool).find_message("signed-request")
    assert output["event"] == "delivered"
    assert output["needs_reply"] is True
    assert output["reply_selector"] == {"in_reply_to": "signed-request", "type": "reply"}
    assert delivered.from_agent == agent
    assert delivered.from_role == "requester"


def test_cli_context_and_check_use_the_only_owned_role(
    make_project: object, spool: Path, capsys: object
) -> None:
    make_project("receiver")  # type: ignore[operator]
    agent = AgentId.parse("codex/operator")
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "deployer", agent)
    context_args = parser().parse_args(
        [
            "--root",
            str(spool),
            "context",
            "--project",
            "receiver",
            "--agent-id",
            str(agent),
            "--json",
        ]
    )

    assert run(context_args) == 0
    context = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert context["role"] == "deployer"
    assert context["state"] == "selected"

    check_args = parser().parse_args(
        [
            "--root",
            str(spool),
            "check",
            "--mine",
            "--project",
            "receiver",
            "--agent-id",
            str(agent),
            "--json",
        ]
    )
    assert run(check_args) == 0
    checked = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert checked["scope"]["role"] == "deployer"
    assert checked["messages"] == []


def test_cli_exit_releases_the_only_owned_role(
    make_project: object, spool: Path, capsys: object
) -> None:
    make_project("receiver")  # type: ignore[operator]
    agent = AgentId.parse("codex/operator")
    store = AgentMailStore(spool)
    MailOperations(store).role_acquire("receiver", "deployer", agent)
    args = parser().parse_args(
        [
            "--root",
            str(spool),
            "exit",
            "--project",
            "receiver",
            "--agent-id",
            str(agent),
            "--json",
        ]
    )

    assert run(args) == 0
    payload = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert payload["event"] == "role-released"
    assert payload["role"] == "deployer"
    assert payload["state"] == "available"
    assert payload["writable"] is False
    assert store.role_owner("receiver", "deployer") is None


def test_cli_exit_requires_a_role_when_session_owns_several(
    make_project: object, spool: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    agent = AgentId.parse("codex/operator")
    store = AgentMailStore(spool)
    operations = MailOperations(store)
    operations.role_acquire("receiver", "deployer", agent)
    operations.role_acquire("receiver", "reviewer", agent)
    ambiguous = parser().parse_args(
        [
            "--root",
            str(spool),
            "exit",
            "--project",
            "receiver",
            "--agent-id",
            str(agent),
        ]
    )

    with pytest.raises(OperationError, match="multiple roles"):
        run(ambiguous)

    selected = parser().parse_args(
        [
            "--root",
            str(spool),
            "exit",
            "--project",
            "receiver",
            "--agent-id",
            str(agent),
            "--role",
            "reviewer",
        ]
    )
    assert run(selected) == 0
    assert store.role_owner("receiver", "reviewer") is None
    assert store.role_owner("receiver", "deployer") is not None


def test_tui_flags_a_dead_letter_and_explains_it(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    write_message(
        project / "roles" / "reveiwer" / "inbox",
        "typo",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role="reveiwer",
        # Older than the shared message, so it sorts first and is selected.
        delivered_at="2026-08-01T00:00:00+00:00",
    )
    write_message(project / "inbox", "shared", to="receiver")
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    row = tui.message_walker[0]
    assert "(dead letter)" in row.original_widget.label
    assert "!!" in tui.project_walker[0].original_widget.label
    assert "Nothing will ever pick this up" in tui.detail_walker[0].text

    tui.keypress("e")

    assert len(tui.message_walker) == 1
    assert "(dead letter)" in tui.message_walker[0].original_widget.label


def test_tui_labels_an_unowned_templated_role(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    write_message(
        project / "roles" / "reviewer" / "inbox",
        "review-me",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role="reviewer",
    )
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    assert "(unowned, has template)" in tui.message_walker[0].original_widget.label
    assert "wake" not in tui.message_walker[0].original_widget.label
    assert "A role template exists" in tui.detail_walker[0].text


def test_tui_shows_why_a_role_is_misconfigured(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    checkout = tmp_path / "checkout"
    roles = checkout / ".agent-mail" / "roles"
    roles.mkdir(parents=True)
    (roles / "reviewer.yaml").write_text("lifecycle: forever\n", encoding="utf-8")
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    write_message(
        project / "roles" / "reviewer" / "inbox",
        "review-me",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role="reviewer",
    )
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    detail = tui.detail_walker[0].text
    assert "configuration makes it unwakeable" in detail
    reason = next(line for line in detail.splitlines() if line.startswith("Reason:"))
    assert "lifecycle" in reason


def test_tui_header_shows_the_daemon_heartbeat(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))
    assert "waked: not running" in tui.header.text

    (spool / ".agent-mail-waked.yaml").write_text(
        "schema: 1\nlast_pass_at: '2000-01-01T00:00:00Z'\nmax_concurrent_wakes: 3\n",
        encoding="utf-8",
    )
    tui.refresh()

    assert "waked: FAILED" in tui.header.text


def test_tui_header_grades_heartbeat_age_and_shows_pass_errors(
    make_project: object, spool: Path
) -> None:
    make_project("receiver")  # type: ignore[operator]
    fresh = datetime.now(UTC).isoformat()
    (spool / ".agent-mail-waked.yaml").write_text(
        f"schema: 1\nlast_pass_at: '{fresh}'\nmax_concurrent_wakes: 3\n"
        "last_pass: {reaped: 0, woken: 0, failed: 0, suspended: 0, deferred: 0, errors: 2}\n",
        encoding="utf-8",
    )
    tui = AgentMailTUI(
        StatusEngine(AgentMailStore(spool)),
        heartbeat_warn_seconds=3600,
        heartbeat_alarm_seconds=7200,
    )

    assert "waked: ok" in tui.header.text
    assert "in flight 0/3" in tui.header.text
    assert "errors 2" in tui.header.text
    markup = tui.header.get_text()[1]
    assert any(style == "warning" for style, _length in markup)

    tui.heartbeat_warn_seconds = 0
    tui.refresh()
    assert "waked: stale" in tui.header.text


def test_tui_sorts_suspended_mail_before_older_pending_mail(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register("receiver", checkout)
    write_message(
        project / "roles" / "reviewer" / "inbox",
        "older",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role="reviewer",
        delivered_at="2026-08-01T00:00:00+00:00",
    )
    write_message(
        project / "roles" / "qa" / "inbox",
        "suspended",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role="qa",
    )
    MailOperations(AgentMailStore(spool)).role_suspend(
        "receiver", "qa", reason="wakes-per-role-per-hour", detail="12 wakes"
    )
    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    assert "(suspended)" in tui.message_walker[0].original_widget.label
    assert "This role is suspended" in tui.detail_walker[0].text


def test_tui_heartbeat_flags_parse() -> None:
    args = parser().parse_args(["tui", "--heartbeat-warn", "10", "--heartbeat-alarm", "60"])

    assert (args.heartbeat_warn, args.heartbeat_alarm) == (10, 60)
    defaults = parser().parse_args(["tui"])
    assert (defaults.heartbeat_warn, defaults.heartbeat_alarm) == (30, 300)


@pytest.mark.parametrize(
    "flags",
    [
        ["--heartbeat-warn", "-1"],
        ["--heartbeat-alarm", "-5"],
        ["--heartbeat-warn", "300", "--heartbeat-alarm", "30"],
        ["--heartbeat-warn", "60", "--heartbeat-alarm", "60"],
    ],
)
def test_tui_rejects_bad_heartbeat_thresholds(
    flags: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit, match="2"):
        main(["tui", *flags])

    assert "heartbeat" in capsys.readouterr().err


def test_tui_header_counts_woken_owners_in_flight(
    make_project: object, spool: Path, live_process: OwnerProcess
) -> None:
    make_project("receiver")  # type: ignore[operator]
    operations = MailOperations(AgentMailStore(spool))
    operations.role_acquire(
        "receiver", "qa", AgentId.parse("codex/woken"), process=live_process, spawn_token="t"
    )
    (spool / "receiver" / "roles" / "reviewer").mkdir(parents=True)
    operations.wake_begin("receiver", "reviewer", spawn_token="m", trigger="x", ttl_seconds=180)
    (spool / ".agent-mail-waked.yaml").write_text(
        "schema: 1\nlast_pass_at: '2000-01-01T00:00:00Z'\nmax_concurrent_wakes: 3\n",
        encoding="utf-8",
    )

    tui = AgentMailTUI(StatusEngine(AgentMailStore(spool)))

    assert "in flight 2/3" in tui.header.text


def test_dead_letter_guidance_mentions_a_suspended_role() -> None:
    _meaning, next_step = DISPOSITION_GUIDANCE["dead-letter"]

    assert "resume it after adding the template" in next_step


def forwarding_tui(project: Path, spool: Path) -> tuple[AgentMailTUI, AgentMailStore]:
    write_message(
        project / "roles" / "reveiwer" / "inbox",
        "typo",
        protocol=3,
        from_agent="codex/requester",
        to="receiver",
        to_role="reveiwer",
    )
    store = AgentMailStore(spool)
    tui = AgentMailTUI(
        StatusEngine(store),
        allow_actions=True,
        operations=MailOperations(store),
        agent=AgentId.parse("claude/operator"),
    )
    return tui, store


def test_tui_forwards_a_dead_letter_to_a_chosen_role(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    tui, store = forwarding_tui(project, spool)

    tui.keypress("x")
    tui.keypress("f")
    assert "[5] reviewer" in tui.detail_walker[0].text
    tui.keypress("5")
    assert "Forward it to role reviewer." in tui.detail_walker[0].text
    tui.keypress("y")

    assert store.find_message("typo").to_role == "reviewer"


def test_tui_forward_picker_offers_only_real_roles_and_points_past_nine(
    make_project: object, spool: Path, tmp_path: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    tui, store = forwarding_tui(project, spool)
    checkout = tmp_path / "checkout"
    (checkout / ".agent-mail" / "roles").mkdir(parents=True)
    (checkout / ".agent-mail" / "roles" / "alpha.yaml").write_text("{}\n", encoding="utf-8")
    ProjectRegistry(store).register("receiver", checkout)
    (project / "roles" / "alpha").mkdir()
    (project / "roles" / "bare-typo").mkdir()
    operations = MailOperations(store)
    for role in ("owned-1", "owned-2", "owned-3", "owned-4", "owned-5"):
        operations.role_acquire("receiver", role, AgentId.parse(f"codex/{role}"))
    tui.refresh()

    tui.keypress("x")
    tui.keypress("f")
    text = tui.detail_walker[0].text

    assert "[1] alpha" in text
    assert "bare-typo" not in text
    assert "reveiwer" not in text
    # 12 targets (alpha, 6 built-ins, 5 owned); three roles sort past nine.
    assert "[9] product-owner" in text
    assert "] qa" not in text
    assert "3 more: use agent-mail forward typo --to-role <role>" in text


def test_tui_forward_picker_esc_returns_to_actions(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    tui, store = forwarding_tui(project, spool)

    tui.keypress("x")
    tui.keypress("f")
    tui.keypress("esc")

    assert tui.mode == "actions"
    assert store.find_message("typo").to_role == "reveiwer"


def test_tui_forward_picker_falls_back_to_builtin_roles(
    make_project: object, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    tui, store = forwarding_tui(project, spool)

    def unreadable(_project: str) -> list[str]:
        raise PermissionError("roles unreadable")

    monkeypatch.setattr(store, "roles", unreadable)
    tui.keypress("x")
    tui.keypress("f")

    assert tui.mode == "forward"
    assert "reviewer" in tui.detail_walker[0].text


def test_tui_reports_a_refused_forward_without_raising(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    tui, store = forwarding_tui(project, spool)
    # A dead letter still shows as such with a marker, so the refusal comes
    # from the service and must surface as a notice.
    MailOperations(store).wake_begin(
        "receiver", "reveiwer", spawn_token="m", trigger="x", ttl_seconds=180
    )
    tui.refresh()

    tui.keypress("x")
    tui.keypress("f")
    tui.keypress("5")
    tui.keypress("y")

    assert tui.mode == "actions"
    assert "Action failed" in tui.footer.text
    assert store.find_message("typo").to_role == "reveiwer"


def test_tui_forward_is_unavailable_for_owned_role_mail(
    make_project: object, spool: Path, live_process: OwnerProcess
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    tui, store = forwarding_tui(project, spool)
    MailOperations(store).role_acquire(
        "receiver", "reveiwer", AgentId.parse("codex/holder"), process=live_process
    )
    tui.refresh()

    tui.keypress("x")
    tui.keypress("f")

    assert tui.mode == "actions"
    assert store.find_message("typo").to_role == "reveiwer"
