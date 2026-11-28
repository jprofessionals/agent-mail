from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from agent_mail import __version__
from agent_mail.config import WAKE_DEFAULTS, Configuration, mkdir_private
from agent_mail.direct import DirectRunError, direct_environment, direct_run, execute
from agent_mail.hooks import run_reply_wait_hook, run_session_start_hook
from agent_mail.launcher import LAUNCHERS, AgentSessionsLauncher, AutoLauncher, BuiltinLauncher
from agent_mail.models import (
    FEEDBACK_IMPACTS,
    FEEDBACK_KINDS,
    FEEDBACK_SURFACES,
    AgentId,
    QueueKind,
)
from agent_mail.notifications import unclaimed_roles
from agent_mail.processing import set_processing_paused
from agent_mail.registry import ProjectRegistry
from agent_mail.services import MailOperations, OperationError
from agent_mail.session import (
    check_mailbox,
    mailbox_scope,
    resolve_agent,
    resolve_project,
    session_context,
    wait_for_mail,
)
from agent_mail.status import StatusEngine
from agent_mail.store import AgentMailStore, StoreError
from agent_mail.templates import (
    TemplateError,
    load_template,
    role_config,
    with_launch_overrides,
)
from agent_mail.tui import AgentMailTUI
from agent_mail.wait_budget import (
    WAIT_BUDGET_VARIABLE,
    budgeted_wait,
    configured_wait_budget,
    parse_wait_budget,
)
from agent_mail.wake import WakeConfig
from agent_mail.waked import DaemonLockError, WakeDaemon, instance_lock
from agent_mail.watcher import QueueMonitor, polling_or_inotify

DEFAULT_CLI_WAIT_SECONDS = 60.0
WAIT_EXIT_CODES = {"mail-wait-timeout": 124, "mail-wait-budget-exhausted": 3}


def non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}") from None
    if number < 0:
        raise argparse.ArgumentTypeError(f"must not be negative: {number}")
    return number


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"must be a positive integer: {value!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer: {number}")
    return number


def positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"must be a positive number: {value!r}") from None
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive number: {value!r}")
    return number


def wait_timeout(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError(f"must be a finite, non-negative number: {value!r}")
    return number


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="agent-mail")
    result.add_argument("--version", action="version", version=f"agent-mail {__version__}")
    result.add_argument(
        "--root",
        type=Path,
        default=None,
        help="marked spool root (overrides AGENT_MAIL_ROOT and central config)",
    )
    commands = result.add_subparsers(dest="command", required=True)

    config = commands.add_parser("config", help="manage central global/project/role configuration")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    config_init = config_commands.add_parser("init", help="create config and a private spool")
    config_init.add_argument("--spool", type=Path)
    config_show = config_commands.add_parser("show")
    config_show.add_argument("--explain", action="store_true")
    config_show.add_argument("--project")
    config_show.add_argument("--role", default="default")
    for action in ("path", "validate", "edit"):
        config_commands.add_parser(action)
    config_import = config_commands.add_parser(
        "import-roles", help="review/import legacy checkout role settings into operator config"
    )
    config_import.add_argument("--project", required=True)
    config_import.add_argument(
        "--apply", action="store_true", help="approve and save reviewed settings"
    )
    config_set = config_commands.add_parser(
        "set", help="set a dotted key or JSON Pointer to YAML value"
    )
    config_set.add_argument("key")
    config_set.add_argument("value")
    config_unset = config_commands.add_parser("unset")
    config_unset.add_argument("key")
    doctor = commands.add_parser(
        "doctor", help="check installation and configured launch dependencies"
    )
    doctor.add_argument("--json", action="store_true")

    setup = commands.add_parser(
        "setup", help="generate reviewable client and service configuration"
    )
    setup.add_argument("--output", required=True, type=Path)
    skill = commands.add_parser(
        "skill", help="install or uninstall the bundled, version-matched skill"
    )
    skill.add_argument("action", choices=("install", "uninstall"))
    skill.add_argument("--target", type=Path, default=Path.home() / ".agents/skills")

    status = commands.add_parser("status", help="derive whole-system message state")
    add_scope_arguments(status)
    status.add_argument("--json", action="store_true")
    status.add_argument("--state", action="append", default=[])
    status.add_argument(
        "--history", action="store_true", help="show archived mail instead of open mail"
    )

    for name in ("pause", "resume"):
        control = commands.add_parser(name, help=f"{name} new processing across the spool")
        control.add_argument("--json", action="store_true")

    listen = commands.add_parser("listen", help="foreground filesystem listener for one project")
    listen.add_argument("--project", required=True)
    listen.add_argument("--json", action="store_true")

    monitor = commands.add_parser(
        "monitor-unclaimed", help="report unowned role queues that have pending mail"
    )
    monitor.add_argument("--project", action="append", default=[])
    monitor.add_argument("--once", action="store_true")
    monitor.add_argument("--json", action="store_true")

    reap = commands.add_parser("reap", help="release roles whose recorded owner process has died")
    reap.add_argument("--project", action="append", default=[])
    reap.add_argument("--json", action="store_true")
    waked = commands.add_parser(
        "waked", help="start sessions for roles with pending mail and no live owner"
    )
    waked.add_argument("--project", action="append", default=[])
    waked.add_argument("--once", action="store_true", help="run one pass and exit")
    waked.add_argument(
        "--dry-run",
        action="store_true",
        help="with --once: one pass that launches nothing and writes no wake state",
    )
    waked.add_argument("--agent-sessions", default="agent-sessions")
    waked.add_argument("--backend", choices=("auto", "builtin", "agent-sessions"), default=None)
    waked.add_argument("--launcher", choices=LAUNCHERS, default=None)
    waked.add_argument("--no-hold", action="store_true")
    waked.add_argument("--max-concurrent-wakes", type=positive_int, default=None)
    waked.add_argument("--wakes-per-role-per-hour", type=positive_int, default=None)
    waked.add_argument("--exchanges-per-thread", type=positive_int, default=None)
    waked.add_argument("--in-flight-ttl", type=positive_int, default=None)
    waked.add_argument("--requeues-per-message", type=positive_int, default=None)
    waked.add_argument("--interval", type=positive_float, default=None)
    waked.add_argument("--default-idle-timeout", default=None)

    context = commands.add_parser("context", help="resolve this session's project and role")
    context.add_argument("--project")
    context.add_argument("--agent-id")
    context.add_argument("--role")
    context.add_argument("--json", action="store_true")

    exit_mail = commands.add_parser(
        "exit", help="relinquish this session's selected or sole Agent Mail role"
    )
    exit_mail.add_argument("--project")
    exit_mail.add_argument("--agent-id")
    exit_mail.add_argument("--role")
    exit_mail.add_argument("--json", action="store_true")

    check = commands.add_parser("check", help="check this session's selected mailbox")
    add_mailbox_arguments(check)
    check.add_argument("--json", action="store_true")

    wait = commands.add_parser(
        "wait",
        help=(
            "wait once for a specific expected reply (--reply-to or --thread); "
            "bounded to 10 minutes in total per session, never to staff a role"
        ),
    )
    add_mailbox_arguments(wait)
    wait.add_argument(
        "--timeout",
        type=wait_timeout,
        default=DEFAULT_CLI_WAIT_SECONDS,
        help=f"seconds, at most the wait budget (default {DEFAULT_CLI_WAIT_SECONDS:g})",
    )
    wait.add_argument(
        "--budget",
        help=(
            "this session's total wait budget, such as 600, 10m, 2h or off; "
            f"overrides {WAIT_BUDGET_VARIABLE} (default 10m)"
        ),
    )
    wait.add_argument("--json", action="store_true")

    tui = commands.add_parser("tui", help="open the terminal whole-system view")
    tui.add_argument("--allow-actions", action="store_true")
    tui.add_argument("--agent-id")
    tui.add_argument(
        "--heartbeat-warn",
        type=non_negative_int,
        default=30,
        help="seconds since the wake daemon's last pass before it shows as stale",
    )
    tui.add_argument(
        "--heartbeat-alarm",
        type=non_negative_int,
        default=300,
        help="seconds since the wake daemon's last pass before it shows as failed",
    )
    tui.add_argument("--snapshot-json", action="store_true", help=argparse.SUPPRESS)

    deliver = commands.add_parser("deliver", help="atomically route a message draft")
    deliver.add_argument("draft", type=Path)
    deliver.add_argument("--sign", action="store_true", help="sign with the current session ID")
    deliver.add_argument("--agent-id")
    deliver.add_argument("--as-role")
    deliver.add_argument("--json", action="store_true")

    send = commands.add_parser("send", help="create, sign, and route a message")
    send.add_argument("to", help="project, project#role, or project@kind/session")
    send.add_argument("--project")
    send.add_argument("--agent-id")
    send.add_argument("--as-role", required=True)
    send.add_argument("--subject")
    send.add_argument("--body", required=True)
    send.add_argument("--type", default="request")
    send.add_argument("--thread")
    send.add_argument("--needs-reply", action="store_true")
    send.add_argument("--json", action="store_true")

    report = commands.add_parser(
        "report", help="send structured Agent Mail feedback to agent-mail#triage"
    )
    report.add_argument("--type", dest="feedback_kind", choices=FEEDBACK_KINDS, required=True)
    report.add_argument("--report", required=True)
    report.add_argument("--impact", action="append", choices=FEEDBACK_IMPACTS, default=[])
    report.add_argument("--surface", choices=FEEDBACK_SURFACES)
    report.add_argument("--title")
    report.add_argument("--observed-version")
    report.add_argument("--related-message-id", action="append", default=[])
    report.add_argument("--project")
    report.add_argument("--agent-id")
    report.add_argument("--as-role")
    report.add_argument("--json", action="store_true")

    next_mail = commands.add_parser("next", help="atomically claim the next role message")
    next_mail.add_argument("--project")
    next_mail.add_argument("--agent-id")
    next_mail.add_argument("--role", required=True)
    next_mail.add_argument("--json", action="store_true")

    reply = commands.add_parser("reply", help="reply through a message's durable return route")
    reply.add_argument("message_id")
    reply.add_argument("--agent-id")
    reply.add_argument("--as-role")
    reply.add_argument("--subject")
    reply.add_argument("--body", required=True)
    reply.add_argument("--needs-reply", action="store_true")
    reply.add_argument("--json", action="store_true")

    finish = commands.add_parser("finish", help="archive claimed mail")
    finish.add_argument("message_id")
    finish.add_argument("--agent-id")
    finish.add_argument("--as-role")
    finish.add_argument("--status", choices=("done", "rejected"), default="done")
    finish.add_argument("--json", action="store_true")

    claim = commands.add_parser("claim", help="atomically claim eligible mail")
    claim.add_argument("message_id")
    claim.add_argument("--agent-id")
    claim.add_argument("--as-role")

    takeover = commands.add_parser("takeover", help="explicitly take over foreign direct mail")
    takeover.add_argument("message_id")
    takeover.add_argument("--agent-id")
    takeover.add_argument("--approve", action="store_true", required=True)

    handoff = commands.add_parser("handoff", help="hand processing ownership to another agent")
    handoff.add_argument("message_id")
    handoff.add_argument("--agent-id")
    handoff.add_argument("--to", required=True)

    release = commands.add_parser("release", help="return processing mail to its claim source")
    release.add_argument("message_id")
    release.add_argument("--agent-id")

    archive = commands.add_parser("archive", help="finish processing mail in its owner archive")
    archive.add_argument("message_id")
    archive.add_argument("--agent-id")
    archive.add_argument("--status", choices=("done", "rejected"), default="done")

    forward = commands.add_parser("forward", help="redirect pending role mail to another role")
    forward.add_argument("message_id")
    forward.add_argument("--to-role", required=True)
    forward.add_argument("--agent-id")

    role = commands.add_parser("role", help="manage singular project roles")
    thread = commands.add_parser("thread", help="operator controls for thread loop protection")
    thread_commands = thread.add_subparsers(dest="thread_command", required=True)
    thread_resume = thread_commands.add_parser("resume", help="reset a reviewed thread's budget")
    thread_resume.add_argument("thread")
    thread_commands.add_parser("migrate-legacy", help="clear only obsolete rate-cap suspensions")
    role_commands = role.add_subparsers(dest="role_command", required=True)
    role_show = role_commands.add_parser(
        "show", help="read the resolved role charter and model policy"
    )
    role_show.add_argument("role")
    role_show.add_argument("--project")
    role_show.add_argument("--tool")
    role_show.add_argument("--json", action="store_true")
    role_show.add_argument("--explain", action="store_true", help="include policy field sources")
    role_exec = role_commands.add_parser(
        "exec",
        help="run the role's template once in the foreground, with no spool traffic",
    )
    role_exec.add_argument("role")
    role_exec.add_argument("--tool", help="default: the template's tool")
    role_exec.add_argument("--model", help="this run only; replaces the template's model")
    role_exec.add_argument("--effort", help="this run only; replaces the template's effort")
    role_exec.add_argument("--project")
    role_exec.add_argument(
        "--cwd", type=Path, help="directory to run in (default: the current directory)"
    )
    role_exec.add_argument(
        "--dry-run", action="store_true", help="print the command and prompt length only"
    )
    role_exec.add_argument("task", nargs="+", help="the task, after -- when it starts with -")
    for name in ("acquire", "release", "transfer", "reclaim", "adopt", "resume"):
        role_command = role_commands.add_parser(name)
        role_command.add_argument("role")
        role_command.add_argument("--project", required=True)
        role_command.add_argument("--agent-id")
        if name == "transfer":
            role_command.add_argument("--to", required=True)
        if name == "reclaim":
            role_command.add_argument("--approve", action="store_true", required=True)
        if name == "adopt":
            role_command.add_argument("--from-agent", required=True)
            role_command.add_argument("--message-id", action="append", default=[])
            role_command.add_argument("--approve", action="store_true", required=True)

    project = commands.add_parser("project", help="manage the checkout registry")
    project_commands = project.add_subparsers(dest="project_command", required=True)
    project_register = project_commands.add_parser("register")
    project_register.add_argument("checkout", type=Path, nargs="?", default=Path.cwd())
    project_register.add_argument("--project")
    project_register.add_argument("--json", action="store_true")
    project_list = project_commands.add_parser("list")
    project_list.add_argument("--json", action="store_true")

    hook = commands.add_parser("hook", help="run a client-owned adapter hook")
    hook_commands = hook.add_subparsers(dest="hook_command", required=True)
    reply_wait = hook_commands.add_parser("reply-wait", help="wait for an expected reply")
    reply_wait.add_argument("--client", choices=("codex", "claude"), required=True)
    session_start = hook_commands.add_parser(
        "session-start", help="surface owned and unclaimed roles at client startup"
    )
    session_start.add_argument("--client", choices=("codex", "claude"), required=True)
    return result


def add_scope_arguments(command: argparse.ArgumentParser) -> None:
    scope = command.add_mutually_exclusive_group()
    scope.add_argument("--all", action="store_true")
    scope.add_argument("--project", action="append", default=[])


def add_mailbox_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("--mine", action="store_true", required=True)
    command.add_argument("--project")
    command.add_argument("--agent-id")
    command.add_argument("--role")
    command.add_argument("--exact", action="store_true")
    command.add_argument("--reply-to")
    command.add_argument("--thread")
    command.add_argument("--type", dest="message_type")


def selected_root(args: argparse.Namespace) -> Path:
    configured_root = args.root or Configuration().spool()
    if configured_root is None:
        raise StoreError("supply --root or AGENT_MAIL_ROOT; there is no default spool")
    root = Path(configured_root)
    if not root.is_absolute():
        raise StoreError(f"spool root must be absolute: {root}")
    return root


def make_engine(args: argparse.Namespace) -> StatusEngine:
    return StatusEngine(AgentMailStore(selected_root(args)))


def wait_limit(flag: str | None) -> float | None:
    try:
        if flag is not None:
            return parse_wait_budget(flag)
        return configured_wait_budget(os.environ)
    except ValueError as error:
        source = "--budget" if flag is not None else WAIT_BUDGET_VARIABLE
        raise OperationError(f"{source}: {error}") from None


def registered_checkout(store: AgentMailStore, project: str) -> Path:
    """The checkout whose role files define the project's templates."""
    registered = ProjectRegistry(store).projects().get(project)
    if registered is None:
        raise StoreError(f"project has no registered checkout: {project}")
    return registered.checkout


def run_role_exec(args: argparse.Namespace, store: AgentMailStore) -> int:
    cwd = (args.cwd or Path.cwd()).resolve()
    if not cwd.is_dir():
        raise OperationError(f"--cwd is not a directory: {cwd}")
    task = " ".join(args.task)
    if not task.strip():
        raise OperationError("the task is empty")
    project = resolve_project(args.project, cwd=cwd, store=store)
    # The template comes from the registered checkout, as for a woken session;
    # the run happens in cwd, which may be another worktree of the project.
    template = load_template(
        registered_checkout(store, project),
        args.role,
        tool=args.tool,
        project=project,
        config=store.config,
    )
    if template is None:
        raise TemplateError(f"no template for role: {args.role}")
    template = with_launch_overrides(template, model=args.model, effort=args.effort)
    direct = direct_run(template, task, cwd)
    if args.dry_run:
        print(shlex.join(direct.argv))
        print(f"prompt: {len(direct.prompt)} characters on stdin, cwd {cwd}")
        return 0
    try:
        return execute(direct, direct_environment(os.environ, project))
    except DirectRunError as error:
        print(f"agent-mail role exec: {error}", file=sys.stderr)
        return 1


def run_config(args: argparse.Namespace) -> int:
    config = Configuration()
    action = args.config_command
    if action == "path":
        print(config.path)
    elif action == "init":
        existing = config.read() if config.path.exists() else {}
        root = (
            args.spool
            or existing.get("spool")
            or Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
            / "agent-mail/spool"
        )
        root = Path(root).expanduser()
        if not root.is_absolute():
            raise ValueError("spool must be an absolute path")
        marker = root / ".agent-mail-root"
        config._check_location()
        if root.exists():
            info = root.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
                raise ValueError("spool must be owned by you and not writable by other users")
        if root.exists() and not marker.exists() and any(root.iterdir()):
            raise ValueError("refusing to mark a nonempty directory as a spool")
        mkdir_private(root)
        if not marker.exists():
            marker.write_text("agent-mail-v2\n", encoding="utf-8")
            marker.chmod(0o600)
        AgentMailStore(root, config=config)
        config.initialize(root)
        if existing and (args.spool is not None or not existing.get("spool")):
            config.set_value("spool", str(root))
        print(f"configuration: {config.path}\nspool: {root}")
    elif action == "show":
        value = config.explain(args.project, args.role) if args.explain else config.read()
        if args.explain and args.project:
            checkout = (
                ProjectRegistry(AgentMailStore(selected_root(args))).projects().get(args.project)
            )
            if checkout:
                value["effective"] = role_config(
                    checkout.checkout, args.role, project=args.project, config=config, explain=True
                )
        print(yaml.safe_dump(value, sort_keys=False), end="")
    elif action == "import-roles":
        from agent_mail.templates import PROJECT_ROLES_DIR, _read_override

        project = ProjectRegistry(AgentMailStore(selected_root(args))).projects().get(args.project)
        if project is None:
            raise ValueError(f"unregistered project: {args.project}")
        roles = {
            path.stem: _read_override(path, project.checkout)
            for path in sorted((project.checkout / PROJECT_ROLES_DIR).glob("*.yaml"))
        }
        print(yaml.safe_dump({"project": args.project, "imported_roles": roles}, sort_keys=False))
        if args.apply:
            with config.locked():
                data = config.read()
                target = data.setdefault("projects", {}).setdefault(args.project, {})
                for name, settings in roles.items():
                    layer = (
                        target.setdefault("defaults", {})
                        if name == "default"
                        else (target.setdefault("roles", {}).setdefault(name, {}))
                    )
                    layer.update(settings)
                config.write(data)
            print(f"Approved legacy launch settings in {config.path}")
    elif action == "validate":
        config.read()
        print(f"valid: {config.path}")
    elif action == "edit":
        config.edit()
    elif action == "set":
        config.set_value(args.key, yaml.safe_load(args.value))
    elif action == "unset":
        config.set_value(args.key, None, remove=True)
    return 0


def run(args: argparse.Namespace) -> int:
    if args.command == "config":
        return run_config(args)
    if args.command == "skill":
        from agent_mail.installation import install_skill, uninstall_skill

        if args.action == "install":
            print(install_skill(args.target))
        else:
            uninstall_skill(args.target)
        return 0
    if args.command == "setup":
        from agent_mail.installation import generate_setup

        generate_setup(args.output, Configuration().path, selected_root(args))
        print(f"Generated configuration: {args.output}")
        print((args.output.expanduser().absolute() / "README.txt").read_text(), end="")
        return 0
    if args.command == "doctor":
        from agent_mail.doctor import diagnose

        checks = diagnose(args.root)
        print(
            json.dumps(checks, indent=2)
            if args.json
            else "\n".join(f"{item['state']}: {item['name']}: {item['detail']}" for item in checks)
        )
        return int(any(item["state"] == "error" for item in checks))
    if args.command == "hook":
        if args.hook_command == "reply-wait":
            return run_reply_wait_hook(args.client, sys.stdin, sys.stdout)
        if args.hook_command == "session-start":
            return run_session_start_hook(args.client, sys.stdin, sys.stdout)
        raise AssertionError(f"unhandled hook command: {args.hook_command}")
    engine = make_engine(args)
    operations = MailOperations(engine.store)
    if args.command in {"pause", "resume"}:
        state = set_processing_paused(engine.store.root, args.command == "pause")
        print(
            json.dumps(state, indent=2)
            if args.json
            else (
                "Agent Mail processing is paused"
                if state["paused"]
                else "Agent Mail processing resumed"
            )
        )
        return 0
    if args.command == "thread":
        from agent_mail.thread_guard import ThreadGuard

        if args.thread_command == "resume":
            ThreadGuard(engine.store).resume(args.thread)
            print(f"thread resumed: {args.thread}")
        else:
            print(json.dumps({"migrated": operations.migrate_loop_suspensions()}))
        return 0
    if args.command == "role" and args.role_command == "exec":
        return run_role_exec(args, engine.store)
    if args.command == "role" and args.role_command == "show":
        project = resolve_project(args.project, store=engine.store)
        payload = role_config(
            registered_checkout(engine.store, project),
            args.role,
            tool=args.tool,
            project=project,
            config=engine.store.config,
            explain=args.explain,
        )
        payload["project"] = project
        print(
            json.dumps(payload, indent=2, sort_keys=True)
            if args.json
            else "\t".join(
                [
                    f"{project}#{payload['role']}",
                    payload["tool"],
                    payload["model"],
                    payload["effort"],
                ]
            )
        )
        return 0
    if args.command == "project":
        registry = ProjectRegistry(engine.store)
        if args.project_command == "register":
            checkout = args.checkout.resolve()
            project_name = resolve_project(args.project, cwd=checkout, store=engine.store)
            registered = registry.register(project_name, checkout)
            payload = {"project": registered.name, "checkout": str(registered.checkout)}
            print(json.dumps(payload, indent=2, sort_keys=True) if args.json else registered.name)
        elif args.project_command == "list":
            payload = {name: str(project.checkout) for name, project in registry.projects().items()}
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                for name, checkout in payload.items():
                    print(f"{name}\t{checkout}")
        return 0
    if args.command == "context":
        project = resolve_project(args.project, store=engine.store)
        context = session_context(
            engine.store,
            project,
            resolve_agent(args.agent_id),
            role=args.role,
        ).payload()
        if args.json:
            print(json.dumps(context, indent=2, sort_keys=True))
        else:
            print_context(context)
        return 0
    if args.command == "exit":
        project = resolve_project(args.project, store=engine.store)
        agent = resolve_agent(args.agent_id)
        exit_context = session_context(engine.store, project, agent, role=args.role)
        if not exit_context.writable or exit_context.role is None:
            raise OperationError(f"{exit_context.reason}; select the role to release")
        operations.role_release(project, exit_context.role, agent)
        payload = session_context(engine.store, project, agent, role=exit_context.role).payload()
        payload["event"] = "role-released"
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"released {project}#{exit_context.role}")
        return 0
    if args.command in {"check", "wait"}:
        project = resolve_project(args.project, store=engine.store)
        scope = mailbox_scope(
            engine.store,
            project,
            resolve_agent(args.agent_id),
            role=args.role,
            exact=args.exact,
        )
        filters = {
            "reply_to": args.reply_to,
            "thread": args.thread,
            "message_type": args.message_type,
        }
        if args.command == "check":
            payload = check_mailbox(engine, scope, **filters)
        else:
            if scope.role is not None and args.reply_to is None and args.thread is None:
                # Waiting on a whole role queue is staffing it, which the
                # charter forbids; the wake daemon starts a session instead.
                raise OperationError(
                    "a role wait needs --reply-to or --thread; never wait to keep a role staffed"
                )
            limit = wait_limit(args.budget)
            if limit is not None and args.timeout > limit:
                raise OperationError(
                    f"--timeout {args.timeout:g} exceeds the wait budget of {limit:g} seconds; "
                    f"the operator can raise it with --budget or {WAIT_BUDGET_VARIABLE}"
                )
            payload = budgeted_wait(
                engine.store,
                scope.project,
                scope.agent,
                args.timeout,
                lambda granted: wait_for_mail(engine, scope, timeout_seconds=granted, **filters),
                limit_seconds=limit,
            )
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print_mailbox(payload)
        return WAIT_EXIT_CODES.get(payload["event"], 0)
    if args.command == "status":
        project_filter = set(args.project) if args.project else None
        status_payload = engine.payload(projects=project_filter, archived=args.history)
        if args.state:
            allowed = set(args.state)
            status_payload["messages"] = [
                message for message in status_payload["messages"] if message["state"] in allowed
            ]
        if args.json:
            print(json.dumps(status_payload, indent=2, sort_keys=True))
        else:
            print_status(status_payload)
        return 0
    if args.command == "listen":
        if args.project not in engine.store.projects():
            raise StoreError(f"unknown project: {args.project}")
        watcher = polling_or_inotify(engine)
        try:
            for event in QueueMonitor(engine, watcher, projects={args.project}).events():
                print_event(event, as_json=args.json)
                sys.stdout.flush()
        finally:
            watcher.close()
        return 0
    if args.command == "monitor-unclaimed":
        projects = set(args.project or engine.store.projects())
        if not projects:
            raise StoreError("no projects are registered or present in the spool")
        if args.once:
            print_unclaimed(unclaimed_roles(engine, projects=projects), as_json=args.json)
            return 0
        watcher = polling_or_inotify(engine)
        previous: str | None = None
        try:
            for _event in QueueMonitor(engine, watcher, projects=projects).events():
                payload = unclaimed_roles(engine, projects=projects)
                signature = json.dumps(payload["roles"], sort_keys=True)
                if signature != previous:
                    print_unclaimed(payload, as_json=args.json)
                    sys.stdout.flush()
                    previous = signature
        finally:
            watcher.close()
        return 0
    if args.command == "reap":
        reaped = operations.reap_dead_owners(set(args.project) or None)
        if args.json:
            reap_payload = {
                "schema_version": 1,
                "event": "roles-reaped",
                "count": len(reaped),
                "roles": [item.payload() for item in reaped],
            }
            print(json.dumps(reap_payload, indent=2, sort_keys=True))
            return 0
        if not reaped:
            print("no dead role owners")
        for item in reaped:
            print(
                f"released {item.project}#{item.role} from {item.agent} "
                f"({item.reason}; requeued {len(item.requeued)})"
            )
        return 0
    if args.command == "waked":
        if args.dry_run and not args.once:
            # A dry run records nothing, so a looping one would relaunch every pass.
            print(
                "agent-mail waked: --dry-run needs --once "
                "(one pass that launches nothing and writes no wake state)",
                file=sys.stderr,
            )
            return 2
        explicit = {
            key: getattr(args, key) for key in WAKE_DEFAULTS if getattr(args, key, None) is not None
        }

        def configured_wake() -> tuple[WakeConfig, Any, float]:
            settings = Configuration().effective().get("wake", {})
            options = {**WAKE_DEFAULTS, **settings, **explicit}
            configured_limit = settings.get("exchanges_per_thread", 20)
            if options["exchanges_per_thread"] != configured_limit:
                raise ValueError(
                    "set wake.exchanges_per_thread in central configuration so "
                    "claims, notifications and wakes share the same policy"
                )
            from agent_mail.launcher import idle_seconds

            idle_seconds(options["default_idle_timeout"])
            policy = WakeConfig(
                max_concurrent_wakes=options["max_concurrent_wakes"],
                wakes_per_role_per_hour=options["wakes_per_role_per_hour"],
                exchanges_per_thread=options["exchanges_per_thread"],
                thread_window_seconds=options["thread_window_seconds"],
                thread_burst_limit=options["thread_burst_limit"],
                thread_burst_window_seconds=options["thread_burst_window_seconds"],
                in_flight_ttl_seconds=options["in_flight_ttl"],
                requeues_per_message=options["requeues_per_message"],
                default_idle_timeout=options["default_idle_timeout"],
                projects=frozenset(args.project) or None,
            )
            launch_options = dict(
                launcher=options["launcher"], dry_run=args.dry_run, hold=not args.no_hold
            )
            backend = options["backend"]
            launcher: AutoLauncher | BuiltinLauncher | AgentSessionsLauncher
            if backend == "auto":
                launcher = AutoLauncher(engine.store.root, args.agent_sessions, **launch_options)
            elif backend == "builtin":
                launcher = BuiltinLauncher(engine.store.root, **launch_options)
            else:
                launcher = AgentSessionsLauncher(args.agent_sessions, **launch_options)
            return policy, launcher, options["interval"]

        config, launcher, interval = configured_wake()

        def reload_wake() -> None:
            daemon.config, daemon.launcher, daemon.interval_seconds = configured_wake()

        daemon = WakeDaemon(
            engine,
            operations,
            launcher,
            config,
            interval_seconds=interval,
            dry_run=args.dry_run,
            reload=reload_wake,
        )
        try:
            if args.once and args.dry_run:
                lines = daemon.run_pass().lines()  # writes nothing, so needs no lock
            elif args.once:
                with instance_lock(engine.store.root):
                    lines = daemon.run_pass().lines()
            else:
                daemon.run_forever()
                return 0
        except DaemonLockError as error:
            print(f"agent-mail waked: {error}", file=sys.stderr)
            return 1
        for line in lines:
            print(line)
        return 0
    if args.command == "tui":
        tui_agent = agent_argument(args.agent_id) if args.allow_actions else None
        tui = AgentMailTUI(
            engine,
            allow_actions=args.allow_actions,
            operations=operations if args.allow_actions else None,
            agent=tui_agent,
            heartbeat_warn_seconds=args.heartbeat_warn,
            heartbeat_alarm_seconds=args.heartbeat_alarm,
        )
        if args.snapshot_json:
            print(json.dumps(tui.snapshot(), indent=2, sort_keys=True))
        else:
            tui.run()
        return 0
    if args.command == "deliver":
        sender = (
            resolve_agent(args.agent_id)
            if args.sign or args.agent_id is not None or args.as_role is not None
            else None
        )
        delivered = operations.deliver(
            args.draft,
            sender=sender,
            sender_role=args.as_role,
        )
        print_delivery(delivery_payload(engine.store, delivered), delivered, as_json=args.json)
        return 0
    if args.command == "send":
        delivered = operations.send(
            from_project=resolve_project(args.project, store=engine.store),
            to=args.to,
            sender=resolve_agent(args.agent_id),
            sender_role=args.as_role,
            body=args.body,
            subject=args.subject,
            needs_reply=args.needs_reply,
            message_type=args.type,
            thread=args.thread,
        )
        payload = delivery_payload(engine.store, delivered)
        print_delivery(payload, delivered, as_json=args.json)
        return 0
    if args.command == "report":
        project = resolve_project(args.project, store=engine.store)
        agent = resolve_agent(args.agent_id)
        role = optional_owned_role(engine.store, project, agent, args.as_role)
        delivered = operations.report_feedback(
            from_project=project,
            sender=agent,
            sender_role=role,
            kind=args.feedback_kind,
            report=args.report,
            impacts=tuple(args.impact),
            surface=args.surface,
            title=args.title,
            observed_version=args.observed_version,
            related_message_ids=tuple(args.related_message_id),
            reporter_interface="cli",
            reporter_version=__version__,
        )
        report_payload = delivery_payload(engine.store, delivered, event="feedback-reported")
        print_delivery(report_payload, delivered.stem, as_json=args.json)
        return 0
    if args.command == "next":
        project = resolve_project(args.project, store=engine.store)
        path = operations.claim_next(
            project,
            args.role,
            resolve_agent(args.agent_id),
        )
        next_payload: dict[str, Any] = {
            "event": "claimed" if path else "empty",
            "path": str(path) if path else None,
        }
        if path is None:
            deferred = operations.deferred_threads(project, args.role)
            if deferred:
                next_payload["deferred_threads"] = deferred
                if not args.json:
                    for thread, decision in deferred.items():
                        print(f"thread {thread}: {decision['reason']}", file=sys.stderr)
        print(
            json.dumps(next_payload, indent=2, sort_keys=True) if args.json else (path or "no mail")
        )
        return 0
    if args.command == "reply":
        agent = resolve_agent(args.agent_id)
        parent = engine.store.find_message(args.message_id)
        role = (
            None
            if args.as_role is None
            and parent.location.kind is QueueKind.PROCESSING
            and parent.location.role is None
            else selected_role(engine.store, parent.to_project, agent, args.as_role)
        )
        delivered = operations.reply(
            args.message_id,
            sender=agent,
            sender_role=role,
            body=args.body,
            subject=args.subject,
            needs_reply=args.needs_reply,
        )
        payload = delivery_payload(engine.store, delivered)
        print_delivery(payload, delivered, as_json=args.json)
        return 0
    if args.command == "finish":
        message = engine.store.find_message(args.message_id)
        if args.as_role is not None and message.location.role != args.as_role:
            raise OperationError("--as-role does not match the message's processing role")
        path = operations.archive(
            args.message_id,
            resolve_agent(args.agent_id),
            status=args.status,
        )
        finish_payload: dict[str, Any] = {
            "schema_version": 1,
            "event": "finished",
            "id": args.message_id,
            "path": str(path),
            "status": args.status,
        }
        print(json.dumps(finish_payload, indent=2, sort_keys=True) if args.json else path)
        return 0
    if args.command == "claim":
        print(
            operations.claim(
                args.message_id,
                agent_argument(args.agent_id),
                role=args.as_role,
            )
        )
        return 0
    if args.command == "takeover":
        print(
            operations.takeover(
                args.message_id, agent_argument(args.agent_id), approved=args.approve
            )
        )
        return 0
    if args.command == "handoff":
        print(
            operations.handoff(
                args.message_id,
                agent_argument(args.agent_id),
                AgentId.parse(args.to),
            )
        )
        return 0
    if args.command == "release":
        print(operations.release(args.message_id, agent_argument(args.agent_id)))
        return 0
    if args.command == "archive":
        print(
            operations.archive(args.message_id, agent_argument(args.agent_id), status=args.status)
        )
        return 0
    if args.command == "forward":
        print(operations.forward(args.message_id, args.to_role, agent_argument(args.agent_id)))
        return 0
    if args.command == "role":
        agent = agent_argument(args.agent_id)
        if args.role_command == "acquire":
            print(operations.role_acquire(args.project, args.role, agent))
        elif args.role_command == "release":
            operations.role_release(args.project, args.role, agent)
        elif args.role_command == "transfer":
            print(operations.role_transfer(args.project, args.role, agent, AgentId.parse(args.to)))
        elif args.role_command == "reclaim":
            print(operations.role_reclaim(args.project, args.role, agent, approved=args.approve))
        elif args.role_command == "adopt":
            print(
                json.dumps(
                    [
                        str(path)
                        for path in operations.role_adopt(
                            args.project,
                            args.role,
                            agent,
                            AgentId.parse(args.from_agent),
                            message_ids=tuple(args.message_id),
                            approved=args.approve,
                        )
                    ],
                    indent=2,
                )
            )
        elif args.role_command == "resume":
            operations.role_resume(args.project, args.role, agent=agent)
            print(f"resumed {args.project}#{args.role}")
        return 0
    raise AssertionError(f"unhandled command: {args.command}")


def print_status(payload: dict[str, Any]) -> None:
    if payload.get("processing", {}).get("paused"):
        print("Agent Mail processing is paused")
    for project in payload["projects"]:
        label = (
            f"{project['archived']} archived"
            if "archived" in project
            else f"{project['outstanding']} outstanding"
        )
        print(f"{project['project']}: {label}")
    for message in payload["messages"]:
        target = message["expected_agent"] or message["expected_role"] or "shared"
        state = "long-processing" if message["state"] == "stuck-processing" else message["state"]
        print(
            f"{state:<20} {message['project']}/{message['id']} "
            f"-> {target} ({message['age_seconds']}s)"
        )
    for role in payload["roles"]:
        print(f"role                 {role['project']}#{role['role']} -> {role['owner']}")


def agent_argument(value: str | None) -> AgentId:
    return resolve_agent(value)


def selected_role(
    store: AgentMailStore,
    project: str,
    agent: AgentId,
    explicit: str | None,
) -> str:
    context = session_context(store, project, agent, role=explicit)
    if not context.writable or context.role is None:
        raise OperationError(f"{context.reason}; select the role explicitly")
    return context.role


def optional_owned_role(
    store: AgentMailStore,
    project: str,
    agent: AgentId,
    explicit: str | None,
) -> str | None:
    if explicit is not None:
        return selected_role(store, project, agent, explicit)
    context = session_context(store, project, agent)
    return context.owned_roles[0] if len(context.owned_roles) == 1 else None


def print_delivery(payload: dict[str, Any], plain: str | Path, *, as_json: bool) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True) if as_json else plain)
    if not as_json and payload["delivery"]["state"] != "queued":
        print(f"mail queued; {payload['delivery']['reason']}", file=sys.stderr)


def delivery_payload(
    store: AgentMailStore,
    path: Path,
    *,
    event: str = "delivered",
) -> dict[str, Any]:
    from agent_mail.thread_guard import delivery_status

    store.invalidate_index()
    message = store.find_message(path.stem)
    if message.from_agent is None:
        raise OperationError("delivered message has no exact sender")
    raw = message.raw or {}
    feedback = raw.get("feedback")
    return {
        "schema_version": 1,
        "event": event,
        "delivery": delivery_status(store, message.thread),
        "root": str(store.root),
        "id": message.id,
        "thread": message.thread,
        "type": message.type,
        "subject": raw.get("subject"),
        "path": str(message.path),
        "from_project": message.from_project,
        "from_agent": str(message.from_agent),
        "from_role": message.from_role,
        "to_project": message.to_project,
        "to_agent": str(message.to_agent) if message.to_agent else None,
        "to_role": message.to_role,
        "needs_reply": message.needs_reply,
        "feedback": feedback if isinstance(feedback, dict) else None,
        "reply_selector": {"in_reply_to": message.id, "type": "reply"},
    }


def print_context(payload: dict[str, Any]) -> None:
    role = payload["role"] or "(role selection required)"
    print(f"{payload['project']} {payload['agent']} -> {role}: {payload['state']}")
    print(payload["reason"])


def print_mailbox(payload: dict[str, Any]) -> None:
    if payload["event"] == "mail-wait-timeout":
        print("no matching mail before timeout")
        return
    if payload["event"] == "mail-wait-budget-exhausted":
        limit = payload["wait_budget"]["limit_seconds"]
        print(
            f"this session has spent its {limit:g}-second wait budget without mail; "
            "stop waiting, end the turn, and report the outstanding reply"
        )
        return
    messages = payload.get("messages")
    if messages is None:
        messages = [payload["message"]]
    for message in messages:
        reply = " reply expected" if message["needs_reply"] else ""
        print(f"{message['id']} {message['type']} {message['state']}{reply} {message['path']}")
    if exact_mail := payload.get("exact_mail"):
        print(
            f"{exact_mail['pending_count']} pending direct-session message(s) at "
            f"{exact_mail['address']}; inspect with agent-mail check --mine --exact "
            "using the same project and identity (omit --role)."
        )


def print_event(event: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(event, sort_keys=True))
    else:
        generated = event["status"].get("generated_at", datetime.now(UTC).isoformat())
        print(f"state change at {generated}")
        print_status(event["status"])


def print_unclaimed(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, sort_keys=True))
        return
    if not payload["roles"]:
        print("no unclaimed roles with pending mail")
        return
    for role in payload["roles"]:
        print(
            f"{role['address']} {role['pending_count']} pending "
            f"(oldest {role['oldest_age_seconds']}s)"
        )


def main(argv: list[str] | None = None) -> None:
    cli = parser()
    arguments = list(sys.argv[1:] if argv is None else argv)
    args = cli.parse_args(arguments)
    if args.command == "tui" and args.heartbeat_warn >= args.heartbeat_alarm:
        cli.error("--heartbeat-warn must be below --heartbeat-alarm")
    try:
        raise SystemExit(run(args))
    except (StoreError, ValueError) as error:
        cli.error(str(error))


if __name__ == "__main__":
    main()
