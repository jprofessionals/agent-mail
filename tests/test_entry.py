from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_mail import __version__, entry

LEAKY_VARIABLES = ("PYTHONPATH", "PYTHONHOME")


class ExecCalled(Exception):
    """Stands in for os.execve, which never returns."""


@pytest.fixture
def captured_exec(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    def fake_execve(path: str, argv: list[str], env: dict[str, str]) -> None:
        calls.append((path, argv, env))
        raise ExecCalled

    monkeypatch.setattr(os, "execve", fake_execve)
    return calls


def clean_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in LEAKY_VARIABLES}


@pytest.mark.parametrize("function", ["cli", "mcp"])
@pytest.mark.parametrize("variable", LEAKY_VARIABLES)
def test_leaked_python_variable_triggers_clean_reexec(
    monkeypatch: pytest.MonkeyPatch,
    captured_exec: list[tuple[Any, ...]],
    function: str,
    variable: str,
) -> None:
    monkeypatch.setenv(variable, "/nix/store/poison")
    monkeypatch.setenv("AGENT_MAIL_ENTRY_MARKER", "kept")
    monkeypatch.setattr(sys, "argv", ["/venv/bin/agent-mail", "--version"])
    import agent_mail.cli
    import agent_mail.mcp_server

    def must_not_run() -> None:
        raise AssertionError("main ran without a clean re-exec")

    monkeypatch.setattr(agent_mail.cli, "main", must_not_run)
    monkeypatch.setattr(agent_mail.mcp_server, "main", must_not_run)

    with pytest.raises(ExecCalled):
        getattr(entry, function)()

    assert len(captured_exec) == 1
    path, argv, env = captured_exec[0]
    assert path == sys.executable
    assert argv == [sys.executable, "/venv/bin/agent-mail", "--version"]
    assert "PYTHONPATH" not in env
    assert "PYTHONHOME" not in env
    assert env["AGENT_MAIL_ENTRY_MARKER"] == "kept"


@pytest.mark.parametrize(
    ("function", "module_name"),
    [("cli", "agent_mail.cli"), ("mcp", "agent_mail.mcp_server")],
)
def test_clean_environment_runs_real_main(
    monkeypatch: pytest.MonkeyPatch,
    captured_exec: list[tuple[Any, ...]],
    function: str,
    module_name: str,
) -> None:
    for variable in LEAKY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    module = __import__(module_name, fromlist=["main"])
    calls: list[str] = []
    monkeypatch.setattr(module, "main", lambda: calls.append(function) or "result")

    assert getattr(entry, function)() == "result"
    assert calls == [function]
    assert captured_exec == []


def test_empty_python_variables_do_not_reexec(
    monkeypatch: pytest.MonkeyPatch, captured_exec: list[tuple[Any, ...]]
) -> None:
    for variable in LEAKY_VARIABLES:
        monkeypatch.setenv(variable, "")
    import agent_mail.cli

    monkeypatch.setattr(agent_mail.cli, "main", lambda: None)
    entry.cli()
    assert captured_exec == []


def test_entry_imports_no_third_party_modules() -> None:
    code = (
        "import sys, agent_mail.entry; "
        "bad=[m for m in ('mcp','anyio','yaml','urwid','pydantic') if m in sys.modules]; "
        "print(bad)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=clean_env(),
        check=True,
    )
    assert result.stdout.strip() == "[]"


def test_poisoned_pythonpath_cannot_break_the_console_script(tmp_path: Path) -> None:
    poison = tmp_path / "poison"
    poison.mkdir()
    # typing_extensions breaks the MCP server (via mcp); yaml breaks the CLI's own imports.
    for module in ("typing_extensions", "yaml"):
        (poison / f"{module}.py").write_text(
            f'raise ImportError("poisoned {module} from a dev shell")\n',
            encoding="utf-8",
        )
    poisoned_env = {**clean_env(), "PYTHONPATH": str(poison)}

    # The poison is real: the real entry points' imports die under this PYTHONPATH.
    for module, poisoned in (("mcp", "typing_extensions"), ("agent_mail.cli", "yaml")):
        broken = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            capture_output=True,
            text=True,
            env=poisoned_env,
        )
        assert broken.returncode != 0
        assert f"poisoned {poisoned}" in broken.stderr

    # A shim shaped like the uv-generated console script.
    shim = tmp_path / "agent-mail"
    shim.write_text(
        "import sys\n"
        "from agent_mail.entry import cli\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(cli())\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(shim), "--version"],
        capture_output=True,
        text=True,
        env=poisoned_env,
    )
    assert result.returncode == 0, result.stderr
    assert __version__ in result.stdout

    # The MCP server gets past its imports; it then stops on the deliberately missing root.
    mcp_shim = tmp_path / "agent-mail-mcp"
    mcp_shim.write_text(
        "import sys\n"
        "from agent_mail.entry import mcp\n"
        "if __name__ == '__main__':\n"
        "    sys.exit(mcp())\n",
        encoding="utf-8",
    )
    server = subprocess.run(
        [sys.executable, str(mcp_shim)],
        capture_output=True,
        text=True,
        env={**poisoned_env, "AGENT_MAIL_ROOT": str(tmp_path / "missing-root")},
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert "ImportError" not in server.stderr
    assert "agent-mail root does not exist" in server.stderr
