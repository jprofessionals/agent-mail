from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from time import monotonic
from typing import Any

import urwid

from agent_mail.models import AgentId
from agent_mail.processing import set_processing_paused
from agent_mail.registry import ProjectRegistry
from agent_mail.services import MailOperations, OperationError
from agent_mail.status import StatusEngine
from agent_mail.store import StoreError
from agent_mail.templates import BUILTIN_ROLES, PROJECT_ROLES_DIR, ROLE_NAME_RE

NOTICE_SECONDS = 8.0
STATE_PRIORITY = {
    "unroutable": 0,
    "stuck-processing": 0,
    "pending": 1,
    "processing": 2,
}
STATE_GUIDANCE = {
    "done": ("This message was completed and archived.", "History is read-only."),
    "rejected": ("This message was rejected and archived.", "History is read-only."),
    "archived": ("This message is archived.", "History is read-only."),
    "pending": (
        "This message is waiting in an inbox.",
        "Start an agent in the project or let an eligible agent claim it.",
    ),
    "unroutable": (
        "The routing contract cannot determine a valid recipient.",
        "Inspect the routing error; do not claim around it.",
    ),
    "processing": (
        "An agent or durable role has claimed this message.",
        "Let the current owner finish, release, archive, or hand it off.",
    ),
    "stuck-processing": (
        "This message has been processing for at least one hour.",
        "Confirm whether the owner still expects to finish before intervening.",
    ),
}
STATE_LABELS = {"stuck-processing": "long-processing"}
DISPOSITION_LABELS = {
    "wakeable": "unowned, has template",
    "dead-letter": "dead letter",
    "misconfigured": "misconfigured",
    "waking": "waking",
    "suspended": "suspended",
    "deferred": "deferred",
    "held": "thread held",
}
DISPOSITION_GUIDANCE = {
    "deferred": (
        "Processing is temporarily deferred by a rate limit; this mail stays queued.",
        "Recovery is automatic at the retry time shown in the reason. Do not resend.",
    ),
    "held": (
        "Repeated bursts require operator review of this thread. Other threads can continue.",
        "After review: agent-mail thread resume <thread>.",
    ),
    "owned": (
        "A session holds this role and will pick this up.",
        "Let the role owner claim it.",
    ),
    "wakeable": (
        "No live session holds this role. A role template exists, so a session can be "
        "started for it.",
        "Start a session for the role.",
    ),
    "dead-letter": (
        "No live session holds this role and no template exists. Nothing will ever pick this up.",
        "Forward it to the intended role, or add .agent-mail/roles/<role>.yaml to the project. "
        "If the role is also suspended, resume it after adding the template.",
    ),
    "misconfigured": (
        "The role has a template, but configuration makes it unwakeable.",
        "Fix the reason shown above, or register the checkout: agent-mail project register <path>.",
    ),
    "waking": (
        "The wake daemon has started a session for this role; it has not claimed it yet.",
        "Wait for the session to claim the role. The marker expires after its TTL.",
    ),
    "suspended": (
        "This role is suspended. Nothing wakes it until an operator resumes it.",
        "Check the thread, then: agent-mail role resume <role> --project <project>.",
    ),
}
CRITICAL_DISPOSITIONS = {"dead-letter", "misconfigured", "suspended", "held"}
FRONT_MATTER = re.compile(r"\A---\s*\n.*?\n---(?:\s*\n|\Z)", re.DOTALL)


class AgentMailTUI:
    def __init__(
        self,
        engine: StatusEngine,
        *,
        allow_actions: bool = False,
        operations: MailOperations | None = None,
        agent: AgentId | None = None,
        heartbeat_warn_seconds: int = 30,
        heartbeat_alarm_seconds: int = 300,
    ) -> None:
        self.engine = engine
        self.allow_actions = allow_actions
        self.heartbeat_warn_seconds = heartbeat_warn_seconds
        self.heartbeat_alarm_seconds = heartbeat_alarm_seconds
        self.operations = operations
        self.agent = agent
        self.selected_project: str | None = None
        self.selected_id: str | None = None
        self.filter_state: str | None = None
        self.history = False
        self.pending_paused: bool | None = None
        self.mode = "normal"
        self.pending_action: str | None = None
        self.pending_message_id: str | None = None
        self.forward_targets: list[str] = []
        self.forward_hidden = 0
        self.pending_forward: str | None = None
        self._notice: tuple[str, str, float] | None = None
        self._payload: dict[str, Any] = {}
        self._content_cache: dict[str, tuple[str, str]] = {}

        self.project_walker = urwid.SimpleFocusListWalker([])
        self.message_walker = urwid.SimpleFocusListWalker([])
        self.detail_walker = urwid.SimpleFocusListWalker([])
        self.project_listbox = urwid.ListBox(self.project_walker)
        self.message_listbox = urwid.ListBox(self.message_walker)
        self.detail_listbox = urwid.ListBox(self.detail_walker)
        self.columns = urwid.Columns(
            [
                ("given", 24, urwid.LineBox(self.project_listbox, title="Projects")),
                ("weight", 4, urwid.LineBox(self.message_listbox, title="Messages")),
                ("weight", 6, urwid.LineBox(self.detail_listbox, title="Details")),
            ],
            dividechars=1,
        )
        self.header = urwid.Text("")
        self.footer = urwid.Text("")
        self.frame = urwid.Frame(self.columns, header=self.header, footer=self.footer)
        self.refresh()

    def snapshot(self) -> dict[str, Any]:
        return self.engine.payload(archived=self.history)

    def refresh(self) -> None:
        self._payload = self.snapshot()
        current_paths = {message["path"] for message in self._payload["messages"]}
        self._content_cache = {
            path: content for path, content in self._content_cache.items() if path in current_paths
        }
        projects = [project["project"] for project in self._payload["projects"]]
        if self.selected_project not in projects:
            self.selected_project = next(
                (
                    project["project"]
                    for project in self._payload["projects"]
                    if (project.get("archived", 0) if self.history else project["outstanding"])
                ),
                projects[0] if projects else None,
            )

        self._render_projects()
        visible = self._visible_messages()
        if self.mode == "normal" and self.selected_id not in {message["id"] for message in visible}:
            self.selected_id = visible[0]["id"] if visible else None
        self._render_messages(visible)
        self._render_detail()
        self._render_header()
        self._set_footer_help()
        # urwid's cache lists each Button's parts under Text widgets that all Buttons
        # share and that are never invalidated, so replaced rows would stay alive forever.
        urwid.CanvasCache.clear()

    def _render_projects(self) -> None:
        rows: list[urwid.Widget] = []
        messages = self._payload["messages"]
        for project in self._payload["projects"]:
            name = project["project"]
            project_messages = [message for message in messages if message["project"] == name]
            marker, style = self._project_attention(project_messages)
            inbound = Counter(
                message["sender_project"]
                for message in project_messages
                if message["sender_project"] != name
            )
            flow = ""
            if inbound:
                flow = f" | {len(inbound)} src"
            selected = name == self.selected_project
            count = project.get("archived", 0) if self.history else project["outstanding"]
            label = f"{name}\n{marker} {count} {'archived' if self.history else 'open'}{flow}"
            button = urwid.Button(label, self._select_project, user_data=name, wrap="ellipsis")
            rows.append(urwid.AttrMap(button, "selected" if selected else style, focus_map="focus"))
        if not rows:
            rows.append(urwid.Text("No projects discovered."))
        self.project_walker[:] = rows
        self._focus_project()

    @staticmethod
    def _project_attention(messages: list[dict[str, Any]]) -> tuple[str, str]:
        critical = sum(
            message["state"] in {"unroutable", "stuck-processing"}
            or message.get("disposition") in CRITICAL_DISPOSITIONS
            for message in messages
        )
        pending = sum(message["state"] == "pending" for message in messages)
        processing = sum(message["state"] == "processing" for message in messages)
        if critical:
            return "!!", "critical"
        if pending:
            return "! ", "warning"
        if processing:
            return "> ", "active"
        return "  ", "quiet"

    def _visible_messages(self) -> list[dict[str, Any]]:
        messages = [
            message
            for message in self._payload["messages"]
            if message["project"] == self.selected_project
            and (
                self.filter_state is None
                or (
                    message["age_bucket"] == "stale"
                    if self.filter_state == "stale"
                    else message.get("disposition") == "dead-letter"
                    if self.filter_state == "dead-letter"
                    else message["state"] == self.filter_state
                )
            )
        ]
        return sorted(
            messages,
            key=lambda message: (
                0
                if message.get("disposition") in CRITICAL_DISPOSITIONS
                else STATE_PRIORITY.get(message["state"], 99),
                message["age_seconds"] if self.history else -message["age_seconds"],
                message["id"],
            ),
        )

    def _render_messages(self, messages: list[dict[str, Any]]) -> None:
        rows: list[urwid.Widget] = []
        for message in messages:
            title, _body = self._message_content(message)
            target = message["expected_agent"] or message["expected_role"] or "shared"
            if message.get("disposition") in DISPOSITION_LABELS:
                target = f"{target} ({DISPOSITION_LABELS[message['disposition']]})"
            elif message.get("owner_state") == "dead":
                target = f"{target} (owner dead)"
            selected = message["id"] == self.selected_id
            pointer = "*" if selected else " "
            state = STATE_LABELS.get(message["state"], message["state"])
            label = (
                f"{pointer} [{state}] {title}\n"
                f"  {message['sender_project']} -> {target} · {self._age(message['age_seconds'])}"
            )
            button = urwid.Button(
                label, self._select_message, user_data=message["id"], wrap="ellipsis"
            )
            style = self._message_style(message)
            rows.append(urwid.AttrMap(button, "selected" if selected else style, focus_map="focus"))
        if not rows:
            label = (
                "No matching messages."
                if self.filter_state
                else "No archived messages."
                if self.history
                else "No open messages."
            )
            rows.append(urwid.Text(label))
        self.message_walker[:] = rows
        self._focus_message(messages)

    @staticmethod
    def _message_style(message: dict[str, Any]) -> str:
        state = message["state"]
        if state in {"unroutable", "stuck-processing"}:
            return "critical"
        if message.get("disposition") in CRITICAL_DISPOSITIONS:
            return "critical"
        if state == "pending":
            return "warning"
        if state == "processing":
            return "active"
        return "quiet"

    def _render_detail(self) -> None:
        if self.mode == "help":
            text = self._help_text()
        elif self.mode == "filters":
            text = self._filter_text()
        elif self.mode == "traffic":
            text = self._traffic_text()
        elif self.mode == "actions":
            text = self._action_text()
        elif self.mode == "confirm":
            text = self._confirmation_text()
        elif self.mode == "forward":
            text = self._forward_text()
        elif self.mode == "processing-confirm":
            action = "Pause" if self.pending_paused else "Resume"
            text = (
                f"{action} Agent Mail processing across the entire spool?\n\n"
                "Pause stops new claims, notifications and agent launches.\n"
                "Current work may finish; incoming mail stays queued.\n\n"
                "Press y to confirm or n/Esc to cancel."
            )
        else:
            message = self._selected_message()
            text = self._detail_text(message) if message is not None else self._project_text()
        self.detail_walker[:] = [urwid.Text(text)]

    def _detail_text(self, message: dict[str, Any]) -> str:
        title, body = self._message_content(message)
        target = message["expected_agent"] or message["expected_role"] or "shared"
        meaning, next_step = STATE_GUIDANCE.get(message["state"], ("Unknown state.", "Inspect it."))
        disposition = message.get("disposition")
        if disposition in DISPOSITION_GUIDANCE:
            meaning, next_step = DISPOSITION_GUIDANCE[disposition]
        reply_intent = (
            "unknown"
            if message["needs_reply"] is None
            else "yes"
            if message["needs_reply"]
            else "no"
        )
        lines = [
            title,
            "------------",
            f"State:      {STATE_LABELS.get(message['state'], message['state'])} "
            f"({message['age_bucket']})",
            f"From:       {message['sender_project']}"
            + (f"#{message['sender_role']}" if message["sender_role"] else "")
            + (f"@{message['sender_agent']}" if message["sender_agent"] else ""),
            f"To:         {message['expected_project']} -> {target}",
            f"Thread:     {message['thread']}",
            f"Type:       {message['type'] or 'unknown'}",
            f"Needs reply: {reply_intent}",
            f"Queue:      {message['queue']}",
            f"Handling:   {disposition or 'n/a'}",
            *(
                [f"Reason:     {message['disposition_reason']}"]
                if message.get("disposition_reason")
                else []
            ),
            f"Age:        {self._age(message['age_seconds'])}",
        ]
        feedback = message.get("feedback")
        if isinstance(feedback, dict):
            raw_impacts = feedback.get("impacts")
            impacts = raw_impacts if isinstance(raw_impacts, list) else []
            lines.extend(
                [
                    f"Feedback:   {feedback.get('kind', 'unknown')}",
                    f"Impact:     {', '.join(str(item) for item in impacts) or 'none'}",
                    f"Surface:    {feedback.get('surface', 'unspecified')}",
                    f"Observed:   {feedback.get('observed_agent_mail_version', 'current version')}",
                ]
            )
        if message["processing_age_seconds"] is not None:
            lines.append(f"Claim age:  {self._age(message['processing_age_seconds'])}")
        if message["processing_role"] is not None:
            lines.append(f"Work owner: role {message['processing_role']}")
        if message["claimed_by"] is not None:
            lines.append(f"Claimed by: {message['claimed_by']}")
        if message["role_owner_changed"]:
            lines.append(f"Role owner:  changed to {message['current_role_owner']}")
        if message.get("owner_state") == "dead":
            lines.append("Role owner:  recorded owner is no longer running")
        if message["routing_error"]:
            lines.append(f"Routing:     {message['routing_error']}")
        lines.extend(
            [
                "",
                f"Meaning: {meaning}",
                f"Next:    {next_step}",
                "",
                "Message",
                "-------",
                body or "(No message body.)",
                "",
                f"Path: {message['path']}",
            ]
        )
        return "\n".join(lines)

    def _project_text(self) -> str:
        if self.selected_project is None:
            return "No project selected."
        project = next(
            item for item in self._payload["projects"] if item["project"] == self.selected_project
        )
        return (
            f"{self.selected_project}\n"
            "------------\n"
            f"{project.get('archived', 0) if self.history else project['outstanding']} "
            f"{'archived' if self.history else 'open'} messages.\n\n"
            "Select a message to inspect its routing, state and body.\n"
            "Press g for the open-message communication view."
        )

    def _help_text(self) -> str:
        actor = str(self.agent) if self.allow_actions and self.agent else "read-only"
        return f"""Help
====
Acting as: {actor}

Navigation
  Up/Down or j/k   move within Projects or Messages
  Left/Right, Tab  change pane
  Enter            move from project to messages to details
  Mouse click      select a project or message
  g                open-message communication flows
  h                toggle open mail / read-only archive history
  P                pause/resume new processing across the spool (confirmation)
  f                filters with explanations
  ?                toggle this help
  q                quit

States
  !! red     unroutable, stuck processing, dead letter or misconfigured
  !  yellow  pending inbox work
  >  blue    processing

Actions
  x or Enter in Details opens the action menu when actions are enabled.
  Claim never starts an agent. Role-addressed mail moves into its durable role
  processing queue; shared and direct mail default to the exact agent shown.
  Takeover and Done require confirmation.
"""

    def _filter_text(self) -> str:
        if self.history:
            return (
                "History filters\n---------------\n"
                "[a] All archived mail\n[d] Done\n[r] Rejected\n[s] Stale\n\n"
                "Press Esc to cancel without changing the current filter."
            )
        return """Filters
-------
[a] All                  remove the filter
[n] Pending              waiting in an inbox
[r] Unroutable           invalid or unresolved routing
[s] Stale                at least one hour old
[p] Processing           claimed for less than one hour
[o] Long processing      claimed for at least one hour
[e] Dead letters         no live owner and no template; nothing will pick these up

Press Esc to cancel without changing the current filter.
"""

    def _traffic_text(self) -> str:
        counts = Counter(
            (message["sender_project"], message["project"])
            for message in self.engine.payload()["messages"]
            if message["sender_project"] != message["project"]
        )
        lines = [
            "Open-message communication",
            "==========================",
            "This counts current open messages, not historical traffic.",
            "",
        ]
        if counts:
            for (sender, receiver), count in sorted(
                counts.items(), key=lambda item: (-item[1], item[0])
            ):
                lines.append(f"{sender} -> {receiver}: {count}")
        else:
            lines.append("No cross-project open messages.")
        lines.extend(["", "Press g or Esc to return."])
        return "\n".join(lines)

    def _action_text(self) -> str:
        message = self._action_message()
        if message is None:
            return (
                f"Message {self.pending_message_id or 'unknown'} is no longer available.\n\n"
                "Press Esc to return."
            )
        lines = [
            f"Actions for {message['id']}",
            "------------",
            f"Acting as: {self.agent}",
            "",
        ]
        for key, (name, consequence, available, reason) in self._action_options(message).items():
            availability = "" if available else f" [unavailable: {reason}]"
            lines.extend([f"[{key}] {name}{availability}", f"    {consequence}"])
        lines.extend(["", "Press Esc to cancel. Nothing happens until you choose an action."])
        return "\n".join(lines)

    def _confirmation_text(self) -> str:
        message = self._action_message()
        action = self.pending_action or "action"
        message_id = self.pending_message_id or "unknown"
        consequence = {
            "d": "Mark it done and move it to its agent or role archive.",
            "t": "Override its exact-agent owner and move it to this agent's processing queue.",
            "f": f"Forward it to role {self.pending_forward}.",
        }.get(action, "Apply the selected action.")
        availability = (
            "\nThe message is no longer available; confirmation will be rejected.\n"
            if message is None
            else ""
        )
        return (
            f"Confirm {action}\n"
            f"{'=' * (8 + len(action))}\n"
            f"Message: {message_id}\n"
            f"Agent:   {self.agent}\n\n"
            f"{consequence}\n"
            f"{availability}\n"
            "Press y to confirm or n/Esc to cancel."
        )

    def _action_options(self, message: dict[str, Any]) -> dict[str, tuple[str, str, bool, str]]:
        actor = str(self.agent) if self.agent else ""
        paused = self._payload.get("processing", {}).get("paused", False)
        queue = message["queue"]
        role_processing = queue.startswith("processing:role:")
        own_processing = queue == f"processing:{actor}" or (
            role_processing and message["current_role_owner"] == actor
        )
        role_claimable = queue.startswith("role:") and message["current_role_owner"] == actor
        claimable = (
            not queue.startswith("processing:")
            and message["routing_error"] is None
            and (
                role_claimable
                if queue.startswith("role:")
                else message["expected_agent"] in {None, actor}
            )
        )
        takeover = (queue.startswith("agent:") and message["expected_agent"] != actor) or (
            queue.startswith("processing:") and not role_processing and not own_processing
        )
        return {
            "c": (
                f"Claim for {actor}",
                "Move atomically to the role or agent processing queue; no agent is spawned.",
                claimable and not paused,
                "processing is paused" if paused else "message is not routed to this agent",
            ),
            "l": (
                "Release",
                "Return this agent- or role-owned item to its exact source queue.",
                own_processing,
                "only the processing owner can release",
            ),
            "d": (
                "Done",
                "Set status done and move processing work to its owner archive.",
                own_processing,
                "only the processing owner can archive",
            ),
            "t": (
                f"Take over as {actor}",
                "Explicitly replace a foreign owner; confirmation required.",
                takeover and not paused,
                "processing is paused"
                if paused
                else "takeover applies only to foreign direct or processing mail",
            ),
            "f": (
                "Forward to role",
                "Redirect this pending role mail to another role; the redirect is recorded.",
                queue.startswith("role:")
                and message.get("disposition") not in {None, "owned", "waking", "deferred", "held"},
                "only unowned pending role mail can be forwarded",
            ),
        }

    def keypress(self, key: str) -> bool:
        if self.mode == "processing-confirm":
            if key == "y" and self.pending_paused is not None:
                try:
                    set_processing_paused(
                        self.engine.store.root, self.pending_paused, changed_by=str(self.agent)
                    )
                except (StoreError, OSError) as error:
                    self._show_notice("error", str(error))
                self.pending_paused = None
                self.mode = "normal"
                self.refresh()
            elif key in {"n", "esc"}:
                self.pending_paused = None
                self.mode = "normal"
                self.refresh()
            return True
        if self.mode == "confirm":
            if key == "y" and self.pending_action is not None:
                self._perform_action(self.pending_action)
            elif key in {"n", "esc"}:
                self.mode = "actions"
                self.pending_action = None
                self._render_detail()
            return True
        if self.mode == "forward":
            if key.isdigit() and 1 <= int(key) <= len(self.forward_targets):
                self.pending_forward = self.forward_targets[int(key) - 1]
                self.pending_action = "f"
                self.mode = "confirm"
                self._render_detail()
            elif key == "esc":
                self.mode = "actions"
                self.pending_forward = None
                self._render_detail()
            return True
        if self.mode == "actions" and key in {"c", "l", "d", "t", "f"}:
            message = self._action_message()
            if message is None:
                self._show_notice(
                    "error",
                    f"Message {self.pending_message_id or 'unknown'} is no longer available.",
                )
                return True
            option = self._action_options(message)[key]
            if not option[2]:
                self._show_notice("error", f"Action unavailable: {option[3]}")
            elif key == "f":
                self._open_forward(message)
            elif key in {"d", "t"}:
                self.pending_action = key
                self.mode = "confirm"
                self._render_detail()
            else:
                self._perform_action(key)
            return True
        if key == "esc" and self.mode != "normal":
            self.mode = "normal"
            self.pending_action = None
            self.pending_message_id = None
            self._render_detail()
            self._set_footer_help()
            return True
        if key == "?":
            self.pending_action = None
            self.pending_message_id = None
            self.mode = "normal" if self.mode == "help" else "help"
            self._render_detail()
            return True
        if key == "P":
            if not self.allow_actions or self.agent is None:
                self._show_notice(
                    "error", "Read-only. Restart with --allow-actions and an exact --agent-id."
                )
                return True
            self.pending_paused = not self._payload["processing"]["paused"]
            self.mode = "processing-confirm"
            self.columns.focus_position = 2
            self._render_detail()
            return True
        if key == "h":
            self.history = not self.history
            self.filter_state = None
            self.pending_action = self.pending_message_id = self.selected_id = None
            self.mode = "normal"
            self.refresh()
            return True
        if key == "f":
            self.pending_action = None
            self.pending_message_id = None
            self.mode = "filters"
            self._render_detail()
            return True
        if key == "g":
            self.pending_action = None
            self.pending_message_id = None
            self.mode = "normal" if self.mode == "traffic" else "traffic"
            self._render_detail()
            return True
        mapping = {
            "a": None,
            "n": "pending",
            "r": "unroutable",
            "s": "stale",
            "p": "processing",
            "o": "stuck-processing",
            "e": "dead-letter",
        }
        if self.history:
            mapping = {"a": None, "d": "done", "r": "rejected", "s": "stale"}
        if key in mapping:
            self.filter_state = mapping[key]
            self.mode = "normal"
            self.pending_action = None
            self.pending_message_id = None
            self.refresh()
            return True
        if key in {"tab", "shift tab", "left", "right"}:
            self._change_pane(key)
            return True
        if key in {"up", "down", "j", "k", "home", "end"}:
            return self._move_selection(key)
        if key == "enter":
            if self.columns.focus_position == 0:
                self.columns.focus_position = 1
            elif self.columns.focus_position == 1:
                self.columns.focus_position = 2
            else:
                self._open_actions()
            return True
        if key == "x":
            self._open_actions()
            return True
        if key in {"c", "l", "d", "t"}:
            self._show_notice("error", "Open the explained action menu with x first.")
            return True
        return False

    def _open_actions(self) -> None:
        if self.history:
            self._show_notice("error", "History is read-only. Press h to return to open mail.")
            return
        if not self.allow_actions:
            self._show_notice(
                "error", "Read-only. Restart with --allow-actions and an exact --agent-id."
            )
            return
        if self.operations is None or self.agent is None or self.selected_id is None:
            self._show_notice("error", "Actions require a selected message and agent identity.")
            return
        self.mode = "actions"
        self.pending_action = None
        self.pending_message_id = self.selected_id
        self.columns.focus_position = 2
        self._render_detail()

    def _open_forward(self, message: dict[str, Any]) -> None:
        current = message["queue"].removeprefix("role:")
        targets = sorted(self._forward_candidates(message["project"]) - {current})
        self.forward_targets = targets[:9]
        self.forward_hidden = len(targets) - len(self.forward_targets)
        self.pending_forward = None
        self.mode = "forward"
        self._render_detail()

    def _forward_candidates(self, project: str) -> set[str]:
        """Built-in roles plus spool roles that are real: templated or owned.

        A bare role directory, such as one a typo'd address left behind, is
        not a destination worth offering.
        """
        candidates = set(BUILTIN_ROLES)
        store = self.engine.store
        try:
            roles = store.roles(project)
        except OSError:
            return candidates
        try:
            registered = ProjectRegistry(store).projects().get(project)
        except (StoreError, OSError):
            registered = None
        templates = registered.checkout / PROJECT_ROLES_DIR if registered else None
        for role in roles:
            if ROLE_NAME_RE.fullmatch(role) is None:
                continue
            try:
                owned = (store.root / project / "roles" / role / "owner.yaml").is_file()
                templated = templates is not None and (templates / f"{role}.yaml").is_file()
            except OSError:
                continue
            if owned or templated:
                candidates.add(role)
        return candidates

    def _forward_text(self) -> str:
        lines = ["Forward to role", "---------------", ""]
        lines += [f"[{n}] {role}" for n, role in enumerate(self.forward_targets, start=1)]
        if self.forward_hidden:
            lines += [
                "",
                f"{self.forward_hidden} more: use agent-mail forward "
                f"{self.pending_message_id} --to-role <role>",
            ]
        lines += ["", "Press a number to choose, or Esc to go back."]
        return "\n".join(lines)

    def _perform_action(self, key: str) -> None:
        target_id = self.pending_message_id
        if self.operations is None or self.agent is None or target_id is None:
            self._show_notice("error", "Actions require an explicit agent identity.")
            return
        if self._action_message() is None:
            missing_id = target_id
            self.mode = "normal"
            self.pending_action = None
            self.pending_message_id = None
            self.refresh()
            self._show_notice("error", f"Message {missing_id} is no longer available.")
            return
        action_name = {
            "c": "Claimed",
            "l": "Released",
            "d": "Archived",
            "t": "Taken over",
            "f": "Forwarded",
        }[key]
        try:
            if key == "c":
                self.operations.claim(target_id, self.agent)
            elif key == "t":
                self.operations.takeover(target_id, self.agent, approved=True)
            elif key == "l":
                self.operations.release(target_id, self.agent)
            elif key == "f" and self.pending_forward is not None:
                self.operations.forward(target_id, self.pending_forward, self.agent)
            elif key == "d":
                self.operations.archive(target_id, self.agent)
            else:
                raise OperationError("no action selected")
        except (StoreError, OSError) as error:
            # OperationError is a StoreError; an unreadable owner or queue file
            # must be reported, never crash the TUI.
            self._show_notice("error", f"Action failed: {error}")
            self.mode = "actions"
            self.pending_action = None
            self.pending_forward = None
            self._render_detail()
            return
        self.mode = "normal"
        self.pending_action = None
        self.pending_forward = None
        self.pending_message_id = None
        self._notice = None
        self.refresh()
        self._show_notice("success", f"{action_name} successfully.")

    def _change_pane(self, key: str) -> None:
        current = self.columns.focus_position
        target = (current + 1) % 3 if key in {"right", "tab"} else (current - 1) % 3
        self.columns.focus_position = target

    def _move_selection(self, key: str) -> bool:
        pane = self.columns.focus_position
        if pane == 2:
            return False
        walker = self.project_walker if pane == 0 else self.message_walker
        selectable = [index for index, widget in enumerate(walker) if widget.selectable()]
        if not selectable:
            return True
        current = walker.focus if walker.focus in selectable else selectable[0]
        position = selectable.index(current)
        if key in {"up", "k"}:
            position = max(0, position - 1)
        elif key in {"down", "j"}:
            position = min(len(selectable) - 1, position + 1)
        elif key == "home":
            position = 0
        else:
            position = len(selectable) - 1
        walker.set_focus(selectable[position])
        if pane == 0:
            project = self._payload["projects"][position]["project"]
            self.selected_project = project
            self.selected_id = None
            self.mode = "normal"
            self.refresh()
        else:
            messages = self._visible_messages()
            self.selected_id = messages[position]["id"]
            self.mode = "normal"
            self._render_detail()
        return True

    def _select_project(self, _button: urwid.Button, project: str) -> None:
        self.selected_project = project
        self.selected_id = None
        self.mode = "normal"
        self.refresh()

    def _select_message(self, _button: urwid.Button, message_id: str) -> None:
        self.selected_id = message_id
        self.mode = "normal"
        self._render_detail()

    def _focus_project(self) -> None:
        names = [project["project"] for project in self._payload["projects"]]
        if self.selected_project in names:
            self.project_walker.set_focus(names.index(self.selected_project))

    def _focus_message(self, messages: list[dict[str, Any]]) -> None:
        ids = [message["id"] for message in messages]
        if self.selected_id in ids:
            self.message_walker.set_focus(ids.index(self.selected_id))

    def _selected_message(self) -> dict[str, Any] | None:
        return next(
            (
                message
                for message in self._payload.get("messages", [])
                if message["id"] == self.selected_id
            ),
            None,
        )

    def _action_message(self) -> dict[str, Any] | None:
        return next(
            (
                message
                for message in self._payload.get("messages", [])
                if message["id"] == self.pending_message_id
            ),
            None,
        )

    def _message_content(self, message: dict[str, Any]) -> tuple[str, str]:
        path_value = message["path"]
        if path_value in self._content_cache:
            return self._content_cache[path_value]
        path = Path(path_value)
        try:
            resolved = path.resolve()
            resolved.relative_to(self.engine.store.root)
            text = resolved.read_text(encoding="utf-8")
        except (OSError, ValueError):
            result = (message["id"], "(Message file moved while refreshing.)")
            return result
        body = FRONT_MATTER.sub("", text, count=1).strip()
        try:
            parsed = self.engine.store.find_message(message["id"])
            subject = (parsed.raw or {}).get("subject")
        except StoreError:
            subject = None
        title = next(
            (line.lstrip("#").strip() for line in body.splitlines() if line.startswith("#")),
            subject if isinstance(subject, str) else message["id"],
        )
        result = (title, body)
        self._content_cache[path_value] = result
        return result

    def _render_header(self) -> None:
        filter_label = self.filter_state or "all"
        actor = (
            f" | acting as {self.agent}" if self.allow_actions and self.agent else " | read-only"
        )
        markup: list[tuple[str, str]] = [
            (
                "header",
                f" agent-mail | {'history' if self.history else 'open mail'} "
                f"| filter: {filter_label}{actor} ",
            ),
            self._waked_markup(),
        ]
        processing = self._payload.get("processing", {})
        if processing.get("paused"):
            markup.append(("warning", " PAUSED "))
            if processing.get("reason"):
                markup.append(("critical", f" {processing['reason']} "))
        errors = self._pass_errors()
        if errors:
            markup.append(("warning", f" errors {errors} "))
        self.header.set_text(markup)

    def _waked_markup(self) -> tuple[str, str]:
        waked = self._payload.get("waked") or {}
        heartbeat = waked.get("heartbeat")
        age = waked.get("heartbeat_age_seconds")
        if heartbeat is None or age is None:
            state, style = "not running", "warning"
        elif age >= self.heartbeat_alarm_seconds:
            state, style = f"FAILED, last pass {self._age(age)} ago", "critical"
        elif age >= self.heartbeat_warn_seconds:
            state, style = f"stale, last pass {self._age(age)} ago", "warning"
        else:
            state, style = f"ok, last pass {self._age(age)} ago", "active"
        cap = heartbeat.get("max_concurrent_wakes", "?") if isinstance(heartbeat, dict) else "?"
        text = (
            f" waked: {state} | woken today {waked.get('woken_today', 0)}"
            f" | in flight {waked.get('in_flight', 0)}/{cap}"
            f" | suspended {len(waked.get('suspended', []))} "
        )
        return style, text

    def _pass_errors(self) -> int:
        heartbeat = (self._payload.get("waked") or {}).get("heartbeat")
        last_pass = heartbeat.get("last_pass") if isinstance(heartbeat, dict) else None
        errors = last_pass.get("errors") if isinstance(last_pass, dict) else None
        return errors if isinstance(errors, int) and not isinstance(errors, bool) else 0

    def _set_footer_help(self) -> None:
        if self._notice is not None:
            style, message, expires_at = self._notice
            if monotonic() < expires_at:
                self.footer.set_text((style, message))
                return
            self._notice = None
        action = " | x actions | c config" if self.allow_actions else ""
        self.footer.set_text(
            " Tab pane | arrows/jk move | Enter inspect | f filters "
            f"| h history | P pause/resume | g flows | ? help{action} | q quit "
        )

    def _show_notice(self, style: str, message: str) -> None:
        self._notice = (style, message, monotonic() + NOTICE_SECONDS)
        self.footer.set_text((style, message))

    @staticmethod
    def _age(seconds: int) -> str:
        if seconds < 60:
            return f"{seconds}s"
        if seconds < 3600:
            return f"{seconds // 60}m"
        if seconds < 86400:
            return f"{seconds // 3600}h"
        return f"{seconds // 86400}d"

    def run(self) -> None:
        palette = [
            ("header", "white,bold", "dark blue"),
            ("selected", "white,bold", "dark blue"),
            ("focus", "black,bold", "light gray"),
            ("critical", "light red,bold", ""),
            ("warning", "yellow,bold", ""),
            ("active", "light blue", ""),
            ("quiet", "default", ""),
            ("error", "light red,bold", ""),
            ("success", "light green,bold", ""),
        ]

        def input_filter(keys: list[str], raw: list[int]) -> list[str]:
            del raw
            remaining: list[str] = []
            for key in keys:
                if key == "q":
                    raise urwid.ExitMainLoop
                if key == "c" and self.allow_actions and self.mode == "normal":
                    loop.screen.stop()
                    try:
                        self.engine.store.config.edit()
                        self._show_notice("success", "Configuration updated")
                    except (OSError, ValueError) as error:
                        self._show_notice("error", str(error))
                    finally:
                        loop.screen.start()
                        self.refresh()
                        loop.draw_screen()
                    continue
                if not self.keypress(key):
                    remaining.append(key)
            return remaining

        loop = urwid.MainLoop(self.frame, palette=palette, input_filter=input_filter)

        def refresh(_loop: urwid.MainLoop, _data: object) -> None:
            self.refresh()
            _loop.set_alarm_in(5.0, refresh)

        loop.set_alarm_in(5.0, refresh)
        loop.run()
