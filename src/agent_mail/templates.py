"""Role templates: built-in defaults overlaid field by field with the project's own role files."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

from agent_mail.config import ConfigError, Configuration, warn_unknown_fields

# agent-sessions accepts [A-Za-z0-9_.-]{1,64}; the leading character also keeps
# the name from being "." or ".." when it becomes a path component.
ROLE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TOOLS = ("codex", "claude")
LIFECYCLES = ("ephemeral", "grace", "persistent")
TEMPLATE_FIELDS = frozenset(
    {"tool", "lifecycle", "prompt", "prompt_file", "tool_args", "model", "effort"}
)
PROJECT_ROLES_DIR = Path(".agent-mail/roles")
# Role files and prompt files are read on every status refresh; keep them small.
MAX_TEMPLATE_BYTES = 64 * 1024

BUILTIN_TEMPLATES: dict[str, dict[str, str]] = {
    "default": {
        "tool": "codex",
        "lifecycle": "ephemeral",
        "prompt": "Handle the request in the message as this role would, within this "
        "repository. Reply with what you did or decided.",
    },
    "reviewer": {
        "tool": "codex",
        "lifecycle": "ephemeral",
        "prompt": "Review the change or artefact the message points to. Report concrete "
        "defects with file and line references, separate blocking issues from advice, "
        "and say plainly when you found nothing.\n\n"
        "When the message names a GitHub pull request or GitLab merge request, post the "
        "review there so the discussion stays with the change. On GitHub, post one review "
        "with gh api repos/{owner}/{repo}/pulls/{number}/reviews and event COMMENT: an "
        "inline comment on the changed line each finding concerns, and a body with the "
        "summary and verdict. On GitLab, use glab api to open a discussion on each such "
        "line and add a note with the summary. A finding on a line outside the diff goes "
        "in the summary. Start the summary with 'Review by the agent-mail reviewer.', "
        "since it posts under a person's account, and never approve or request changes. "
        "Then reply with the link to the posted review and a one-line verdict instead of "
        "the full findings. If posting fails, reply with the full findings and why "
        "posting failed.",
    },
    "brainstormer": {
        "tool": "codex",
        "lifecycle": "ephemeral",
        "prompt": "Explore the question in the message. Offer several distinct options "
        "with their trade-offs and a recommendation. Do not implement anything.",
    },
    "qa": {
        "tool": "codex",
        "lifecycle": "ephemeral",
        "prompt": "Test the behaviour the message describes against its acceptance "
        "criteria. Report each check you ran, its result, and any defect with steps to "
        "reproduce.",
    },
    "product-owner": {
        "tool": "codex",
        "lifecycle": "ephemeral",
        "prompt": "Decide scope and priority questions for this project. Answer with a "
        "clear decision and the reason; ask for missing information instead of guessing.",
    },
    "senior-developer": {
        "tool": "codex",
        "lifecycle": "ephemeral",
        "prompt": "Implement the explicitly assigned work package within this project's "
        "instructions and authority boundaries. Add the required tests, run applicable "
        "checks, and report evidence. Escalate scope and architecture decisions; "
        "leave independent review and orchestrator-owned tracking to their owners.",
    },
    "domain-expert": {
        "tool": "codex",
        "lifecycle": "ephemeral",
        "prompt": "Answer domain questions from the project's documentation and code. "
        "Cite the sources you used and say when the answer is uncertain.",
    },
}
BUILTIN_ROLES = frozenset(BUILTIN_TEMPLATES) - {"default"}

# Model and effort per role and tool, kept apart from the templates so a project
# that switches a role's tool still gets a sensible pair, and so the next change
# to the clients' model lists is one edit here. Claude takes family aliases,
# which follow the newest model; Codex takes exact names. A role without a row
# uses default's. Woken sessions run unwatched, so no role gets a small model.
ROLE_MODELS: dict[str, dict[str, tuple[str, str]]] = {
    # Its scope is unknown and it may implement, so it thinks hard.
    "default": {"codex": ("gpt-6.1-sol", "high"), "claude": ("opus", "high")},
    # A missed defect costs the most, and a review is short enough to afford depth.
    "reviewer": {"codex": ("gpt-6-astra", "high"), "claude": ("opus", "xhigh")},
    # Judgement matters, but the questions are small; more effort adds only tokens.
    "brainstormer": {"codex": ("gpt-6-astra", "medium"), "claude": ("opus", "medium")},
    "product-owner": {"codex": ("gpt-6-astra", "medium"), "claude": ("opus", "medium")},
    # Mostly running tools and reading output.
    "qa": {"codex": ("gpt-6.1-sol", "medium"), "claude": ("sonnet", "medium")},
    # Looking things up and citing them rewards careful reading, not reasoning.
    "domain-expert": {"codex": ("gpt-6.1-sol", "low"), "claude": ("sonnet", "low")},
}
# Codex -c overrides a role needs to do its job. The reviewer posts to GitHub or
# GitLab, which workspace-write's sandbox blocks unless network access is on.
# Claude has no sandbox switch; its example role grants gh and glab instead. A
# project that sets the same key in tool_args wins.
ROLE_CODEX_CONFIG: dict[str, tuple[str, ...]] = {
    "reviewer": ("sandbox_workspace_write.network_access=true",),
}
EFFORTS = {
    "codex": ("low", "medium", "high", "xhigh", "max", "ultra"),
    "claude": ("low", "medium", "high", "xhigh", "max"),
}
# A model name becomes a client flag's value; rejecting anything else catches a
# pasted flag or stray whitespace before a launch fails in a terminal tab.
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}$")


class TemplateSource(StrEnum):
    CENTRAL = "central"
    PROJECT = "project"
    BUILTIN = "builtin"
    DEFAULT = "default"
    MISSING_CHECKOUT = "missing-checkout"


class TemplateError(ValueError):
    """The role has a template, but configuration makes it unwakeable."""


@dataclass(frozen=True)
class RoleTemplate:
    role: str
    source: TemplateSource
    tool: str
    lifecycle: str
    prompt: str
    tool_args: tuple[str, ...] = ()
    # Empty leaves the choice to the client's own configuration.
    model: str = ""
    effort: str = ""
    # Built-in codex -c overrides from ROLE_CODEX_CONFIG.
    codex_config: tuple[str, ...] = ()
    auto_launch: bool = True
    context: str = "fresh"
    adapter: dict[str, Any] | None = None
    environment: tuple[str, ...] = ()
    routing_reason: str = "role-default"
    field_sources: dict[str, str] | None = None
    instruction_files: tuple[str, ...] = ()

    def launch_args(self) -> tuple[str, ...]:
        """The tool's arguments: model, effort and codex_config, then tool_args.

        A model, effort or config key already set in tool_args wins and the
        template's flag is left out, because codex refuses a repeated -m.
        """
        if self.adapter is not None:
            adapter_args: list[str] = []
            for key, value in (("model_args", self.model), ("effort_args", self.effort)):
                if value:
                    adapter_args.extend(
                        arg.replace("{model}", self.model).replace("{effort}", self.effort)
                        for arg in self.adapter.get(key, [])
                    )
            return (*adapter_args, *self.tool_args)
        codex = self.tool == "codex"
        model_flags = ("-m", "--model") if codex else ("--model",)
        args: list[str] = []
        if self.model and _without_flag(self.tool_args, *model_flags) == self.tool_args:
            args += [model_flags[0], self.model]
        without_effort = (
            _without_codex_effort(self.tool_args)
            if codex
            else _without_flag(self.tool_args, "--effort")
        )
        if self.effort and without_effort == self.tool_args:
            if codex:
                args += ["-c", f'model_reasoning_effort="{self.effort}"']
            else:
                args += ["--effort", self.effort]
        for override in self.codex_config:
            key = override.partition("=")[0]
            if not any(f"{key}=" in arg for arg in self.tool_args):
                args += ["-c", override]
        return (*args, *self.tool_args)


def _without_flag(args: tuple[str, ...], *flags: str) -> tuple[str, ...]:
    """Drop a flag and its value, including the --flag=value and -fvalue spellings."""
    attached = tuple(flag if len(flag) == 2 else f"{flag}=" for flag in flags)
    kept: list[str] = []
    remaining = iter(args)
    for arg in remaining:
        if arg in flags:
            next(remaining, None)
        elif not arg.startswith(attached):
            kept.append(arg)
    return tuple(kept)


def _without_codex_effort(args: tuple[str, ...]) -> tuple[str, ...]:
    """Drop only an override whose key is the effort; other values may mention it."""

    def sets_effort(override: str) -> bool:
        return override.partition("=")[0].strip() == "model_reasoning_effort"

    kept: list[str] = []
    remaining = iter(args)
    for arg in remaining:
        if arg in ("-c", "--config"):
            value = next(remaining, None)
            if value is None or not sets_effort(value):
                kept += [arg] if value is None else [arg, value]
        elif not (
            (arg.startswith("--config=") and sets_effort(arg.removeprefix("--config=")))
            or (arg.startswith("-c") and sets_effort(arg[2:]))
        ):
            kept.append(arg)
    return tuple(kept)


def with_launch_overrides(
    template: RoleTemplate, *, model: str | None = None, effort: str | None = None
) -> RoleTemplate:
    """One run's model and effort, replacing the template's wherever it set them.

    A value in tool_args would otherwise win over the override in launch_args.
    """
    if model is not None and MODEL_NAME_RE.fullmatch(model) is None:
        raise TemplateError(f"model is not a valid model name: {model!r}")
    if effort is not None and effort not in EFFORTS.get(template.tool, EFFORTS["codex"]):
        raise TemplateError(f"unsupported effort for {template.tool}: {effort!r}")
    tool_args = template.tool_args
    if template.adapter is not None:
        # A silently ignored override would run the wrong model.
        for key, value in (("model_args", model), ("effort_args", effort)):
            if value is None:
                continue
            if not template.adapter.get(key):
                raise TemplateError(f"{template.tool} adapter has no {key}")
            # An adapter's flag syntax is unknown, so its tool_args cannot be rewritten
            # safely; repeating a flag or deleting another setting would both be wrong.
            if tool_args:
                raise TemplateError(
                    f"--model and --effort cannot override an adapter template with tool_args: "
                    f"{template.tool}"
                )
    elif template.tool == "codex":
        if model is not None:
            tool_args = _without_flag(tool_args, "-m", "--model")
        if effort is not None:
            tool_args = _without_codex_effort(tool_args)
    else:
        if model is not None:
            tool_args = _without_flag(tool_args, "--model")
        if effort is not None:
            tool_args = _without_flag(tool_args, "--effort")
    return replace(
        template,
        model=template.model if model is None else model,
        effort=template.effort if effort is None else effort,
        tool_args=tool_args,
    )


def template_source(
    checkout: Path | None,
    role: str,
    *,
    project: str | None = None,
    config: Configuration | None = None,
) -> TemplateSource | None:
    if ROLE_NAME_RE.fullmatch(role) is None:
        return None
    try:
        source = _template_source(checkout, role)
        central = (config or Configuration()).read()
        project_roles = central.get("projects", {}).get(project, {}).get("roles", {})
        if role in central.get("roles", {}) or role in project_roles:
            if checkout is None or not checkout.is_dir():
                return TemplateSource.MISSING_CHECKOUT
            return source if source is TemplateSource.PROJECT else TemplateSource.CENTRAL
        return source
    except OSError:
        # An unreadable checkout or roles directory hides whether a template
        # exists. That is a configuration error for any role, not a dead letter.
        return TemplateSource.MISSING_CHECKOUT


def _template_source(checkout: Path | None, role: str) -> TemplateSource | None:
    if checkout is None or not checkout.is_dir():
        # Waking needs a checkout to start in. For a known role that is a
        # configuration error, not a dead letter: the fixes differ.
        return TemplateSource.MISSING_CHECKOUT if role in BUILTIN_ROLES else None
    roles = checkout / PROJECT_ROLES_DIR
    if roles.is_dir():
        names = [path.stem for path in roles.glob("*.yaml")]
        if len({name.casefold() for name in names}) != len(names):
            raise TemplateError("case-insensitive role collision in checkout templates")
    if (roles / f"{role}.yaml").is_file():
        return TemplateSource.PROJECT
    if role in BUILTIN_ROLES:
        return TemplateSource.BUILTIN
    # Ungated, a typo'd role name would launch a tool-enabled agent, so waking
    # an untemplated role requires the project to opt in with default.yaml.
    if (roles / "default.yaml").is_file():
        return TemplateSource.DEFAULT
    return None


def load_template(
    checkout: Path | None,
    role: str,
    *,
    tool: str | None = None,
    project: str | None = None,
    config: Configuration | None = None,
    sender_harness: str | None = None,
    sender_role: str | None = None,
    sender_project: str | None = None,
    unattended: bool = False,
) -> RoleTemplate | None:
    """Resolve a role's template, or None when it has none (a dead letter).

    Built-in values are overlaid field by field with the project's
    .agent-mail/roles/<role>.yaml, or default.yaml for opted-in roles.
    Raises TemplateError for anything that makes the role unwakeable.
    """
    if ROLE_NAME_RE.fullmatch(role) is None:
        raise TemplateError(f"invalid role name: {role!r}")
    config = config or Configuration()
    try:
        source = template_source(checkout, role, project=project, config=config)
        central = config.role_policy(project, role)
    except ConfigError as error:
        raise TemplateError(str(error)) from error
    if source is None:
        return None
    if source is TemplateSource.MISSING_CHECKOUT or checkout is None:
        raise TemplateError("the project has no readable registered checkout")
    roles = checkout / PROJECT_ROLES_DIR
    if source is TemplateSource.PROJECT:
        base = BUILTIN_TEMPLATES.get(role, BUILTIN_TEMPLATES["default"])
        override = _read_override(roles / f"{role}.yaml", checkout)
    elif source in {TemplateSource.BUILTIN, TemplateSource.CENTRAL}:
        base, override = BUILTIN_TEMPLATES.get(role, BUILTIN_TEMPLATES["default"]), {}
    else:
        base = BUILTIN_TEMPLATES["default"]
        override = _read_override(roles / "default.yaml", checkout)
    if "prompt_file" in central:
        central["prompt"] = _read_prompt_file(central.pop("prompt_file"), checkout)
    if unattended:
        for field in ("tool", "lifecycle"):
            if field in override and override[field] != central.get(field, base[field]):
                raise TemplateError(f"checkout {field} requires matching operator configuration")
    if unattended and "tool_args" in override:
        approved = (
            central.get("profiles", {})
            .get(override.get("tool", central.get("tool", base["tool"])), {})
            .get(
                "tool_args",
                central.get("tool_args", [])
                if override.get("tool", central.get("tool", base["tool"]))
                == central.get("tool", base["tool"])
                else [],
            )
        )
        if override["tool_args"] != approved:
            raise TemplateError("checkout tool_args require matching operator configuration")
    if "tool" in override and override["tool"] != central.get("tool", base["tool"]):
        for field in ("model", "effort", "tool_args"):
            central.pop(field, None)
    checkout_override = override
    central.update(override)
    merged = {**base, **central}
    routing_reason = "role-default"
    configured_tool = merged["tool"]
    if merged["lifecycle"] not in LIFECYCLES:
        raise TemplateError(
            f"lifecycle must be one of {', '.join(LIFECYCLES)}, not {merged['lifecycle']!r}"
        )
    adapters = config.effective().get("harnesses", {})
    rules = merged.get("sender_rules", []) if sender_harness in {*TOOLS, *adapters} else []
    for index, rule in enumerate(rules):
        if (
            sender_project is not None
            and sender_project != project
            and rule.get("project") != sender_project
        ):
            continue
        if "project" in rule and rule["project"] != sender_project:
            continue
        if ("harness" not in rule or rule["harness"] == sender_harness) and (
            "role" not in rule or rule["role"] == sender_role
        ):
            if rule["tool"] not in merged.get("profiles", {}):
                raise TemplateError("sender routing requires an explicit operator-approved profile")
            merged["tool"] = rule["tool"]
            routing_reason = f"sender-rule[{index}]"
            break
    if tool is not None:
        merged["tool"] = tool
        routing_reason = "explicit-tool"
    selected_tool = merged["tool"]
    details = config.explain(project, role, tool=selected_tool)
    central = details["values"]
    if "prompt_file" in central:
        central["prompt"] = _read_prompt_file(central.pop("prompt_file"), checkout)
        details["sources"]["prompt"] = details["sources"].pop("prompt_file")
    applicable_override = dict(checkout_override)
    if selected_tool != configured_tool:
        for field in ("model", "effort", "tool_args"):
            applicable_override.pop(field, None)
    merged = {**base, **central, **applicable_override, "tool": selected_tool}
    sources = {field: "builtin" for field in base}
    sources.update(details["sources"])
    for field in ("model", "effort", "instructions", "auto_launch", "context", "environment"):
        sources.setdefault(field, "builtin")
    filename = roles / ("default.yaml" if source is TemplateSource.DEFAULT else f"{role}.yaml")
    sources.update({field: str(filename) for field in applicable_override})
    if routing_reason != "role-default":
        sources["tool"] = routing_reason
    else:
        sources["tool"] = (
            str(filename)
            if "tool" in applicable_override
            else config.explain(project, role)["sources"].get("tool", "builtin")
        )
    tool_args = merged.get("tool_args", ())
    adapters = config.effective().get("harnesses", {})
    if merged["tool"] not in {*TOOLS, *adapters}:
        raise TemplateError(f"tool must be one of {', '.join(TOOLS)}, not {merged['tool']!r}")
    if not merged["prompt"].strip():
        raise TemplateError("prompt is empty")
    tool = merged["tool"]
    model, effort = ROLE_MODELS.get(role, ROLE_MODELS["default"]).get(tool, ("", ""))
    model = merged.get("model", model)
    effort = merged.get("effort", effort)
    if model and MODEL_NAME_RE.fullmatch(model) is None:
        raise TemplateError(f"model is not a valid model name: {model!r}")
    if effort and effort not in EFFORTS.get(
        tool, ("low", "medium", "high", "xhigh", "max", "ultra")
    ):
        raise TemplateError(f"unsupported effort for {tool}: {effort!r}")
    instruction_paths: dict[str, str] = {}
    for name in merged.get("instructions", []):
        # Validate even duplicate aliases; deduplication must not bless symlinks.
        content = _read_prompt_file(name, checkout)
        instruction_paths.setdefault(str((checkout / name).resolve()), content)
    names = list(instruction_paths)
    instructions = list(instruction_paths.values())
    prompt = "\n\n".join([*instructions, merged["prompt"].strip()])
    if len(prompt.encode()) > MAX_TEMPLATE_BYTES:
        raise TemplateError("combined instructions and charter exceed 64 KiB")
    return RoleTemplate(
        role,
        source,
        tool,
        merged["lifecycle"],
        prompt,
        tuple(tool_args),
        model,
        effort,
        ROLE_CODEX_CONFIG.get(role, ()) if tool == "codex" else (),
        merged.get("auto_launch", True),
        merged.get("context", "fresh"),
        adapters.get(tool),
        tuple(merged.get("environment", [])),
        routing_reason,
        sources,
        tuple(names),
    )


def role_config(
    checkout: Path | None,
    role: str,
    *,
    tool: str | None = None,
    project: str | None = None,
    config: Configuration | None = None,
    explain: bool = False,
) -> dict[str, Any]:
    """Read the same resolved charter and runtime policy used by the wake daemon."""
    template = load_template(checkout, role, tool=tool, project=project, config=config)
    if template is None:
        raise TemplateError(f"no template for role: {role}")
    result = {
        "schema_version": 1,
        "event": "role-config",
        "role": template.role,
        "source": str(template.source),
        "tool": template.tool,
        "lifecycle": template.lifecycle,
        "prompt": template.prompt,
        "model": template.model,
        "effort": template.effort,
        "tool_args": list(template.tool_args),
        "launch_args": list(template.launch_args()),
        "auto_launch": template.auto_launch,
        "context": template.context,
        "soul_source": list(template.instruction_files),
        "routing_reason": template.routing_reason,
    }
    if explain:
        result["sources"] = template.field_sources
        result["instruction_files"] = list(template.instruction_files)
    return result


def _first_line(error: BaseException) -> str:
    # PyYAML errors span several lines; the TUI shows the reason on one.
    lines = str(error).strip().splitlines()
    return lines[0] if lines else type(error).__name__


def _read_bounded(path: Path, *, private: bool = False, allowed_root: Path | None = None) -> str:
    """Read a small regular UTF-8 file without blocking on FIFOs or devices."""
    try:
        parent = path.parent.resolve()
        if allowed_root is not None and not parent.is_relative_to(allowed_root.resolve()):
            raise TemplateError(f"file escapes the checkout: {path}")
        directory = os.open(parent.anchor, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for component in parent.parts[1:]:
                following = os.open(
                    component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
                os.close(directory)
                directory = following
                directory_info = os.fstat(directory)
                if (
                    private
                    and directory_info.st_mode & 0o022
                    and not (directory_info.st_mode & stat.S_ISVTX)
                ):
                    raise TemplateError(f"configuration parent is writable by others: {path}")
            descriptor = os.open(
                path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
            )
        finally:
            os.close(directory)
    except (OSError, ValueError) as error:
        raise TemplateError(f"cannot read {path}: {_first_line(error)}") from error
    try:
        info = os.fstat(descriptor)
        if private and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022):
            raise TemplateError(f"file must be owned by you and not writable by others: {path}")
        if not stat.S_ISREG(info.st_mode):
            raise TemplateError(f"{path} is not a regular file")
        if info.st_size > MAX_TEMPLATE_BYTES:
            raise TemplateError(f"{path} is larger than 64 KiB")
        data = b""
        while len(data) <= MAX_TEMPLATE_BYTES:
            chunk = os.read(descriptor, MAX_TEMPLATE_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
    except OSError as error:
        raise TemplateError(f"cannot read {path}: {_first_line(error)}") from error
    finally:
        os.close(descriptor)
    if len(data) > MAX_TEMPLATE_BYTES:
        raise TemplateError(f"{path} is larger than 64 KiB")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise TemplateError(f"{path} is not UTF-8: {_first_line(error)}") from error


def _read_override(path: Path, checkout: Path) -> dict[str, Any]:
    text = _read_bounded(path, allowed_root=checkout)
    try:
        loaded: Any = yaml.safe_load(text)
    except (ValueError, yaml.YAMLError, RecursionError) as error:
        raise TemplateError(f"cannot parse {path}: {_first_line(error)}") from error
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise TemplateError(f"{path} must be a mapping")
    if not all(isinstance(key, str) for key in loaded):
        raise TemplateError(f"template keys must be strings in {path}")
    unknown = sorted(set(loaded) - TEMPLATE_FIELDS)
    warn_unknown_fields(path.absolute(), tuple(unknown))
    loaded = {key: value for key, value in loaded.items() if key in TEMPLATE_FIELDS}
    if "prompt" in loaded and "prompt_file" in loaded:
        raise TemplateError(f"{path} sets both prompt and prompt_file")
    result: dict[str, Any] = {}
    for key, value in loaded.items():
        if key == "tool_args":
            if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
                raise TemplateError(f"tool_args must be a list of strings in {path}")
        elif not isinstance(value, str):
            raise TemplateError(f"{key} must be a string in {path}")
        result[key] = value
    if "prompt_file" in result:
        result["prompt"] = _read_prompt_file(result.pop("prompt_file"), checkout)
    return result


def _read_prompt_file(relative: str, checkout: Path) -> str:
    try:
        root = checkout.resolve()
        candidate = root / relative
        if candidate.is_symlink() or any(
            parent.is_symlink()
            for parent in candidate.parents
            if parent != root and parent.is_relative_to(root)
        ):
            raise TemplateError(f"instruction file must not be a symlink: {relative!r}")
        target = candidate.resolve()
    except (OSError, ValueError) as error:
        raise TemplateError(
            f"cannot resolve prompt_file {relative!r}: {_first_line(error)}"
        ) from error
    if not target.is_relative_to(root):
        raise TemplateError(f"prompt_file escapes the checkout: {relative!r}")
    return _read_bounded(candidate, allowed_root=root)
