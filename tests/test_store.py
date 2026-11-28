from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from agent_mail.models import AgentId, QueueKind, QueueLocation
from agent_mail.store import FRONT_MATTER_LOADER, AgentMailStore, ParseError, StoreError
from tests.conftest import forbid_live_spool
from tests.test_status import write_message

LEGACY = """---
id: old-request
thread: old-thread
from: sender
to: receiver
type: request
status: open
needs_reply: true
---

## Ask

Keep working.
"""


def test_front_matter_parses_alike_with_the_fast_loader(spool: Path) -> None:
    header = "id: m1\nneeds_reply: true\ndelivered_at: '2026-11-02T15:37:43.251856Z'\ncount: 3\n"
    path = spool / "old-request.md"
    path.write_text(LEGACY, encoding="utf-8")
    message = AgentMailStore(spool).parse_message(
        path, QueueLocation("receiver", QueueKind.SHARED, spool)
    )

    assert FRONT_MATTER_LOADER is getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    assert yaml.load(header, Loader=FRONT_MATTER_LOADER) == yaml.safe_load(header)
    assert message.id == "old-request"


def test_front_matter_refuses_python_object_tags(spool: Path) -> None:
    path = spool / "evil.md"
    path.write_text('---\nid: !!python/object/apply:os.getcwd ""\n---\n', encoding="utf-8")

    with pytest.raises(ParseError, match="invalid YAML"):
        AgentMailStore(spool).parse_message(
            path, QueueLocation("receiver", QueueKind.SHARED, spool)
        )


def test_mail_only_the_slower_loader_accepts_still_counts_toward_a_thread_guard(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    message = write_message(project / "inbox", "surrogate", to="receiver", thread="busy")
    text = message.read_text(encoding="utf-8")
    message.write_text(text.replace("---\n", '---\nsubject: "\\uD800"\n', 1), encoding="utf-8")

    times = AgentMailStore(spool).thread_delivery_times({"busy"})

    assert list(times["busy"]) == ["surrogate"]


def test_store_fails_closed_when_explicit_root_is_missing(tmp_path: Path) -> None:
    with pytest.raises(StoreError, match="does not exist"):
        AgentMailStore(tmp_path / "missing")


def test_store_rejects_relative_root() -> None:
    with pytest.raises(StoreError, match="absolute"):
        AgentMailStore(Path("spool"))


def test_store_rejects_unmarked_root(tmp_path: Path) -> None:
    with pytest.raises(StoreError, match="marker is missing"):
        AgentMailStore(tmp_path)


@pytest.mark.parametrize("marker", ["", "agent-mail-v1\n", "agent-mail-v2\n"])
def test_store_reads_legacy_spool_without_rewriting_marker(spool: Path, marker: str) -> None:
    marker_path = spool / ".agent-mail-root"
    marker_path.write_text(marker, encoding="utf-8")
    write_message(spool / "sample" / "inbox", "request")

    messages = list(AgentMailStore(spool).messages())

    assert len(messages) == 1
    assert marker_path.read_text(encoding="utf-8") == marker


def test_store_rejects_unknown_spool_format(spool: Path) -> None:
    (spool / ".agent-mail-root").write_text("agent-mail-v99\n", encoding="utf-8")

    with pytest.raises(StoreError, match="unsupported spool format"):
        AgentMailStore(spool)


def test_test_guard_rejects_configured_live_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_root = tmp_path / "configured-live-spool"
    live_root.mkdir()
    (live_root / ".agent-mail-root").write_text("agent-mail-v2\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_MAIL_FORBIDDEN_ROOTS", str(live_root))

    with pytest.raises(StoreError, match="forbidden"):
        AgentMailStore(live_root)


def test_test_guard_preserves_preconfigured_forbidden_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra_root = tmp_path / "centrally-forbidden-spool"
    extra_root.mkdir()
    (extra_root / ".agent-mail-root").write_text("agent-mail-v3\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_MAIL_FORBIDDEN_ROOTS", str(extra_root))

    forbid_live_spool.__wrapped__(monkeypatch)

    with pytest.raises(StoreError, match="forbidden"):
        AgentMailStore(extra_root)


def test_source_like_archive_directory_is_not_a_project(spool: Path) -> None:
    (spool / "docs" / "archive").mkdir(parents=True)

    assert AgentMailStore(spool).projects() == []


def test_discovers_legacy_message_as_shared(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    path = project / "inbox" / "old-request.md"
    path.write_text(LEGACY, encoding="utf-8")

    message = AgentMailStore(spool).messages()[0]

    assert message.id == "old-request"
    assert message.location.kind is QueueKind.SHARED
    assert message.from_agent is None
    assert message.to_agent is None


def test_find_message_uses_front_matter_id_for_mismatched_legacy_filename(
    make_project: object, spool: Path
) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    actual_id = "20260815T082400Z-example-plan-approved-contract-sha"
    path = write_message(project / "archive", "placeholder", status="done", id=actual_id)
    legacy_path = path.with_name("mail-006-plan-approved.md")
    path.rename(legacy_path)

    message = AgentMailStore(spool).find_message(actual_id)

    assert message.id == actual_id
    assert message.path == legacy_path.resolve()


def test_find_message_rebuilds_stale_path_index_once(make_project: object, spool: Path) -> None:
    project = make_project("receiver")  # type: ignore[operator]
    write_message(project / "inbox", "first")
    store = AgentMailStore(spool)
    assert store.find_message("first").id == "first"
    write_message(project / "inbox", "second")

    assert store.find_message("second").id == "second"


def test_identity_alias_is_display_only() -> None:
    identity = AgentId.parse("codex/01a0094e-dde8")
    assert str(identity) == "codex/01a0094e-dde8"
    assert identity.display("deploy-reviewer") == "codex:deploy-reviewer#01a0094e"


def test_draft_requires_explicit_boolean_reply_intent(tmp_path: Path, spool: Path) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text(
        """---
id: missing-reply-intent
thread: thread
from: sender
to: receiver
type: request
status: open
---
""",
        encoding="utf-8",
    )
    store = AgentMailStore(spool)
    location = QueueLocation("draft", QueueKind.SHARED, tmp_path)

    with pytest.raises(StoreError, match="missing 'needs_reply'"):
        store.parse_message(draft, location, draft=True)


def test_reply_intent_rejects_string_false(tmp_path: Path, spool: Path) -> None:
    draft = tmp_path / "draft.md"
    draft.write_text(
        """---
id: string-reply-intent
thread: thread
from: sender
to: receiver
type: request
status: open
needs_reply: "false"
---
""",
        encoding="utf-8",
    )
    store = AgentMailStore(spool)
    location = QueueLocation("draft", QueueKind.SHARED, tmp_path)

    with pytest.raises(StoreError, match="must be true or false"):
        store.parse_message(draft, location, draft=True)


def test_case_only_spool_address_collisions_are_refused(spool: Path) -> None:
    store = AgentMailStore(spool)
    store.mutation_path("sample", "roles", "Reviewer").mkdir(parents=True)
    with pytest.raises(StoreError, match="case-insensitive"):
        store.mutation_path("sample", "roles", "reviewer")
    store.mutation_path("sample", "agents", "codex", "Native").mkdir(parents=True)
    with pytest.raises(StoreError, match="case-insensitive"):
        store.mutation_path("sample", "agents", "codex", "native")


def test_legacy_group_writable_spool_has_actionable_upgrade(spool: Path) -> None:
    (spool / ".agent-mail-root").write_text("agent-mail-v1")
    spool.chmod(0o775)
    with pytest.raises(StoreError, match="chmod 700"):
        AgentMailStore(spool)
    spool.chmod(0o700)
    assert AgentMailStore(spool).projects() == []
