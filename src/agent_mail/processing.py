"""Durable operator control over starting new work, shared by all clients."""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

from agent_mail.models import utc_now
from agent_mail.store import StoreError

CONTROL_FILE = ".agent-mail-processing.yaml"
LOCK_FILE = ".agent-mail-processing.lock"


class ProcessingPaused(StoreError):
    pass


def processing_status(root: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load((root / CONTROL_FILE).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise ValueError("invalid processing control schema")
        if not isinstance(data.get("paused"), bool):
            raise ValueError("paused must be a boolean")
        return {key: data.get(key) for key in ("paused", "changed_at", "changed_by")}
    except FileNotFoundError:
        return {"paused": False, "changed_at": None, "changed_by": None}
    except (OSError, ValueError, yaml.YAMLError) as error:
        # A damaged control must never accidentally enable processing.
        return {"paused": True, "reason": f"cannot read processing control: {error}"}


@contextmanager
def _locked(root: Path, *, exclusive: bool) -> Iterator[None]:
    # Read-only descriptors avoid generating IN_CLOSE_WRITE on every pass.
    descriptor = os.open(root / LOCK_FILE, os.O_RDONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)


@contextmanager
def processing_guard(root: Path) -> Iterator[None]:
    """Serialize a claim/launch against pause, allowing current work to finish."""
    with _locked(root, exclusive=False):
        state = processing_status(root)
        if state["paused"]:
            raise ProcessingPaused(state.get("reason", "Agent Mail processing is paused"))
        yield


def set_processing_paused(
    root: Path, paused: bool, *, changed_by: str | None = None
) -> dict[str, Any]:
    with _locked(root, exclusive=True):
        data = {
            "schema": 1,
            "paused": paused,
            "changed_at": utc_now().isoformat().replace("+00:00", "Z"),
            "changed_by": changed_by,
        }
        path = root / CONTROL_FILE
        temporary = path.with_suffix(".yaml.tmp")
        try:
            temporary.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return processing_status(root)
