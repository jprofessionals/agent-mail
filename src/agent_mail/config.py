"""Validated user configuration, independent of the spool and source checkout."""

from __future__ import annotations

import copy
import fcntl
import logging
import math
import os
import re
import shlex
import stat
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

SCHEMA_VERSION = 1
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ROLE_FIELDS = {
    "tool",
    "model",
    "effort",
    "lifecycle",
    "prompt",
    "prompt_file",
    "tool_args",
    "auto_launch",
    "context",
    "instructions",
    "sender_rules",
    "profiles",
    "environment",
}
WAKE_DEFAULTS: dict[str, Any] = {
    "backend": "auto",
    "launcher": "tmux",
    "max_concurrent_wakes": 3,
    "wakes_per_role_per_hour": 12,
    "exchanges_per_thread": 20,
    "thread_window_seconds": 1800,
    "thread_burst_limit": 3,
    "thread_burst_window_seconds": 86400,
    "in_flight_ttl": 180,
    "requeues_per_message": 3,
    "interval": 5.0,
    "default_idle_timeout": "10m",
}
_SNAPSHOT: ContextVar[tuple[Path, dict[str, Any]] | None] = ContextVar(
    "config_snapshot", default=None
)


class ConfigError(ValueError):
    """Invalid configuration must never silently fall back to launching agents."""


def config_path(environment: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    if env.get("AGENT_MAIL_CONFIG"):
        path = Path(env["AGENT_MAIL_CONFIG"]).expanduser()
    else:
        home = Path(env.get("HOME", str(Path.home())))
        path = Path(env.get("XDG_CONFIG_HOME", str(home / ".config"))) / "agent-mail/config.yaml"
    if not path.is_absolute():
        raise ConfigError("configuration path must be absolute")
    return path


def mkdir_private(path: Path) -> None:
    """Create every missing component privately without changing existing directories."""
    missing = []
    parent = path
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)


def warn_unknown_fields(path: Path, fields: tuple[str, ...]) -> None:
    """Warn once per file/field set, without logging potentially sensitive values."""
    if fields:
        _warn_unknown_fields(path, fields)


@lru_cache(maxsize=128)
def _warn_unknown_fields(path: Path, fields: tuple[str, ...]) -> None:
    logging.getLogger(__name__).warning(
        "Unrecognized configuration fields in %s are preserved but ignored: %r. "
        "Check spelling or upgrade Agent Mail; sender rules with unknown fields disable routing.",
        path,
        fields,
    )


def _check_new_fields(before: dict[str, Any], after: dict[str, Any]) -> None:
    previous: list[str] = []
    current: list[str] = []
    validate(before, unknown=previous)
    validate(after, unknown=current)
    # Moving an existing rule must not turn its opaque fields into new fields.
    existing = {re.sub(r"\[\d+\]", "[]", path) for path in previous}
    added = [path for path in current if re.sub(r"\[\d+\]", "[]", path) not in existing]
    if added:
        raise ConfigError(f"unknown configuration fields: {sorted(added)!r}")


def _mapping(
    value: Any, allowed: set[str], label: str, unknown: list[str] | None = None
) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise ConfigError(f"{label} must be a mapping with string keys")
    if unknown is not None:
        unknown.extend(f"{label}.{key}" for key in sorted(value.keys() - allowed))
    return {key: item for key, item in value.items() if key in allowed}


def _strings(value: Any, label: str) -> None:
    if not isinstance(value, list) or not all(isinstance(v, str) and "\0" not in v for v in value):
        raise ConfigError(f"{label} must be a list of strings")


def _roles(
    value: Any, harnesses: set[str], label: str, unknown: list[str] | None
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{label} must be a mapping")
    if len({str(name).casefold() for name in value}) != len(value):
        raise ConfigError(f"case-insensitive role collision in {label}")
    result = {}
    for name, policy in value.items():
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ConfigError(f"invalid role name in {label}: {name!r}")
        result[name] = _policy(policy, harnesses, f"{label}.{name}", unknown)
    return result


def _policy(
    value: Any, harnesses: set[str], label: str, unknown: list[str] | None
) -> dict[str, Any]:
    policy = _mapping(value, ROLE_FIELDS, label, unknown)
    for key, item in policy.items():
        where = f"{label}.{key}"
        if key in {"instructions", "tool_args", "environment"}:
            _strings(item, where)
            if key == "environment" and any(
                not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in item
            ):
                raise ConfigError(f"{where} must contain environment variable names")
        elif key == "profiles":
            if not isinstance(item, dict):
                raise ConfigError(f"{where} must be a mapping")
            profiles = {}
            for harness, profile in item.items():
                if harness not in harnesses:
                    raise ConfigError(f"unknown harness in {where}: {harness}")
                original = profile
                profile = _mapping(
                    profile, {"model", "effort", "tool_args"}, f"{where}.{harness}", unknown
                )
                if original and not profile:
                    continue  # Opaque settings alone do not approve a routing target.
                profiles[harness] = _policy(profile, harnesses, f"{where}.{harness}", unknown)
            policy[key] = profiles
        elif key == "auto_launch":
            if not isinstance(item, bool):
                raise ConfigError(f"{where} must be a boolean")
        elif key == "sender_rules":
            if not isinstance(item, list):
                raise ConfigError(f"{where} must be a list")
            rules = []
            unfamiliar = False
            for index, original in enumerate(item):
                rule = _mapping(
                    original, {"harness", "role", "project", "tool"}, f"{where}[{index}]", unknown
                )
                if "tool" not in rule or not ({"harness", "role"} & rule.keys()):
                    raise ConfigError(f"{where} needs tool and harness or role")
                if not all(isinstance(v, str) and NAME.fullmatch(v) for v in rule.values()):
                    raise ConfigError(f"{where} values must be identifiers")
                if rule["tool"] not in harnesses:
                    raise ConfigError(f"unknown harness in {where}: {rule['tool']}")
                # Ignoring an unfamiliar condition could broaden an approved rule.
                if original.keys() == rule.keys():
                    rules.append(rule)
                else:
                    unfamiliar = True
            # A later fallback must not catch senders from an unfamiliar earlier rule.
            policy[key] = [] if unfamiliar else rules
        elif not isinstance(item, str) or "\0" in item:
            raise ConfigError(f"{where} must be a string")
        elif key == "tool" and item not in harnesses:
            raise ConfigError(f"unknown harness in {where}: {item}")
        elif key == "context" and item not in {"fresh", "reuse"}:
            raise ConfigError(f"{where} must be fresh or reuse")
        elif key == "lifecycle" and item not in {"ephemeral", "grace", "persistent"}:
            raise ConfigError(f"{where} must be ephemeral, grace or persistent")
    if "prompt" in policy and "prompt_file" in policy:
        raise ConfigError(f"{label} sets both prompt and prompt_file")
    return policy


def validate(data: Any, *, unknown: list[str] | None = None) -> dict[str, Any]:
    """Validate recognized settings and return their effective, filtered view.

    Never mutate the input: editors retain the original document, including
    additive fields written by newer clients sharing this schema version.
    """
    data = _mapping(
        data,
        {"schema", "spool", "defaults", "roles", "projects", "harnesses", "wake"},
        "configuration",
        unknown,
    )
    if type(data.get("schema")) is not int or data["schema"] != SCHEMA_VERSION:
        raise ConfigError(
            f"configuration schema must be {SCHEMA_VERSION}; "
            "upgrade Agent Mail for another schema version"
        )
    if "spool" in data and (
        not isinstance(data["spool"], str) or not Path(data["spool"]).expanduser().is_absolute()
    ):
        raise ConfigError("spool must be an absolute path")
    harnesses = data.get("harnesses", {})
    if not isinstance(harnesses, dict):
        raise ConfigError("harnesses must be a mapping")
    harnesses = dict(harnesses)
    for name, adapter in harnesses.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
            raise ConfigError(f"invalid harness name: {name!r}")
        adapter = _mapping(
            adapter,
            {"command", "model_args", "effort_args", "resume_args", "headless_args", "prompt_mode"},
            f"harnesses.{name}",
            unknown,
        )
        for key, value in adapter.items():
            if key == "prompt_mode":
                if not isinstance(value, str) or value not in {"argument", "stdin"}:
                    raise ConfigError("prompt_mode must be argument or stdin")
            else:
                _strings(value, f"harnesses.{name}.{key}")
        if not adapter.get("command") or not adapter["command"][0]:
            raise ConfigError(f"harnesses.{name}.command must be a nonempty argument list")
        harnesses[name] = adapter
    if "harnesses" in data:
        data["harnesses"] = harnesses
    known = {"codex", "claude", *harnesses}
    if "defaults" in data:
        data["defaults"] = _policy(data["defaults"], known, "defaults", unknown)
    if "roles" in data:
        data["roles"] = _roles(data["roles"], known, "roles", unknown)
    projects = data.get("projects", {})
    if not isinstance(projects, dict):
        raise ConfigError("projects must be a mapping")
    if len({str(name).casefold() for name in projects}) != len(projects):
        raise ConfigError("case-insensitive project collision")
    projects = dict(projects)
    for name, project in projects.items():
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ConfigError(f"invalid project name: {name!r}")
        project = _mapping(
            project, {"checkout", "instructions", "defaults", "roles"}, f"projects.{name}", unknown
        )
        if "checkout" in project and (
            not isinstance(project["checkout"], str)
            or not Path(project["checkout"]).expanduser().is_absolute()
        ):
            raise ConfigError(f"projects.{name}.checkout must be absolute")
        _strings(project.get("instructions", []), f"projects.{name}.instructions")
        if "defaults" in project:
            project["defaults"] = _policy(
                project["defaults"], known, f"projects.{name}.defaults", unknown
            )
        if "roles" in project:
            project["roles"] = _roles(project["roles"], known, f"projects.{name}.roles", unknown)
        projects[name] = project
    if "projects" in data:
        data["projects"] = projects
    wake = _mapping(data.get("wake", {}), set(WAKE_DEFAULTS), "wake", unknown)
    if "wake" in data:
        data["wake"] = wake
    for key, value in wake.items():
        default = WAKE_DEFAULTS[key]
        if isinstance(default, (int, float)):
            expected = (int, float) if isinstance(default, float) else int
            if (
                isinstance(value, bool)
                or not isinstance(value, expected)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ConfigError(f"wake.{key} must be a positive {type(default).__name__}")
            if key == "interval" and not 0.1 <= value <= 86400:
                raise ConfigError("wake.interval must be between 0.1 and 86400 seconds")
            if key != "interval" and value > 1_000_000:
                raise ConfigError(f"wake.{key} must not exceed 1000000")
        elif not isinstance(value, str) or not value:
            raise ConfigError(f"wake.{key} must be a nonempty string")
    if wake.get("backend", "auto") not in {"auto", "builtin", "agent-sessions"}:
        raise ConfigError("wake.backend must be auto, builtin or agent-sessions")
    if wake.get("launcher", "tmux") not in {"tmux", "headless", "konsole-tab"}:
        raise ConfigError("wake.launcher must be tmux, headless or konsole-tab")
    if "default_idle_timeout" in wake:
        from agent_mail.launcher import idle_seconds

        try:
            idle_seconds(wake["default_idle_timeout"])
        except ValueError as error:
            raise ConfigError(f"wake.default_idle_timeout: {error}") from error
    return dict(data)


class Configuration:
    def __init__(
        self, path: Path | None = None, *, environment: Mapping[str, str] | None = None
    ) -> None:
        env = os.environ if environment is None else environment
        self.path = path or config_path(env)
        self.explicit = path is not None or bool(env.get("AGENT_MAIL_CONFIG"))
        self.last_good: dict[str, Any] | None = None

    def _check_location(self) -> None:
        parents = {
            *self.path.absolute().parents,
            *self.path.parent.resolve().parents,
            self.path.parent.resolve(),
        }
        if any(
            (parent / ".git/HEAD").is_file()
            or (parent / ".git").is_file()
            or (parent / ".agent-mail-root").exists()
            for parent in parents
        ):
            raise ConfigError("operator configuration must be outside checkouts and spools")
        for parent in self.path.absolute().parents:
            if not parent.exists():
                continue
            info = parent.stat()
            if stat.S_IMODE(info.st_mode) & 0o022 and not (info.st_mode & stat.S_ISVTX):
                raise ConfigError(f"configuration parent is writable by others: {parent}")
            if parent.is_symlink() and parent.lstat().st_uid != 0:
                raise ConfigError(f"configuration parent must not be a symlink: {parent}")
        if self.path.is_symlink():
            raise ConfigError(f"operator configuration must not be a symlink: {self.path}")
        if self.path.exists():
            info = self.path.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
                raise ConfigError(
                    "operator configuration must be owned by you and not writable by others: "
                    f"{self.path}"
                )

    def read(self, *, warn_unknown: bool = True) -> dict[str, Any]:
        active = _SNAPSHOT.get()
        if active is not None and active[0] == self.path.absolute():
            return copy.deepcopy(active[1])
        if not self.explicit and not self.path.exists() and not self.path.is_symlink():
            return {"schema": 1}
        try:
            self._check_location()
            # Bounded, regular-file reader also rejects FIFOs and devices.
            from agent_mail.templates import _read_bounded

            text = _read_bounded(self.path, private=True)
        except ValueError as error:
            if isinstance(error, ConfigError):
                raise
            if not self.path.exists() and not self.explicit:
                return {"schema": 1}
            if not self.path.exists():
                raise ConfigError(f"configuration does not exist: {self.path}") from error
            raise ConfigError(str(error)) from error
        try:
            data = yaml.safe_load(text)
            unknown: list[str] = []
            validate(data, unknown=unknown)
            if warn_unknown:
                warn_unknown_fields(self.path.absolute(), tuple(unknown))
            return dict(data)
        except (yaml.YAMLError, RecursionError) as error:
            raise ConfigError(f"cannot parse {self.path}: {error}") from error

    @contextmanager
    def snapshot(self) -> Iterator[dict[str, Any]]:
        """One validated view per operation; an invalid reload never launches work."""
        data = self.read()
        self.last_good = copy.deepcopy(data)
        token = _SNAPSHOT.set((self.path.absolute(), data))
        try:
            yield copy.deepcopy(data)
        finally:
            _SNAPSHOT.reset(token)

    def spool(self, environment: Mapping[str, str] | None = None) -> Path | None:
        env = os.environ if environment is None else environment
        value = env.get("AGENT_MAIL_ROOT") or self.read().get("spool")
        return Path(value).expanduser() if value else None

    def project_policy(self, project: str | None) -> dict[str, Any]:
        return dict(self.effective().get("projects", {}).get(project, {}))

    def effective(self) -> dict[str, Any]:
        """Runtime settings only; use read() to preserve data when editing."""
        return validate(self.read())

    def role_policy(
        self, project: str | None, role: str, *, tool: str | None = None
    ) -> dict[str, Any]:
        return dict(self.explain(project, role, tool=tool)["values"])

    def explain(self, project: str | None, role: str, *, tool: str | None = None) -> dict[str, Any]:
        data = self.effective()
        specific = data.get("projects", {}).get(project, {})
        layers = (
            ("defaults", data.get("defaults", {})),
            (f"roles.{role}", data.get("roles", {}).get(role, {})),
            (f"projects.{project}.defaults", specific.get("defaults", {})),
            (f"projects.{project}.roles.{role}", specific.get("roles", {}).get(role, {})),
        )
        selected = tool or next(
            (layer["tool"] for _, layer in reversed(layers) if "tool" in layer), "codex"
        )
        current_tool = "codex"
        result: dict[str, Any] = {}
        sources: dict[str, str] = {}
        profiles: dict[str, Any] = {}
        for label, layer in layers:
            current_tool = layer.get("tool", current_tool)
            for key, value in layer.items():
                if key == "profiles":
                    continue
                if key in {"model", "effort", "tool_args"} and current_tool != selected:
                    continue
                if key in {"prompt", "prompt_file"}:
                    other = "prompt_file" if key == "prompt" else "prompt"
                    result.pop(other, None)
                    sources.pop(other, None)
                result[key], sources[key] = value, label
            for harness, profile in layer.get("profiles", {}).items():
                profiles[harness] = {**profiles.get(harness, {}), **profile}
            for key, value in layer.get("profiles", {}).get(selected, {}).items():
                result[key], sources[key] = value, f"{label}.profiles.{selected}"
        if profiles:
            result["profiles"] = profiles
        if tool is not None:
            result["tool"], sources["tool"] = tool, "explicit-tool"
        result["instructions"] = list(
            dict.fromkeys([*specific.get("instructions", []), *result.get("instructions", [])])
        )
        if specific.get("instructions"):
            sources["instructions"] = ", ".join(
                dict.fromkeys([f"projects.{project}.instructions", sources.get("instructions", "")])
            ).rstrip(", ")
        return {"values": result, "sources": sources}

    @contextmanager
    def locked(self) -> Iterator[None]:
        self._check_location()
        mkdir_private(self.path.parent)
        with (self.path.parent / ".config.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def write(self, data: dict[str, Any]) -> None:
        self._check_location()
        validate(data)
        text = yaml.safe_dump(data, sort_keys=False)
        if len(text.encode()) > 64 * 1024:
            raise ConfigError("configuration is larger than 64 KiB")
        mkdir_private(self.path.parent)
        descriptor, name = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)

    def initialize(self, spool: Path | None = None) -> None:
        with self.locked():
            if self.path.exists():
                self.read()
                return
            self.write({"schema": 1, **({"spool": str(spool)} if spool else {})})

    def set_value(self, key: str, value: Any, *, remove: bool = False) -> None:
        # JSON Pointer allows project/role identifiers containing dots.
        parts = key[1:].split("/") if key.startswith("/") else key.split(".")
        parts = [p.replace("~1", "/").replace("~0", "~") for p in parts]
        if not all(parts):
            raise ConfigError("empty configuration key")
        with self.locked():
            before = self.read()
            data = copy.deepcopy(before)
            target = data
            for part in parts[:-1]:
                target = target.setdefault(part, {})
                if not isinstance(target, dict):
                    raise ConfigError(f"{key} traverses a non-mapping")
            if remove:
                target.pop(parts[-1], None)
            else:
                target[parts[-1]] = value
            _check_new_fields(before, data)
            self.write(data)

    def edit(self) -> None:
        self.initialize()
        with self.locked():
            original = self.path.read_text(encoding="utf-8")
            descriptor, name = tempfile.mkstemp(
                prefix=".edit-", suffix=".yaml", dir=self.path.parent
            )
            keep_draft = False
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(original)
                command = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi")
                result = subprocess.run([*command, name], check=False)
                if result.returncode:
                    raise ConfigError(f"editor exited {result.returncode}; configuration unchanged")
                candidate = Configuration(Path(name)).read(warn_unknown=False)
                _check_new_fields(yaml.safe_load(original), candidate)
                self.write(candidate)
            except ConfigError as error:
                keep_draft = True
                raise ConfigError(
                    f"{error}; configuration unchanged; draft saved at {name}"
                ) from error
            finally:
                if not keep_draft:
                    Path(name).unlink(missing_ok=True)
