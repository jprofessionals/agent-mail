from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from agent_mail.models import OwnerState
from agent_mail.status import StatusEngine


def unclaimed_roles(engine: StatusEngine, *, projects: set[str] | None = None) -> dict[str, Any]:
    """Return role queues with pending mail and no owner or a dead owner."""
    messages = engine.snapshot(projects=projects)
    grouped: dict[tuple[str, str], list[Any]] = {}
    for message in messages:
        if (
            message.state == "pending"
            and message.expected_role is not None
            and message.owner_state in {OwnerState.NONE.value, OwnerState.DEAD.value}
        ):
            grouped.setdefault((message.project, message.expected_role), []).append(message)
    roles = []
    for (project, role), pending in sorted(grouped.items()):
        pending.sort(key=lambda item: (-item.age_seconds, item.id))
        roles.append(
            {
                "project": project,
                "role": role,
                "address": f"{project}#{role}",
                "pending_count": len(pending),
                "oldest_age_seconds": max(item.age_seconds for item in pending),
                "message_ids": [item.id for item in pending],
            }
        )
    return {
        "schema_version": 1,
        "event": "unclaimed-roles",
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "count": len(roles),
        "roles": roles,
    }
