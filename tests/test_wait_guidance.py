from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from agent_mail.cli import parser
from agent_mail.mcp_server import INSTRUCTIONS, create_server

REPO = Path(__file__).parents[1]
DOCUMENTS = ("skills/agent-mail/SKILL.md", "PROTOCOL.md", "README.md", "adapters/README.md")
STAFFING_PHRASES = (
    "immediately start another wait",
    "call wait again after every timeout",
    "after every timeout",
    "re-arm after timeout for continuous monitoring",
    "immediately re-arm",
    "keep the turn active",
    "the orchestration turn must remain active",
    "do not send a final response while the expected reply remains outstanding",
    "keep monitoring",
    "continuous monitoring",
    "re-run after timeout",
)


def flat(text: str) -> str:
    return " ".join(text.split()).lower()


def cli_wait_help() -> str:
    for action in parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            for choice in action._choices_actions:
                if choice.dest == "wait":
                    assert choice.help is not None
                    return choice.help
    raise AssertionError("agent-mail parser has no wait subcommand")


def surfaces(spool: Path) -> dict[str, str]:
    tool = create_server(root=spool, environment={})._tool_manager.get_tool("wait")
    assert tool is not None
    texts = {name: (REPO / name).read_text(encoding="utf-8") for name in DOCUMENTS}
    texts["mcp instructions"] = INSTRUCTIONS
    texts["mcp wait tool"] = tool.description
    texts["cli wait help"] = cli_wait_help()
    return texts


@pytest.mark.parametrize("phrase", STAFFING_PHRASES)
def test_no_surface_tells_agents_to_re_arm_waits_forever(spool: Path, phrase: str) -> None:
    for name, text in surfaces(spool).items():
        assert phrase not in flat(text), f"{name} still says {phrase!r}"


def test_every_wait_surface_states_the_total_bound(spool: Path) -> None:
    for name, text in surfaces(spool).items():
        assert "10 minutes" in flat(text), f"{name} does not state the wait bound"


def test_skill_says_waiting_is_not_staffing() -> None:
    skill = flat((REPO / "skills/agent-mail/SKILL.md").read_text(encoding="utf-8"))

    assert "waiting is not staffing" in skill
    assert "never loop on `wait` to keep a role manned" in skill


def test_guidance_describes_the_wake_daemon_not_a_never_wakes_promise() -> None:
    skill = flat((REPO / "skills/agent-mail/SKILL.md").read_text(encoding="utf-8"))

    assert "does not wake, resume, or launch agents" not in flat(INSTRUCTIONS)
    assert "agent-mail waked" in flat(INSTRUCTIONS)
    assert "woken session" in skill
