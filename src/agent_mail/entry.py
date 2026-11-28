"""Console entry points that refuse an inherited PYTHONPATH or PYTHONHOME.

A client started inside a dev shell (for example a Nix shell) can pass on a PYTHONPATH whose
stale packages shadow agent-mail's own dependencies and break its imports before any error can
be reported. This module imports only the stdlib, re-executes the console script without those
variables, and only then imports the real entry point.
"""

from __future__ import annotations

import os
import sys

_LEAKY_VARIABLES = ("PYTHONPATH", "PYTHONHOME")


def _reexec_without_inherited_python() -> None:
    """Replace this process with a clean one if a foreign Python environment leaked in."""
    if not any(os.environ.get(variable) for variable in _LEAKY_VARIABLES):
        return
    env = {key: value for key, value in os.environ.items() if key not in _LEAKY_VARIABLES}
    os.execve(sys.executable, [sys.executable, *sys.argv], env)


def cli() -> None:
    if sys.platform == "win32":
        raise SystemExit(
            "Agent Mail requires Linux or macOS. On Windows use WSL2, "
            "with clients and spool inside its Linux filesystem."
        )
    _reexec_without_inherited_python()
    from agent_mail.cli import main

    return main()


def mcp() -> None:
    if sys.platform == "win32":
        raise SystemExit(
            "Agent Mail requires Linux or macOS. On Windows use WSL2, "
            "with clients and spool inside its Linux filesystem."
        )
    _reexec_without_inherited_python()
    from agent_mail.mcp_server import main

    return main()
