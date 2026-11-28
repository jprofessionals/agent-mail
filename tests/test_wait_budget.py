from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_mail.cli import main, parser, run
from agent_mail.models import AgentId
from agent_mail.services import MailOperations
from agent_mail.store import AgentMailStore
from agent_mail.wait_budget import (
    BUDGET_RESET_AFTER_SECONDS,
    WAIT_BUDGET_SECONDS,
    WaitBudget,
    budget_path,
    budgeted_wait,
    configured_wait_budget,
    load_budget,
    parse_wait_budget,
    save_budget,
)

AGENT = AgentId.parse("claude/looper")


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


def fake_wait(clock: Clock, event: str = "mail-wait-timeout") -> Any:
    granted: list[float] = []

    def wait(timeout: float) -> dict[str, Any]:
        granted.append(timeout)
        clock.now += timeout if event == "mail-wait-timeout" else 1
        return {"event": event}

    wait.granted = granted  # type: ignore[attr-defined]
    return wait


@pytest.fixture(autouse=True)
def default_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MAIL_WAIT_BUDGET", raising=False)


@pytest.fixture
def store(make_project: object, spool: Path) -> AgentMailStore:
    make_project("receiver")  # type: ignore[operator]
    return AgentMailStore(spool)


def test_repeated_waits_stop_after_ten_minutes_in_total(store: AgentMailStore) -> None:
    clock = Clock()
    wait = fake_wait(clock)
    events = [
        budgeted_wait(store, "receiver", AGENT, 240, wait, clock=clock)["event"] for _ in range(4)
    ]

    assert wait.granted == [240, 240, 120, 0]
    assert events == [
        "mail-wait-timeout",
        "mail-wait-timeout",
        "mail-wait-budget-exhausted",
        "mail-wait-budget-exhausted",
    ]


def test_arriving_mail_resets_the_budget(store: AgentMailStore) -> None:
    clock = Clock()
    budgeted_wait(store, "receiver", AGENT, 500, fake_wait(clock), clock=clock)
    arrived = budgeted_wait(
        store, "receiver", AGENT, 60, fake_wait(clock, "mail-arrived"), clock=clock
    )

    assert arrived["wait_budget"]["spent_seconds"] == 0
    wait = fake_wait(clock)
    budgeted_wait(store, "receiver", AGENT, 300, wait, clock=clock)
    assert wait.granted == [300]


def test_a_long_pause_starts_a_new_budget(store: AgentMailStore) -> None:
    clock = Clock()
    budgeted_wait(store, "receiver", AGENT, 600, fake_wait(clock), clock=clock)
    clock.now += BUDGET_RESET_AFTER_SECONDS
    wait = fake_wait(clock)
    budgeted_wait(store, "receiver", AGENT, 60, wait, clock=clock)

    assert wait.granted == [60]


def test_a_killed_wait_is_charged_for_the_time_it_waited(store: AgentMailStore) -> None:
    path = budget_path(store, "receiver", AGENT)
    save_budget(path, WaitBudget(open_started_at=1000.0, open_timeout_seconds=300))

    assert load_budget(path, 1100.0).spent_seconds == 100
    assert load_budget(path, 1400.0).spent_seconds == 300


def test_a_torn_budget_file_counts_as_spent(store: AgentMailStore) -> None:
    path = budget_path(store, "receiver", AGENT)
    path.parent.mkdir(parents=True)
    path.write_text("{", encoding="utf-8")

    assert load_budget(path, 0.0).remaining_seconds == 0


def test_the_budget_file_is_not_a_project(store: AgentMailStore) -> None:
    budgeted_wait(store, "receiver", AGENT, 0, fake_wait(Clock()), clock=Clock())

    assert budget_path(store, "receiver", AGENT).is_file()
    assert store.projects() == ["receiver"]


@pytest.mark.parametrize("timeout", ["-1", "inf", "nan"])
def test_cli_wait_timeout_must_be_finite(timeout: str) -> None:
    with pytest.raises(SystemExit, match="2"):
        parser().parse_args(["wait", "--mine", "--reply-to", "x", "--timeout", timeout])


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("600", 600), ("90s", 90), ("10m", 600), ("2h", 7200), ("1.5d", 129600), ("off", None)],
)
def test_wait_budget_durations(value: str, seconds: float | None) -> None:
    assert parse_wait_budget(value) == seconds


@pytest.mark.parametrize("value", ["", "soon", "-5m", "infm"])
def test_wait_budget_rejects_nonsense(value: str) -> None:
    with pytest.raises(ValueError):
        parse_wait_budget(value)


def test_wait_budget_comes_from_the_environment() -> None:
    assert configured_wait_budget({}) == WAIT_BUDGET_SECONDS
    assert configured_wait_budget({"AGENT_MAIL_WAIT_BUDGET": "3h"}) == 10800
    assert configured_wait_budget({"AGENT_MAIL_WAIT_BUDGET": "off"}) is None


def test_a_raised_budget_lets_a_session_wait_longer(store: AgentMailStore) -> None:
    clock = Clock()
    wait = fake_wait(clock)
    for _ in range(3):
        budgeted_wait(store, "receiver", AGENT, 600, wait, limit_seconds=3600, clock=clock)

    assert wait.granted == [600, 600, 600]


def test_a_lifted_budget_keeps_no_record(store: AgentMailStore) -> None:
    clock = Clock()
    payload = budgeted_wait(store, "receiver", AGENT, 7200, fake_wait(clock), limit_seconds=None)

    assert payload == {"event": "mail-wait-timeout", "wait_budget": None}
    assert not budget_path(store, "receiver", AGENT).exists()


def test_cli_wait_has_a_bounded_default() -> None:
    assert parser().parse_args(["wait", "--mine", "--reply-to", "x"]).timeout == 60


def role_wait(spool: Path, *extra: str) -> list[str]:
    MailOperations(AgentMailStore(spool)).role_acquire("receiver", "reviewer", AGENT)
    return [
        "--root", str(spool), "wait", "--mine", "--project", "receiver",
        "--agent-id", str(AGENT), "--role", "reviewer", "--json", *extra,
    ]  # fmt: skip


def test_cli_refuses_to_wait_on_a_whole_role(
    store: AgentMailStore, spool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit, match="2"):
        main(role_wait(spool, "--timeout", "0"))

    assert "--reply-to or --thread" in capsys.readouterr().err
    assert not budget_path(store, "receiver", AGENT).exists()


def test_cli_wait_reports_its_budget_and_a_distinct_exit_code(
    store: AgentMailStore, spool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = role_wait(spool, "--thread", "t-1", "--timeout", "0")

    assert run(parser().parse_args(arguments)) == 124
    payload = json.loads(capsys.readouterr().out)
    assert payload["event"] == "mail-wait-timeout"
    assert payload["wait_budget"]["limit_seconds"] == WAIT_BUDGET_SECONDS

    save_budget(
        budget_path(store, "receiver", AGENT),
        WaitBudget(spent_seconds=WAIT_BUDGET_SECONDS, last_ended_at=None),
    )
    assert run(parser().parse_args([*arguments[:-1], "30"])) == 3
    assert json.loads(capsys.readouterr().out)["event"] == "mail-wait-budget-exhausted"


def test_cli_timeout_must_fit_the_budget(
    store: AgentMailStore, spool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit, match="2"):
        main(role_wait(spool, "--thread", "t-1", "--timeout", "601"))

    assert "exceeds the wait budget of 600 seconds" in capsys.readouterr().err


def test_cli_budget_flag_and_environment_raise_the_limit(
    store: AgentMailStore,
    spool: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arguments = role_wait(spool, "--thread", "t-1", "--timeout", "0")

    assert run(parser().parse_args([*arguments, "--budget", "2h"])) == 124
    assert json.loads(capsys.readouterr().out)["wait_budget"]["limit_seconds"] == 7200

    monkeypatch.setenv("AGENT_MAIL_WAIT_BUDGET", "off")
    assert run(parser().parse_args(arguments)) == 124
    assert json.loads(capsys.readouterr().out)["wait_budget"] is None

    monkeypatch.setenv("AGENT_MAIL_WAIT_BUDGET", "whenever")
    with pytest.raises(SystemExit, match="2"):
        main(arguments)
    assert "AGENT_MAIL_WAIT_BUDGET" in capsys.readouterr().err
