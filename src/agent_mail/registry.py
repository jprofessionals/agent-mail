from __future__ import annotations

import fcntl
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from agent_mail.store import AgentMailStore, ParseError, StoreError

REGISTRY_NAME = ".agent-mail-registry.yaml"


class AmbiguousProjectError(StoreError):
    """A repository has several registered projects and needs an explicit choice."""


@dataclass(frozen=True)
class RegisteredProject:
    name: str
    checkout: Path


class ProjectRegistry:
    def __init__(self, store: AgentMailStore) -> None:
        self.store = store
        self.path = store.root / REGISTRY_NAME

    def projects(self) -> dict[str, RegisteredProject]:
        data = self._load()
        raw_projects = data.get("projects", {})
        if not isinstance(raw_projects, dict):
            raise ParseError(f"'projects' must be a mapping in {self.path}")
        result: dict[str, RegisteredProject] = {}
        for name, raw in raw_projects.items():
            if not isinstance(name, str) or not isinstance(raw, dict):
                raise ParseError(f"invalid project entry in {self.path}")
            checkout = raw.get("checkout")
            if not isinstance(checkout, str) or not Path(checkout).is_absolute():
                raise ParseError(f"project {name!r} has no absolute checkout in {self.path}")
            result[name] = RegisteredProject(name, Path(checkout))
        for name, policy in self.store.config.read().get("projects", {}).items():
            if "checkout" in policy:
                result[name] = RegisteredProject(name, Path(policy["checkout"]).expanduser())
        if len({name.casefold() for name in result}) != len(result):
            raise ParseError("case-insensitive project collision in registry/configuration")
        return result

    def register(self, project: str, checkout: Path) -> RegisteredProject:
        checkout = checkout.resolve()
        if not checkout.is_dir():
            raise StoreError(f"checkout does not exist: {checkout}")
        project_path = self.store.mutation_path(project)
        (project_path / "inbox").mkdir(parents=True, exist_ok=True)
        (project_path / "archive").mkdir(exist_ok=True)
        with self._locked():
            data = self._load()
            projects = data.setdefault("projects", {})
            if not isinstance(projects, dict):
                raise ParseError(f"'projects' must be a mapping in {self.path}")
            if any(name != project and name.casefold() == project.casefold() for name in projects):
                raise StoreError(f"case-insensitive project collision: {project}")
            projects[project] = {**projects.get(project, {}), "checkout": str(checkout)}
            self._write(data)
        return RegisteredProject(project, checkout)

    def resolve_checkout(self, cwd: Path) -> str | None:
        resolved = cwd.resolve()
        projects = list(self.projects().values())
        matches = [
            project
            for project in projects
            if resolved == project.checkout or resolved.is_relative_to(project.checkout)
        ]
        if not matches:
            common_directory = _git_common_directory(resolved)
            if common_directory is None:
                return None
            matches = [
                project
                for project in projects
                if _git_common_directory(project.checkout) == common_directory
            ]
            if len(matches) > 1:
                raise AmbiguousProjectError(
                    f"repository is registered to multiple projects: {resolved}; supply --project"
                )
            return matches[0].name if matches else None
        matches.sort(key=lambda project: len(project.checkout.parts), reverse=True)
        if len(matches) > 1 and len(matches[0].checkout.parts) == len(matches[1].checkout.parts):
            raise StoreError(f"checkout is registered to multiple projects: {resolved}")
        return matches[0].name

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema": 1, "projects": {}}
        try:
            loaded = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as error:
            raise ParseError(f"cannot parse {self.path}: {error}") from error
        if not isinstance(loaded, dict) or loaded.get("schema") != 1:
            raise ParseError(f"unsupported registry schema in {self.path}")
        return loaded

    def _write(self, data: dict[str, Any]) -> None:
        temporary = self.path.with_suffix(".yaml.tmp")
        temporary.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        os.replace(temporary, self.path)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        descriptor = os.open(self.store.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)


def _git_common_directory(checkout: Path) -> Path | None:
    """Identify one repository across its main checkout and linked worktrees."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=checkout,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    common = result.stdout.strip()
    return Path(common).resolve() if result.returncode == 0 and common else None
