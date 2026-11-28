from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from agent_mail.hooks import REPLY_WAIT_TIMEOUT_SECONDS, reply_wait_timeout, run_reply_wait_hook
from agent_mail.models import AgentId
from agent_mail.services import MailOperations
from agent_mail.store import AgentMailStore
from tests.test_status import write_message

OWNER = AgentId.parse("codex/owner")


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_hook_template_is_async_and_never_requests_a_wake(client: str) -> None:
    path = Path(__file__).parents[1] / "adapters" / f"{client}-hooks.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    hook = payload["hooks"]["PostToolUse"][0]["hooks"][0]

    assert hook["async"] is True
    assert "asyncRewake" not in hook
    command = " ".join((hook.get("command", ""), *hook.get("args", [])))
    assert "reply-wait" in command
    # Agent Mail ends the wait itself and reports it; the client kill is a backstop.
    assert REPLY_WAIT_TIMEOUT_SECONDS < hook["timeout"] <= REPLY_WAIT_TIMEOUT_SECONDS + 600

    startup = payload["hooks"]["SessionStart"][0]["hooks"][0]
    startup_command = " ".join((startup.get("command", ""), *startup.get("args", [])))
    assert "session-start" in startup_command
    assert startup.get("async", False) is False
    assert "asyncRewake" not in startup


def reply_expected_delivery(make_project: object, spool: Path) -> dict[str, object]:
    make_project("sender")  # type: ignore[operator]
    receiver = make_project("receiver")  # type: ignore[operator]
    MailOperations(AgentMailStore(spool)).role_acquire("sender", "requester", OWNER)
    parent_path = write_message(
        receiver / "inbox",
        "parent",
        protocol=3,
        **{"from": "sender"},
        to="receiver",
        from_agent=str(OWNER),
        from_role="requester",
        needs_reply=True,
    ).resolve()
    return {
        "schema_version": 1,
        "event": "delivered",
        "root": str(spool),
        "id": "parent",
        "path": str(parent_path),
        "from_agent": str(OWNER),
        "needs_reply": True,
    }


def run_hook(
    delivery: dict[str, object], monkeypatch: pytest.MonkeyPatch, event: str
) -> tuple[dict[str, object], str]:
    observed: dict[str, object] = {}

    def fake_wait(_engine: object, scope: object, **filters: object) -> dict[str, object]:
        observed["scope"] = scope
        observed.update(filters)
        return {"schema_version": 1, "event": event, "message": {"id": "reply"}}

    monkeypatch.setattr("agent_mail.hooks.wait_for_mail", fake_wait)
    hook_input = {
        "hook_event_name": "PostToolUse",
        "tool_input": {"command": "agent-mail deliver draft.md --json"},
        "tool_response": {"output": f"completed\n{json.dumps(delivery)}\n"},
    }
    output = io.StringIO()

    assert run_reply_wait_hook("codex", io.StringIO(json.dumps(hook_input)), output) == 0
    context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
    return observed, context


def test_async_hook_waits_only_for_verified_reply_expected_delivery(
    make_project: object,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_MAIL_REPLY_WAIT_TIMEOUT", raising=False)
    delivery = reply_expected_delivery(make_project, spool)

    observed, context = run_hook(delivery, monkeypatch, "mail-arrived")

    assert observed["reply_to"] == "parent"
    assert observed["message_type"] == "reply"
    assert observed["timeout_seconds"] == 5400
    assert observed["scope"].role == "requester"  # type: ignore[union-attr]
    assert "did not start a turn" in context


def test_async_hook_reports_a_reply_that_did_not_arrive_in_time(
    make_project: object,
    spool: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_MAIL_REPLY_WAIT_TIMEOUT", "3h")
    delivery = reply_expected_delivery(make_project, spool)

    observed, context = run_hook(delivery, monkeypatch, "mail-wait-timeout")

    assert observed["timeout_seconds"] == 10800
    assert "reply to parent after 10800 seconds" in context
    assert "still outstanding" in context


def test_reply_wait_timeout_is_configurable() -> None:
    assert reply_wait_timeout({}) == REPLY_WAIT_TIMEOUT_SECONDS
    assert reply_wait_timeout({"AGENT_MAIL_REPLY_WAIT_TIMEOUT": "20m"}) == 1200
    assert reply_wait_timeout({"AGENT_MAIL_REPLY_WAIT_TIMEOUT": "off"}) is None
    with pytest.raises(ValueError, match="AGENT_MAIL_REPLY_WAIT_TIMEOUT"):
        reply_wait_timeout({"AGENT_MAIL_REPLY_WAIT_TIMEOUT": "later"})


def test_async_hook_ignores_delivery_that_does_not_expect_reply() -> None:
    hook_input = {
        "hook_event_name": "PostToolUse",
        "tool_input": {"command": "agent-mail deliver draft.md --json"},
        "tool_response": {
            "output": json.dumps({"schema_version": 1, "event": "delivered", "needs_reply": False})
        },
    }
    output = io.StringIO()

    assert run_reply_wait_hook("claude", io.StringIO(json.dumps(hook_input)), output) == 0
    assert output.getvalue() == ""
