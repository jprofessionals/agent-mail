from __future__ import annotations

import pytest

from agent_mail.identity import IdentityError, resolve_identity


def test_native_harness_identity_is_stable_and_alias_independent() -> None:
    first = resolve_identity({"CODEX_SESSION_ID": "native-1"}, harness="codex")
    resumed = resolve_identity(
        {"CODEX_SESSION_ID": "native-1", "AGENT_MAIL_DISPLAY_NAME": "renamed"},
        harness="codex",
    )
    assert first == resumed
    assert str(first) == "codex/native-1"


def test_unknown_harness_fails_closed_without_explicit_identity() -> None:
    with pytest.raises(IdentityError, match="unsupported harness"):
        resolve_identity({}, harness="other")


def test_unknown_harness_can_supply_explicit_identity() -> None:
    identity = resolve_identity({"AGENT_MAIL_AGENT_ID": "custom/session-7"}, harness="other")
    assert str(identity) == "custom/session-7"


def test_identity_auto_detects_one_harness_session() -> None:
    assert str(resolve_identity({"CODEX_SESSION_ID": "native"})) == "codex/native"


def test_identity_rejects_ambiguous_harness_sessions() -> None:
    with pytest.raises(IdentityError, match="multiple harness identities"):
        resolve_identity({"CODEX_SESSION_ID": "one", "CLAUDE_SESSION_ID": "two"})
