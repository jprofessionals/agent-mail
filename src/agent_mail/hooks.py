from __future__ import annotations

import json
import os
import shlex
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, TextIO

from agent_mail.config import Configuration
from agent_mail.models import AgentId
from agent_mail.notifications import unclaimed_roles
from agent_mail.session import MailboxScope, resolve_project, session_context, wait_for_mail
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore, StoreError
from agent_mail.wait_budget import parse_wait_budget

# The hook cannot wake the session, so a reply later than a working session is
# better surfaced by SessionStart or the wake daemon. The client hook timeout
# sits a little above this so Agent Mail, not a kill, ends the wait.
REPLY_WAIT_TIMEOUT_SECONDS = 5400.0
REPLY_WAIT_TIMEOUT_VARIABLE = "AGENT_MAIL_REPLY_WAIT_TIMEOUT"


def reply_wait_timeout(environment: Mapping[str, str]) -> float | None:
    value = environment.get(REPLY_WAIT_TIMEOUT_VARIABLE)
    if not value:
        return REPLY_WAIT_TIMEOUT_SECONDS
    try:
        return parse_wait_budget(value)
    except ValueError as error:
        raise ValueError(f"{REPLY_WAIT_TIMEOUT_VARIABLE}: {error}") from None


def run_session_start_hook(client: str, input_stream: TextIO, output_stream: TextIO) -> int:
    hook_input = json.load(input_stream)
    if not isinstance(hook_input, dict):
        return 0
    try:
        root_value = Configuration().spool()
    except ValueError:
        return 0
    session_id = hook_input.get("session_id")
    cwd = hook_input.get("cwd")
    if not root_value or not isinstance(session_id, str) or not session_id:
        return 0
    try:
        store = AgentMailStore(Path(root_value))
        working_directory = Path(cwd) if isinstance(cwd, str) else Path.cwd()
        project = resolve_project(None, cwd=working_directory, store=store)
        if project not in store.projects():
            return 0
        # The client names its own session. AGENT_MAIL_AGENT_ID here is usually
        # inherited from an orchestrator that launched this session from its shell.
        agent = AgentId.parse(f"{client}/{session_id}")
        cli_identity_persisted = _persist_cli_identity(client, agent)
        context = session_context(store, project, agent).payload()
        engine = StatusEngine(store)
        unclaimed = unclaimed_roles(engine, projects={project})["roles"]
        pending = _pending_session_mail(
            engine,
            project,
            agent,
            tuple(context["owned_roles"]),
        )
        summary = {
            "project": project,
            "agent": str(agent),
            "cli_identity_persisted": cli_identity_persisted,
            "owned_roles": context["owned_roles"],
            **pending,
            "unclaimed_roles_with_mail": unclaimed,
        }
        additional = (
            "Agent Mail startup summary (no role was acquired): "
            + json.dumps(summary, sort_keys=True)
            + ". Invoke the agent-mail skill to select/listen on a role."
        )
    except (StoreError, ValueError):
        return 0
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": additional,
            }
        },
        output_stream,
        sort_keys=True,
    )
    output_stream.write("\n")
    return 0


def _persist_cli_identity(client: str, agent: AgentId) -> bool:
    if client != "claude":
        return False
    environment_file = os.environ.get("CLAUDE_ENV_FILE")
    if not environment_file:
        return False
    try:
        with Path(environment_file).open("a", encoding="utf-8") as output:
            output.write(f"export AGENT_MAIL_AGENT_ID={shlex.quote(str(agent))}\n")
    except OSError:
        return False
    return True


def _pending_session_mail(
    engine: StatusEngine,
    project: str,
    agent: AgentId,
    owned_roles: tuple[str, ...],
) -> dict[str, Any]:
    pending = [
        message for message in engine.snapshot(projects={project}) if message.state == "pending"
    ]
    owned_role_mail = []
    for role in owned_roles:
        message_ids = sorted(message.id for message in pending if message.queue == f"role:{role}")
        if message_ids:
            owned_role_mail.append(
                {
                    "address": f"{project}#{role}",
                    "pending_count": len(message_ids),
                    "message_ids": message_ids,
                }
            )
    exact_ids = sorted(message.id for message in pending if message.queue == f"agent:{agent}")
    exact_mail = (
        {
            "address": f"{project}@{agent}",
            "pending_count": len(exact_ids),
            "message_ids": exact_ids,
        }
        if exact_ids
        else None
    )
    return {"owned_role_mail": owned_role_mail, "exact_mail": exact_mail}


def run_reply_wait_hook(client: str, input_stream: TextIO, output_stream: TextIO) -> int:
    hook_input = json.load(input_stream)
    if not isinstance(hook_input, dict) or not _is_delivery_tool_call(hook_input):
        return 0
    delivery = next(_delivery_payloads(hook_input.get("tool_response")), None)
    if delivery is None or delivery.get("needs_reply") is not True:
        return 0
    try:
        root = Path(_required_string(delivery, "root"))
        store = AgentMailStore(root)
        parent = store.find_message(_required_string(delivery, "id"))
        if parent.from_agent is None:
            return 0
        if (
            not parent.needs_reply
            or str(parent.path) != _required_string(delivery, "path")
            or str(parent.from_agent) != _required_string(delivery, "from_agent")
        ):
            return 0
        timeout = reply_wait_timeout(os.environ)
        scope = MailboxScope(parent.from_project, parent.from_agent, parent.from_role)
        event = wait_for_mail(
            StatusEngine(store),
            scope,
            reply_to=parent.id,
            message_type="reply",
            timeout_seconds=timeout,
        )
        if event["event"] == "mail-wait-timeout":
            context = (
                f"Agent Mail stopped a background wait for a reply to {parent.id} after "
                f"{timeout:g} seconds without waking the session. The reply is still "
                "outstanding; check the mailbox before relying on it."
            )
        else:
            context = (
                f"Agent Mail received a reply while the {client} client owned a background "
                "wait. This did not start a turn. Inspect and handle the message described "
                f"by this machine-readable event: {json.dumps(event, sort_keys=True)}"
            )
    except (StoreError, ValueError) as error:
        context = f"Agent Mail stopped a background reply wait without waking the session: {error}"
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": context,
            }
        },
        output_stream,
        sort_keys=True,
    )
    output_stream.write("\n")
    return 0


def _is_delivery_tool_call(hook_input: Mapping[str, Any]) -> bool:
    if hook_input.get("hook_event_name") != "PostToolUse":
        return False
    tool_input = hook_input.get("tool_input")
    return any(
        "agent-mail" in value and any(command in value for command in ("deliver", "send", "reply"))
        for value in _strings(tool_input)
    )


def _delivery_payloads(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        if value.get("schema_version") == 1 and value.get("event") == "delivered":
            yield value
        for child in value.values():
            yield from _delivery_payloads(child)
    elif isinstance(value, list):
        for child in value:
            yield from _delivery_payloads(child)
    elif isinstance(value, str):
        decoder = json.JSONDecoder()
        for index, character in enumerate(value[:1_000_000]):
            if character != "{":
                continue
            try:
                parsed, _ = decoder.raw_decode(value, index)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                yield from _delivery_payloads(parsed)


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def _required_string(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"delivery hook payload is missing {key}")
    return value
