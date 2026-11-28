from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_mail.cli import parser, run
from agent_mail.mcp_server import create_server
from agent_mail.registry import ProjectRegistry
from agent_mail.session import resolve_project
from agent_mail.store import AgentMailStore, StoreError
from agent_mail.templates import ROLE_MODELS


def git(checkout: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True)


@pytest.fixture
def checkouts(tmp_path: Path) -> tuple[Path, Path, Path]:
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init")
    git(
        main,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "Disposable fixture",
    )
    reviewer = tmp_path / "reviewer"
    developer = tmp_path / "developer"
    git(main, "worktree", "add", "-b", "reviewer", str(reviewer))
    git(main, "worktree", "add", "-b", "developer", str(developer))
    return main, reviewer, developer


@pytest.mark.parametrize("index", [0, 1, 2])
def test_registered_worktree_resolves_from_all_checkouts_and_subdirectories(
    checkouts: tuple[Path, Path, Path], spool: Path, index: int
) -> None:
    store = AgentMailStore(spool)
    registry = ProjectRegistry(store)
    registry.register("canonical-project", checkouts[1])
    before = registry.path.read_bytes()
    subdirectory = checkouts[index] / "nested"
    subdirectory.mkdir()

    assert resolve_project(None, cwd=subdirectory, store=store) == "canonical-project"
    assert registry.path.read_bytes() == before  # Discovery must not move the wake checkout.


def test_ambiguous_repository_requires_explicit_project_but_direct_path_wins(
    checkouts: tuple[Path, Path, Path], spool: Path
) -> None:
    store = AgentMailStore(spool)
    registry = ProjectRegistry(store)
    registry.register("review-project", checkouts[1])
    registry.register("dev-project", checkouts[2])

    with pytest.raises(StoreError, match="multiple projects"):
        registry.resolve_checkout(checkouts[0])
    assert registry.resolve_checkout(checkouts[1]) == "review-project"
    assert resolve_project("dev-project", cwd=checkouts[0], store=store) == "dev-project"


def test_unrelated_checkout_is_not_inferred_from_its_basename(
    checkouts: tuple[Path, Path, Path], spool: Path, tmp_path: Path
) -> None:
    registry = ProjectRegistry(AgentMailStore(spool))
    registry.register("canonical-project", checkouts[1])
    unrelated = tmp_path / "unrelated" / checkouts[1].name
    unrelated.mkdir(parents=True)
    assert registry.resolve_checkout(unrelated) is None
    git(unrelated, "init")
    assert registry.resolve_checkout(unrelated) is None


@pytest.mark.parametrize("tool", ["codex", "claude"])
def test_cli_and_identityless_mcp_read_the_same_worker_policy_without_mutation(
    checkouts: tuple[Path, Path, Path],
    spool: Path,
    tool: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = AgentMailStore(spool)
    ProjectRegistry(store).register("canonical-project", checkouts[1])
    monkeypatch.chdir(checkouts[0])
    before = {str(p.relative_to(spool)): p.read_bytes() for p in spool.rglob("*") if p.is_file()}
    args = parser().parse_args(
        [
            "--root",
            str(spool),
            "role",
            "show",
            "senior-developer",
            "--tool",
            tool,
            "--json",
        ]
    )
    assert run(args) == 0
    cli = json.loads(capsys.readouterr().out)
    server = create_server(root=spool, cwd=checkouts[0], environment={})

    async def scenario() -> Any:
        _, payload = await server.call_tool(
            "role_config", {"role": "senior-developer", "tool": tool}
        )
        return payload

    assert asyncio.run(scenario()) == cli
    assert (cli["model"], cli["effort"]) == ROLE_MODELS["default"][tool]
    after = {str(p.relative_to(spool)): p.read_bytes() for p in spool.rglob("*") if p.is_file()}
    assert before == after


def test_project_override_is_visible_to_dispatch_and_interactive_lookup(
    checkouts: tuple[Path, Path, Path], spool: Path
) -> None:
    roles = checkouts[1] / ".agent-mail" / "roles"
    roles.mkdir(parents=True)
    (roles / "senior-developer.yaml").write_text("model: project-model\neffort: medium\n")
    ProjectRegistry(AgentMailStore(spool)).register("canonical-project", checkouts[1])
    server = create_server(root=spool, cwd=checkouts[0], environment={})

    async def scenario() -> None:
        _, policy = await server.call_tool("role_config", {"role": "senior-developer"})
        assert (policy["model"], policy["effort"], policy["source"]) == (
            "project-model",
            "medium",
            "project",
        )
        assert policy["launch_args"][:2] == ["-m", "project-model"]

    asyncio.run(scenario())


def test_mcp_startup_binds_native_identity_and_selected_role_from_main_checkout(
    checkouts: tuple[Path, Path, Path], spool: Path
) -> None:
    store = AgentMailStore(spool)
    registry = ProjectRegistry(store)
    registry.register("canonical-project", checkouts[1])
    before = registry.path.read_bytes()
    server = create_server(
        root=spool, cwd=checkouts[0], environment={"CODEX_SESSION_ID": "disposable-thread"}
    )

    async def scenario() -> None:
        _, opened = await server.call_tool(
            "open_session", {"role": "product-owner", "acquire": True}
        )
        assert (opened["project"], opened["agent"], opened["state"]) == (
            "canonical-project",
            "codex/disposable-thread",
            "selected",
        )
        assert opened["owned_roles"] == ["product-owner"]
        owner = store.role_owner("canonical-project", "product-owner")
        assert owner is not None and str(owner.agent) == "codex/disposable-thread"
        await server.call_tool("release_role", {})
        assert store.role_owner("canonical-project", "product-owner") is None

    asyncio.run(scenario())
    assert registry.path.read_bytes() == before


def test_mcp_reports_project_ambiguity_and_accepts_explicit_selection(
    checkouts: tuple[Path, Path, Path], spool: Path
) -> None:
    registry = ProjectRegistry(AgentMailStore(spool))
    registry.register("review-project", checkouts[1])
    registry.register("dev-project", checkouts[2])
    server = create_server(root=spool, cwd=checkouts[0], environment={})

    async def scenario() -> None:
        _, opened = await server.call_tool("open_session", {"role": "product-owner"})
        assert opened["state"] == "project-required"
        assert "multiple projects" in opened["reason"]
        assert set(opened["missing"]) == {"project", "agent_id"}
        _, selected = await server.call_tool(
            "open_session", {"project": "dev-project", "role": "product-owner"}
        )
        assert (selected["project"], selected["state"]) == ("dev-project", "identity-required")
        assert selected["owned_roles"] == []

    asyncio.run(scenario())
