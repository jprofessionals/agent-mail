from __future__ import annotations

import json
import os
import re
import shlex
import stat
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from agent_mail.config import Configuration
from agent_mail.models import (
    REUSABLE_SESSION_RE,
    AgentId,
    Message,
    QueueKind,
    QueueLocation,
    RoleOwner,
    RoleSuspension,
    WakeEvent,
    WakeMarker,
)

FRONT_MATTER_RE = re.compile(r"\A---\s*\n(?P<header>.*?)\n---(?:\s*\n|\Z)", re.DOTALL)
ROOT_MARKER = ".agent-mail-root"
PATH_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Thread guards parse every message in the spool, and libyaml is about nine times
# faster. Both loaders are safe loaders.
FRONT_MATTER_LOADER: type[yaml.SafeLoader] = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class StoreError(RuntimeError):
    pass


class ParseError(StoreError):
    pass


class AgentMailStore:
    """Filesystem boundary. Callers must always supply an existing spool root."""

    def __init__(self, root: Path, *, config: Configuration | None = None) -> None:
        if not root.is_absolute():
            raise StoreError("agent-mail root must be an absolute path")
        if not root.is_dir():
            raise StoreError(f"agent-mail root does not exist: {root}")
        resolved = root.resolve()
        forbidden = {
            Path(value).resolve()
            for value in os.environ.get("AGENT_MAIL_FORBIDDEN_ROOTS", "").split(os.pathsep)
            if value
        }
        if resolved in forbidden:
            raise StoreError(f"agent-mail root is forbidden in this process: {resolved}")
        if not (resolved / ROOT_MARKER).is_file():
            raise StoreError(f"agent-mail root marker is missing: {resolved / ROOT_MARKER}")
        info = resolved.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
            raise StoreError(
                f"spool must be owned by you and not writable by other users: {resolved}; "
                f"if you own it, run chmod 700 {shlex.quote(str(resolved))}"
            )
        marker = (resolved / ROOT_MARKER).read_text(encoding="utf-8").strip()
        # Early installations used an empty marker for the same queue layout.
        if marker not in {"", "agent-mail-v1", "agent-mail-v2"}:
            raise StoreError(f"unsupported spool format: {marker!r}; upgrade Agent Mail first")
        self.config = config or Configuration()
        self.root = resolved
        self._message_index: dict[str, list[tuple[Path, QueueLocation]]] | None = None
        self._legacy_aliases: dict[str, list[tuple[Path, QueueLocation]]] = {}
        self._legacy_scanned_paths: set[Path] = set()
        self._thread_cache: dict[
            Path, tuple[tuple[int, int, int, int], tuple[str, str, datetime]]
        ] = {}

    def last_session(self, project: str, role: str, tool: str) -> str | None:
        path = self.mutation_path(project, "roles", role) / ".sessions.yaml"
        if path.is_symlink():
            raise ParseError(f"symlink is not allowed for session metadata: {path}")
        if not path.exists():
            return None
        try:
            from agent_mail.templates import _read_bounded

            data = yaml.safe_load(_read_bounded(path))
        except FileNotFoundError:
            return None
        except (OSError, yaml.YAMLError) as error:
            raise ParseError(f"cannot read role session metadata: {path}") from error
        if not isinstance(data, dict) or data.get("schema") != 1:
            raise ParseError(f"invalid role session metadata: {path}")
        from agent_mail.registry import ProjectRegistry

        checkout = ProjectRegistry(self).projects().get(project)
        if (
            data.get("project") != project
            or data.get("role") != role
            or checkout is None
            or data.get("checkout") != str(checkout.checkout.resolve())
        ):
            return None
        sessions = data.get("sessions", {})
        if not isinstance(sessions, dict):
            raise ParseError(f"invalid role sessions: {path}")
        native = sessions.get(tool)
        if native is None:
            return None
        if not isinstance(native, str) or not REUSABLE_SESSION_RE.fullmatch(native):
            raise ParseError(f"invalid saved session: {path}")
        return native if not native.startswith("wake-") else None

    def projects(self) -> list[str]:
        return sorted(
            child.name
            for child in self.root.iterdir()
            if child.is_dir()
            and not child.is_symlink()
            and ((child / "inbox").is_dir() or (child / "roles").is_dir())
            and not child.name.startswith(".")
        )

    def mutation_path(self, *components: str) -> Path:
        current = self.root
        for component in components:
            if PATH_COMPONENT_RE.fullmatch(component) is None or component in {".", ".."}:
                raise StoreError(f"invalid filesystem identifier: {component!r}")
            if current.is_dir():
                # Recheck siblings even when the path exists: exists() also accepts
                # case aliases on macOS, and externally added collisions must be refused.
                for child in current.iterdir():
                    if child.name != component and child.name.casefold() == component.casefold():
                        raise StoreError(
                            f"case-insensitive filesystem identifier collision: {child.name!r} "
                            f"and {component!r} in {current}"
                        )
            current /= component
            if current.is_symlink():
                raise StoreError(f"symlink is not allowed in mutation path: {current}")
            try:
                current.resolve(strict=False).relative_to(self.root)
            except ValueError as error:
                raise StoreError(f"mutation path escapes spool root: {current}") from error
        return current

    def role_owner(self, project: str, role: str) -> RoleOwner | None:
        path = self.mutation_path(project, "roles", role, "owner.yaml")
        try:
            with path.open(encoding="utf-8") as stream:
                data = yaml.safe_load(stream)
                source_mtime = datetime.fromtimestamp(os.fstat(stream.fileno()).st_mtime, UTC)
        except FileNotFoundError:
            return None
        except (OSError, yaml.YAMLError) as error:
            raise ParseError(f"cannot parse {path}: {error}") from error
        if not isinstance(data, dict):
            raise ParseError(f"expected mapping in {path}")
        try:
            agent = AgentId.parse(self._required_str(data, "agent_id", path))
            assigned = self._parse_datetime(data.get("assigned_at"), path, required=False)
            display_name = self._optional_str(data, "display_name", path)
            pid = self._optional_int(data, "pid", path)
            pid_start = self._optional_int(data, "pid_start", path)
            pid_ns = self._optional_int(data, "pid_ns", path)
            boot_id = self._optional_str(data, "boot_id", path)
            spawn_token = self._optional_str(data, "spawn_token", path)
        except (ValueError, TypeError) as error:
            raise ParseError(f"invalid role owner {path}: {error}") from error
        return RoleOwner(
            project,
            role,
            agent,
            display_name,
            assigned,
            source_mtime,
            pid,
            pid_start,
            pid_ns,
            boot_id,
            spawn_token,
        )

    def wake_marker(self, project: str, role: str) -> WakeMarker | None:
        """The in-flight wake marker; anything malformed is a ParseError."""
        path = self.mutation_path(project, "roles", role, "wake.yaml")
        data = self._load_optional_yaml(path)
        if data is None:
            return None
        try:
            created = self._parse_datetime(data.get("created_at"), path, required=True)
            ttl = self._optional_int(data, "ttl_seconds", path)
            if created is None:
                raise ParseError(f"missing datetime in {path}")
            if ttl is None:
                raise ParseError(f"'ttl_seconds' is required in {path}")
            marker = WakeMarker(
                project,
                role,
                self._required_str(data, "spawn_token", path),
                created,
                ttl,
                self._required_str(data, "trigger", path),
            )
            marker.expires_at()  # an absurd ttl must fail here, not in a caller
            return marker
        except (ValueError, TypeError, OverflowError) as error:
            raise ParseError(f"invalid wake marker {path}: {error}") from error

    def role_suspension(self, project: str, role: str) -> RoleSuspension | None:
        """The role's suspension; anything malformed is a ParseError."""
        path = self.mutation_path(project, "roles", role, "suspended.yaml")
        data = self._load_optional_yaml(path)
        if data is None:
            return None
        try:
            suspended_at = self._parse_datetime(data.get("suspended_at"), path, required=True)
            if suspended_at is None:
                raise ParseError(f"missing datetime in {path}")
            return RoleSuspension(
                project,
                role,
                self._required_str(data, "reason", path),
                self._required_str(data, "detail", path),
                suspended_at,
                self._optional_str(data, "thread", path),
            )
        except (ValueError, TypeError, OverflowError) as error:
            raise ParseError(f"invalid suspension {path}: {error}") from error

    def wake_events(self, project: str, role: str) -> list[WakeEvent]:
        """The role's wake log, oldest first. Malformed lines are skipped."""
        path = self.mutation_path(project, "roles", role, "wake-log.jsonl")
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError) as error:
            raise ParseError(f"cannot read {path}: {error}") from error
        events: list[WakeEvent] = []
        for line in lines:
            try:
                data = json.loads(line)
                at = self._parse_datetime(data.get("at"), path, required=True)
                event = data["event"]
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, ParseError):
                continue  # one torn or hand-edited line must not hide the rest
            if not isinstance(event, str) or at is None:
                continue
            token = data.get("spawn_token")
            detail = data.get("detail")
            events.append(
                WakeEvent(
                    event,
                    at,
                    token if isinstance(token, str) else None,
                    detail if isinstance(detail, str) else None,
                )
            )
        return events

    def reap_requeues(self, project: str, role: str) -> list[tuple[datetime, tuple[str, ...]]]:
        """Each owner-died reap in the role's release log: when, and the ids it requeued.

        Raises ParseError when the log cannot be read; malformed lines are skipped.
        """
        path = self.mutation_path(project, "roles", role, "release-log.jsonl")
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError) as error:
            raise ParseError(f"cannot read {path}: {error}") from error
        reaps: list[tuple[datetime, tuple[str, ...]]] = []
        for line in lines:
            try:
                data = json.loads(line)
                if data.get("reason") != "owner-died":
                    continue
                at = self._parse_datetime(data.get("released_at"), path, required=True)
                requeued = data["requeued"]
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, ParseError):
                continue  # a torn or hand-edited line must not hide the rest
            if at is None or not isinstance(requeued, list):
                continue
            reaps.append((at, tuple(item for item in requeued if isinstance(item, str))))
        return reaps

    def role_owners(self, project: str) -> dict[str, RoleOwner]:
        roles = self.root / project / "roles"
        if not roles.is_dir() or roles.is_symlink():
            return {}
        owners: dict[str, RoleOwner] = {}
        for role_dir in sorted(path for path in roles.iterdir() if path.is_dir()):
            owner = self.role_owner(project, role_dir.name)
            if owner is not None:
                owners[role_dir.name] = owner
        return owners

    def roles(self, project: str) -> list[str]:
        roles = self.root / project / "roles"
        if not roles.is_dir() or roles.is_symlink():
            return []
        return sorted(
            path.name for path in roles.iterdir() if path.is_dir() and not path.is_symlink()
        )

    def iter_messages(self, *, include_archive: bool = False) -> Iterator[Message]:
        for path, location in self.iter_message_paths(include_archive=include_archive):
            yield self.parse_message(path, location)

    def iter_message_paths(
        self, *, include_archive: bool = False
    ) -> Iterator[tuple[Path, QueueLocation]]:
        for project in self.projects():
            project_path = self.root / project
            yield from self._paths_in(
                project_path / "inbox",
                QueueLocation(project, QueueKind.SHARED, project_path / "inbox"),
            )
            roles = project_path / "roles"
            if roles.is_dir() and not roles.is_symlink():
                for role_dir in sorted(
                    path for path in roles.iterdir() if path.is_dir() and not path.is_symlink()
                ):
                    for name, queue_kind in (
                        ("inbox", QueueKind.ROLE),
                        ("processing", QueueKind.PROCESSING),
                    ):
                        queue = role_dir / name
                        yield from self._paths_in(
                            queue,
                            QueueLocation(project, queue_kind, queue, role=role_dir.name),
                        )
                    if include_archive:
                        archive = role_dir / "archive"
                        yield from self._paths_in(
                            archive,
                            QueueLocation(project, QueueKind.ARCHIVE, archive, role=role_dir.name),
                        )
            agents = project_path / "agents"
            if agents.is_dir() and not agents.is_symlink():
                for kind_dir in sorted(
                    path for path in agents.iterdir() if path.is_dir() and not path.is_symlink()
                ):
                    for session_dir in sorted(
                        path
                        for path in kind_dir.iterdir()
                        if path.is_dir() and not path.is_symlink()
                    ):
                        try:
                            agent = AgentId(kind_dir.name, session_dir.name)
                        except ValueError:
                            continue
                        for name, queue_kind in (
                            ("inbox", QueueKind.AGENT),
                            ("processing", QueueKind.PROCESSING),
                        ):
                            queue = session_dir / name
                            yield from self._paths_in(
                                queue,
                                QueueLocation(project, queue_kind, queue, agent=agent),
                            )
                        if include_archive:
                            archive = session_dir / "archive"
                            yield from self._paths_in(
                                archive,
                                QueueLocation(project, QueueKind.ARCHIVE, archive, agent=agent),
                            )
            if include_archive:
                archive = project_path / "archive"
                yield from self._paths_in(
                    archive, QueueLocation(project, QueueKind.ARCHIVE, archive)
                )

    def messages(self, *, include_archive: bool = False) -> list[Message]:
        return list(self.iter_messages(include_archive=include_archive))

    def thread_delivery_times(self, threads: set[str]) -> dict[str, dict[str, datetime]]:
        """Scan all queues, caching unchanged delivery metadata between passes.

        Always enumerate and stat files so edits, moves and deletions are seen.
        An incomplete scan raises; a partial count must never clear a guard.
        """
        times: dict[str, dict[str, datetime]] = {thread: {} for thread in threads}
        refreshed = {}
        for path, location in self.iter_message_paths(include_archive=True):
            try:
                info = path.stat()
            except FileNotFoundError:
                continue  # concurrently moved mail will be seen in its new queue
            stamp = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
            cached = self._thread_cache.get(path)
            if cached is not None and cached[0] == stamp:
                metadata = cached[1]
            else:
                try:
                    message = self.parse_message(path, location)
                except StoreError:
                    continue  # malformed mail cannot be assigned to a thread
                metadata = (message.id, message.thread, message.delivered_at)
            refreshed[path] = (stamp, metadata)
            identifier, thread, delivered_at = metadata
            if thread in times:
                times[thread][identifier] = delivered_at
        self._thread_cache = refreshed
        return times

    def find_message(self, message_id: str, *, include_archive: bool = True) -> Message:
        messages = self._messages_by_id(message_id, include_archive=include_archive)
        if not messages:
            self.invalidate_index()
            messages = self._messages_by_id(message_id, include_archive=include_archive)
        if not messages:
            self._scan_unindexed_legacy()
            messages = self._messages_by_id(message_id, include_archive=include_archive)
        if not messages:
            raise StoreError(f"message not found: {message_id}")
        if len(messages) > 1:
            raise StoreError(f"message id is not unique: {message_id}")
        return messages[0]

    def message_exists(self, message_id: str) -> bool:
        try:
            self.find_message(message_id)
        except StoreError as error:
            return not str(error).startswith("message not found:")
        return True

    def invalidate_index(self) -> None:
        self._message_index = None

    def _index(self) -> dict[str, list[tuple[Path, QueueLocation]]]:
        if self._message_index is None:
            index: dict[str, list[tuple[Path, QueueLocation]]] = {}
            for path, location in self.iter_message_paths(include_archive=True):
                index.setdefault(path.stem, []).append((path, location))
            self._message_index = index
        return self._message_index

    def _messages_by_id(self, message_id: str, *, include_archive: bool) -> list[Message]:
        candidates = self._index().get(message_id, []) + self._legacy_aliases.get(message_id, [])
        seen: set[Path] = set()
        messages: list[Message] = []
        for path, location in candidates:
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            if not include_archive and location.kind is QueueKind.ARCHIVE:
                continue
            message = self.parse_message(path, location)
            if message.id == message_id:
                messages.append(message)
        return messages

    def _scan_unindexed_legacy(self) -> None:
        for path, location in self.iter_message_paths(include_archive=True):
            resolved = path.resolve()
            if resolved in self._legacy_scanned_paths:
                continue
            self._legacy_scanned_paths.add(resolved)
            try:
                self.parse_message(path, location)
            except ParseError:
                continue

    def canonical_watch_directories(self) -> list[Path]:
        directories: list[Path] = []
        for project in self.projects():
            base = self.root / project
            for path in (base, base / "inbox", base / "archive"):
                if path.is_dir():
                    directories.append(path)
            roles = base / "roles"
            if roles.is_dir() and not roles.is_symlink():
                directories.append(roles)
                directories.extend(
                    path
                    for role in roles.iterdir()
                    if role.is_dir()
                    for path in (role, role / "inbox", role / "processing", role / "archive")
                    if path.is_dir()
                )
            agents = base / "agents"
            if agents.is_dir() and not agents.is_symlink():
                directories.append(agents)
                for kind in agents.iterdir():
                    if not kind.is_dir() or kind.is_symlink():
                        continue
                    directories.append(kind)
                    for session in kind.iterdir():
                        if session.is_dir() and not session.is_symlink():
                            directories.extend(
                                path
                                for path in (
                                    session,
                                    session / "inbox",
                                    session / "processing",
                                    session / "archive",
                                )
                                if path.is_dir()
                            )
        return sorted(directories)

    def parse_message(self, path: Path, location: QueueLocation, *, draft: bool = False) -> Message:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            raise ParseError(f"cannot read message {path}: {error}") from error
        match = FRONT_MATTER_RE.match(text)
        if match is None:
            raise ParseError(f"missing YAML front matter: {path}")
        try:
            try:
                loaded = yaml.load(match.group("header"), Loader=FRONT_MATTER_LOADER)
            except yaml.YAMLError:
                # libyaml refuses a few headers SafeLoader accepts, such as an escaped
                # surrogate. Losing one would undercount a thread guard and clear it.
                loaded = yaml.safe_load(match.group("header"))
        except yaml.YAMLError as error:
            raise ParseError(f"invalid YAML front matter in {path}: {error}") from error
        if not isinstance(loaded, dict):
            raise ParseError(f"front matter is not a mapping: {path}")
        data: dict[str, Any] = loaded
        try:
            delivered = self._parse_datetime(data.get("delivered_at"), path, required=False)
            if delivered is None:
                try:
                    delivered = datetime.fromtimestamp(path.stat().st_mtime, UTC)
                except OSError as error:
                    raise ParseError(f"cannot stat message {path}: {error}") from error
            from_agent, from_error = self._optional_agent(data, "from_agent", path)
            to_agent, to_error = self._optional_agent(data, "to_agent", path)
            claimed_by, claimed_by_error = self._optional_agent(data, "claimed_by", path)
            protocol, protocol_error = self._protocol(data, path)
            routing_errors = [
                error for error in (protocol_error, from_error, to_error, claimed_by_error) if error
            ]
            if protocol in {2, 3}:
                if from_agent is None and not draft:
                    routing_errors.append(
                        f"protocol {protocol} message is missing valid from_agent"
                    )
                if not draft and data.get("delivered_at") is None:
                    routing_errors.append(f"protocol {protocol} message is missing delivered_at")
                if not draft and path.stem != data.get("id"):
                    routing_errors.append(f"protocol {protocol} filename does not match id")
            if protocol == 3 and to_agent is not None and data.get("to_role") is not None:
                routing_errors.append("protocol 3 message cannot target both role and agent")
            message = Message(
                protocol=protocol,
                id=self._required_str(data, "id", path),
                thread=self._required_str(data, "thread", path),
                from_project=self._required_str(data, "from", path),
                to_project=self._required_str(data, "to", path),
                type=self._required_str(data, "type", path),
                status=self._required_str(data, "status", path),
                needs_reply=self._boolean(data, "needs_reply", path, required=draft),
                path=path.resolve(),
                location=location,
                delivered_at=delivered,
                in_reply_to=self._optional_str(data, "in_reply_to", path),
                from_agent=from_agent,
                from_agent_name=self._optional_str(data, "from_agent_name", path),
                from_role=self._optional_str(data, "from_role", path),
                to_agent=to_agent,
                to_role=self._optional_str(data, "to_role", path),
                claimed_by=claimed_by,
                claimed_role=self._optional_str(data, "claimed_role", path),
                claimed_from=self._optional_str(data, "claimed_from", path),
                claimed_at=self._parse_datetime(data.get("claimed_at"), path, required=False),
                routing_errors=tuple(routing_errors),
                raw=data,
            )
            if not draft and path.resolve().is_relative_to(self.root):
                self._remember_message_id(message)
            return message
        except (TypeError, ValueError) as error:
            raise ParseError(f"invalid message {path}: {error}") from error

    @staticmethod
    def _boolean(data: dict[str, Any], key: str, path: Path, *, required: bool) -> bool:
        if key not in data:
            if required:
                raise ValueError(f"missing {key!r} in {path}")
            return False
        value = data[key]
        if not isinstance(value, bool):
            raise ValueError(f"{key!r} must be true or false in {path}")
        return value

    def _remember_message_id(self, message: Message) -> None:
        path = message.path
        self._legacy_scanned_paths.add(path)
        if path.stem == message.id:
            return
        aliases = self._legacy_aliases.setdefault(message.id, [])
        aliases[:] = [item for item in aliases if item[0] != path]
        aliases.append((path, message.location))

    def _paths_in(
        self, directory: Path, location: QueueLocation
    ) -> Iterator[tuple[Path, QueueLocation]]:
        if not directory.is_dir() or directory.is_symlink():
            return
        for path in sorted(directory.glob("*.md")):
            if not path.name.endswith(".tmp"):
                yield path, location

    @staticmethod
    def _protocol(data: dict[str, Any], path: Path) -> tuple[int | None, str | None]:
        value = data.get("protocol")
        if value is None:
            return None, None
        if isinstance(value, bool) or not isinstance(value, int):
            return None, f"invalid protocol in {path}: {value!r}"
        if value not in {2, 3}:
            return value, f"unsupported protocol: {value}"
        return value, None

    @staticmethod
    def _load_optional_yaml(path: Path) -> dict[str, Any] | None:
        """A YAML mapping, None when the file is absent, ParseError otherwise."""
        try:
            value = yaml.safe_load(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
            raise ParseError(f"cannot parse {path}: {error}") from error
        if not isinstance(value, dict):
            raise ParseError(f"expected mapping in {path}")
        return value

    @staticmethod
    def _required_str(data: dict[str, Any], key: str, path: Path) -> str:
        value = data.get(key)
        if not isinstance(value, str) or not value:
            raise ParseError(f"{key!r} must be a non-empty string in {path}")
        return value

    @staticmethod
    def _optional_str(data: dict[str, Any], key: str, path: Path) -> str | None:
        value = data.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ParseError(f"{key!r} must be a non-empty string in {path}")
        return value

    @staticmethod
    def _optional_int(data: dict[str, Any], key: str, path: Path) -> int | None:
        value: object = data.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ParseError(f"{key!r} must be a positive integer in {path}")
        return value

    @classmethod
    def _optional_agent(
        cls, data: dict[str, Any], key: str, path: Path
    ) -> tuple[AgentId | None, str | None]:
        value = cls._optional_str(data, key, path)
        if value is None:
            return None, None
        try:
            return AgentId.parse(value), None
        except ValueError:
            return None, f"invalid {key}: {value}"

    @staticmethod
    def _parse_datetime(value: Any, path: Path, *, required: bool) -> datetime | None:
        if value is None:
            if required:
                raise ParseError(f"missing datetime in {path}")
            return None
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            raise ParseError(f"invalid datetime in {path}: {value!r}")
        if parsed.tzinfo is None:
            raise ParseError(f"datetime must include timezone in {path}")
        return parsed.astimezone(UTC)
