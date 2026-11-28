from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_mail.codex_app_server import DeliveryError
from agent_mail.t3_code import T3Code, validate_thread_id

THREAD = "00000000-0000-4000-8000-000000000001"


def test_t3_sends_hint_on_stdin_to_existing_conversation_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command, 0, json.dumps({"thread": {"threadId": THREAD, "archived": False}}), ""
        )

    monkeypatch.setattr("agent_mail.t3_code.subprocess.run", run)
    adapter = T3Code({"T3CODE_CLI_PATH": "/opt/t3", "T3CODE_HOME": "/private/t3"}, THREAD)
    assert adapter.notify("metadata-only hint", lambda: True)
    assert calls[0][0] == [
        "/opt/t3",
        "thread",
        "show",
        THREAD,
        "--messages",
        "0",
        "--json",
        "--base-dir",
        "/private/t3",
    ]
    assert calls[1][0] == [
        "/opt/t3",
        "thread",
        "send",
        THREAD,
        "-",
        "--json",
        "--base-dir",
        "/private/t3",
    ]
    assert calls[1][1]["input"] == "metadata-only hint"
    assert calls[1][1]["timeout"] > 0
    assert "metadata-only hint" not in calls[1][0]


@pytest.mark.parametrize(
    "thread",
    [{"threadId": THREAD, "archived": True}, {"threadId": "another", "archived": False}, {}, None],
)
def test_t3_never_sends_to_archived_unknown_or_mismatched_conversation(
    monkeypatch: pytest.MonkeyPatch,
    thread: Any,
) -> None:
    calls = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps({"thread": thread}), "")

    monkeypatch.setattr("agent_mail.t3_code.subprocess.run", run)
    with pytest.raises(DeliveryError, match="conversation") as error:
        T3Code({}, THREAD).notify("hint", lambda: True)
    assert not error.value.attempted
    assert len(calls) == 1


def test_t3_rechecks_ownership_after_read_before_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        return subprocess.CompletedProcess(
            command, 0, json.dumps({"thread": {"threadId": THREAD, "archived": False}}), ""
        )

    monkeypatch.setattr("agent_mail.t3_code.subprocess.run", run)
    assert not T3Code({}, THREAD).notify("hint", lambda: False)
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["timeout", "rejected", "missing"])
@pytest.mark.parametrize("during_send", [False, True])
def test_t3_failures_preserve_uncertain_acceptance_without_exposing_cli_output(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    during_send: bool,
) -> None:
    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if during_send and "show" in command:
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"thread": {"threadId": THREAD, "archived": False}}), ""
            )
        if failure == "missing":
            raise FileNotFoundError("secret-path")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 5, output="secret-output")
        return subprocess.CompletedProcess(command, 1, "secret-output", "secret-token")

    monkeypatch.setattr("agent_mail.t3_code.subprocess.run", run)
    with pytest.raises(DeliveryError) as error:
        T3Code({}, THREAD).notify("hint", lambda: True)
    assert error.value.uncertain == (during_send and failure != "missing")
    assert error.value.attempted == (during_send and failure != "missing")
    assert "secret" not in str(error.value)


def test_t3_default_install_is_found_when_mcp_path_omits_t3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_mail.t3_code.shutil.which", lambda *args, **kwargs: None)
    adapter = T3Code({"HOME": str(tmp_path)}, THREAD)
    assert adapter.command == str(tmp_path / ".t3/bin/t3")


@pytest.mark.parametrize("value", ["", "codex/native-id", "--help", "not-a-uuid"])
def test_t3_binding_requires_actual_conversation_uuid(value: str) -> None:
    with pytest.raises(ValueError, match="T3 conversation UUID"):
        validate_thread_id(value)
