"""The CLI's 10-minute wait budget per session.

Each `agent-mail wait` is a separate process, so a session that re-arms waits
in a loop is invisible to any one of them. The running total lives in the
spool instead. The budget is charged when a wait starts, so a harness that
kills the process mid-wait still pays for the time it waited.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_mail.models import AgentId
from agent_mail.store import PATH_COMPONENT_RE, AgentMailStore, StoreError

WAIT_BUDGET_SECONDS = 600.0
# The operator raises or lifts the budget for sessions that legitimately wait
# long, for example on a slow build or a human reviewer.
WAIT_BUDGET_VARIABLE = "AGENT_MAIL_WAIT_BUDGET"
UNLIMITED = frozenset({"off", "none", "unlimited"})
UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
# A session that has not waited for this long is on a new task, not in a loop.
BUDGET_RESET_AFTER_SECONDS = 1800.0
BUDGET_DIRECTORY = ".agent-mail-wait-budget"


def parse_wait_budget(value: str) -> float | None:
    """Read a budget such as 600, 90s, 10m, 2h or off; None means unlimited."""
    text = value.strip().lower()
    if text in UNLIMITED:
        return None
    scale = UNIT_SECONDS.get(text[-1:])
    try:
        number = float(text[:-1] if scale is not None else text) * (scale or 1.0)
    except ValueError:
        raise ValueError(f"not a duration such as 600, 10m, 2h or off: {value!r}") from None
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"must be a finite, non-negative duration: {value!r}")
    return number


def configured_wait_budget(environment: Mapping[str, str]) -> float | None:
    value = environment.get(WAIT_BUDGET_VARIABLE)
    return WAIT_BUDGET_SECONDS if not value else parse_wait_budget(value)


@dataclass
class WaitBudget:
    limit_seconds: float = WAIT_BUDGET_SECONDS
    spent_seconds: float = 0.0
    # The wait in progress, charged in full until it reports how long it took.
    open_started_at: float | None = None
    open_timeout_seconds: float = 0.0
    last_ended_at: float | None = None

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.limit_seconds - self.spent_seconds)

    def payload(self) -> dict[str, float]:
        return {
            "limit_seconds": self.limit_seconds,
            "spent_seconds": round(self.spent_seconds, 3),
            "remaining_seconds": round(self.remaining_seconds, 3),
        }


def budget_path(store: AgentMailStore, project: str, agent: AgentId) -> Path:
    # A dot directory is not a project, and writing it never wakes a mailbox watcher.
    components = (project, agent.kind, agent.native_id)
    for component in components:
        if PATH_COMPONENT_RE.fullmatch(component) is None:
            raise StoreError(f"invalid filesystem identifier: {component!r}")
    return store.root / BUDGET_DIRECTORY / project / agent.kind / f"{agent.native_id}.json"


def load_budget(path: Path, now: float, limit_seconds: float = WAIT_BUDGET_SECONDS) -> WaitBudget:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        budget = WaitBudget(
            limit_seconds,
            float(data["spent_seconds"]),
            None if data["open_started_at"] is None else float(data["open_started_at"]),
            float(data["open_timeout_seconds"]),
            None if data["last_ended_at"] is None else float(data["last_ended_at"]),
        )
    except FileNotFoundError:
        return WaitBudget(limit_seconds)
    except (OSError, ValueError, TypeError, KeyError):
        # A torn file must not unlock unlimited waiting: treat it as spent.
        return WaitBudget(limit_seconds, spent_seconds=limit_seconds, last_ended_at=now)
    if budget.open_started_at is not None:
        # The previous wait was killed before it could settle; it waited at most
        # until now and at most its own timeout.
        charged = min(budget.open_timeout_seconds, max(0.0, now - budget.open_started_at))
        budget.spent_seconds += charged
        budget.last_ended_at = budget.open_started_at + charged
        budget.open_started_at = None
    if (
        budget.last_ended_at is not None
        and now - budget.last_ended_at >= BUDGET_RESET_AFTER_SECONDS
    ):
        budget.spent_seconds = 0.0
    return budget


def save_budget(path: Path, budget: WaitBudget) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "spent_seconds": budget.spent_seconds,
        "open_started_at": budget.open_started_at,
        "open_timeout_seconds": budget.open_timeout_seconds,
        "last_ended_at": budget.last_ended_at,
    }
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def budgeted_wait(
    store: AgentMailStore,
    project: str,
    agent: AgentId,
    timeout_seconds: float,
    wait: Callable[[float], dict[str, Any]],
    *,
    limit_seconds: float | None = WAIT_BUDGET_SECONDS,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Run wait(timeout) within the session's remaining budget.

    Arriving mail ends the episode and resets the budget. Once the budget is
    spent, the wait only looks once and answers mail-wait-budget-exhausted.
    A limit of None lifts the budget and waits the full timeout.
    """
    if limit_seconds is None:
        payload = wait(timeout_seconds)
        payload["wait_budget"] = None
        return payload
    path = budget_path(store, project, agent)
    started = clock()
    budget = load_budget(path, started, limit_seconds)
    granted = min(timeout_seconds, budget.remaining_seconds)
    budget.open_started_at, budget.open_timeout_seconds = started, granted
    save_budget(path, budget)
    payload = wait(granted)
    ended = clock()
    budget.open_started_at = None
    budget.last_ended_at = ended
    if payload["event"] == "mail-arrived":
        budget.spent_seconds = 0.0
    else:
        budget.spent_seconds += min(granted, max(0.0, ended - started))
        if granted < timeout_seconds and budget.remaining_seconds <= 0:
            payload["event"] = "mail-wait-budget-exhausted"
    save_budget(path, budget)
    payload["wait_budget"] = budget.payload()
    return payload
