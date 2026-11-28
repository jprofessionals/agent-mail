from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import ServerConnection, unix_serve

from agent_mail.codex_app_server import CodexAppServer, DeliveryError, control_socket


@contextmanager
def app_server(
    path: Path, *, status: str = "active", outcome: str = "accepted", **thread_fields: Any
) -> Iterator[list[dict[str, Any]]]:
    requests: list[dict[str, Any]] = []

    def handler(connection: ServerConnection) -> None:
        try:
            for raw in connection:
                request = json.loads(raw)
                requests.append(request)
                method = request["method"]
                if method == "initialized":
                    continue
                response: dict[str, Any] = {"id": request["id"]}
                if method == "initialize":
                    response["result"] = {}
                elif method == "thread/read":
                    response["result"] = {
                        "thread": {
                            "id": "native-thread",
                            "status": {"type": status},
                            "ephemeral": False,
                            **thread_fields,
                        }
                    }
                elif method == "turn/start":
                    if outcome == "disconnected":
                        return
                    if outcome == "rejected":
                        response["error"] = {"code": -32602, "message": "unsupported toolOutput"}
                    elif outcome == "malformed":
                        response["result"] = None
                    else:
                        response["result"] = {"turn": {"status": "inProgress"}}
                else:
                    raise AssertionError(f"unexpected RPC: {method}")
                # Unrelated notifications must not be mistaken for RPC responses.
                connection.send(json.dumps({"method": "thread/status/changed", "params": {}}))
                connection.send(json.dumps(response))
        except ConnectionClosed:
            pass

    with unix_serve(handler, path=str(path)) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield requests
        finally:
            server.shutdown()
            worker.join(timeout=2)
            assert not worker.is_alive()


@pytest.mark.parametrize("status", ["active", "idle"])
def test_active_and_idle_use_tool_output_in_existing_thread(tmp_path: Path, status: str) -> None:
    socket = tmp_path / "server.sock"
    with app_server(socket, status=status) as requests:
        assert CodexAppServer(socket).notify("native-thread", "mail hint", lambda: True)
    assert [request["method"] for request in requests] == [
        "initialize",
        "initialized",
        "thread/read",
        "turn/start",
    ]
    assert requests[-1]["params"] == {
        "threadId": "native-thread",
        "input": [],
        "toolOutput": {"namespace": "agent_mail", "name": "mail_arrived", "output": "mail hint"},
    }
    assert requests[0]["params"]["capabilities"]["experimentalApi"] is True


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "notLoaded"},
        {"status": "systemError"},
        {"ephemeral": True},
        {"archived": True},
        {"id": "another-thread"},
    ],
)
def test_unavailable_threads_are_never_loaded_or_resumed(tmp_path: Path, fields: Any) -> None:
    socket = tmp_path / "server.sock"
    with (
        app_server(socket, **fields) as requests,
        pytest.raises(DeliveryError, match="not loaded and persistent") as error,
    ):
        CodexAppServer(socket).notify("native-thread", "mail hint", lambda: True)
    assert not error.value.uncertain
    assert not error.value.attempted
    assert all(request["method"] != "turn/start" for request in requests)


def test_ownership_is_rechecked_after_connect_before_dispatch(tmp_path: Path) -> None:
    socket = tmp_path / "server.sock"
    with app_server(socket) as requests:
        assert not CodexAppServer(socket).notify("native-thread", "hint", lambda: False)
    assert all(request["method"] != "turn/start" for request in requests)


@pytest.mark.parametrize("outcome", ["rejected", "disconnected", "malformed"])
def test_rejection_and_uncertain_acceptance_are_distinguished(tmp_path: Path, outcome: str) -> None:
    socket = tmp_path / "server.sock"
    with app_server(socket, outcome=outcome), pytest.raises(DeliveryError) as error:
        CodexAppServer(socket).notify("native-thread", "hint", lambda: True)
    assert error.value.attempted
    assert error.value.uncertain == (outcome != "rejected")


def test_missing_socket_is_safe_to_retry(tmp_path: Path) -> None:
    with pytest.raises(DeliveryError) as error:
        CodexAppServer(tmp_path / "missing.sock").notify("native-thread", "hint", lambda: True)
    assert not error.value.uncertain
    assert not error.value.attempted


def test_control_socket_respects_client_home_and_explicit_override(tmp_path: Path) -> None:
    assert control_socket({"CODEX_HOME": str(tmp_path)}) == (
        tmp_path / "app-server-control" / "app-server-control.sock"
    )
    explicit = tmp_path / "custom.sock"
    assert control_socket({"AGENT_MAIL_CODEX_SOCKET": str(explicit)}) == explicit
    with pytest.raises(DeliveryError, match="absolute"):
        control_socket({"AGENT_MAIL_CODEX_SOCKET": "relative.sock"})
