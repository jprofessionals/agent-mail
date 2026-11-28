"""Version-matched skill installation and reviewable client/service setup files."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shlex
import shutil
import sysconfig
from pathlib import Path

from agent_mail import __version__

_MANIFEST = ".agent-mail-install.json"


def assets() -> Path:
    bundled = Path(__file__).parent / "assets"
    return bundled if bundled.is_dir() else Path(__file__).resolve().parents[2]


def _skill_files() -> dict[str, bytes]:
    root = assets()
    text = (root / "skills/agent-mail/SKILL.md").read_text()
    text = (
        text.replace("../../PROTOCOL.md", "PROTOCOL.md")
        .replace("../../adapters/", "adapters/")
        .replace("../../docs/", "docs/")
    )
    result = {
        "SKILL.md": text.encode(),
        "PROTOCOL.md": (root / "PROTOCOL.md").read_bytes(),
        "LICENSE": (root / "LICENSE").read_bytes(),
    }
    for name in ("installation.md", "configuration.md", "windows.md", "release-notes.md"):
        result[f"docs/{name}"] = (root / "docs" / name).read_bytes()
    for path in (root / "adapters").rglob("*"):
        if path.is_file() and not path.is_symlink():
            result[f"adapters/{path.relative_to(root / 'adapters')}"] = path.read_bytes()
    return result


def _owned(target: Path) -> dict[str, str]:
    if target.is_symlink():
        raise ValueError(f"refusing symlink (possibly managed by Home Manager): {target}")
    manifest = target / _MANIFEST
    if not manifest.is_file() or manifest.is_symlink():
        raise ValueError(f"unmanaged skill directory: {target}; move it aside explicitly")
    data = json.loads(manifest.read_text())
    if (
        not isinstance(data, dict)
        or data.get("schema") != 1
        or not isinstance(data.get("files"), dict)
    ):
        raise ValueError("invalid installation manifest")
    files = data["files"]
    for name, digest in files.items():
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or not isinstance(digest, str):
            raise ValueError("invalid installation manifest path")
        current = target / path
        if current.is_symlink() or any(
            p.is_symlink() for p in current.parents if p.is_relative_to(target)
        ):
            raise ValueError(f"refusing symlink in installed skill: {current}")
        if current.exists() and hashlib.sha256(current.read_bytes()).hexdigest() != digest:
            raise ValueError(
                f"locally modified installed skill: {current}; preserve it before updating"
            )
    return {str(name): str(digest) for name, digest in files.items()}


def install_skill(directory: Path) -> Path:
    target = directory.expanduser().absolute() / "agent-mail"
    previous = _owned(target) if target.exists() or target.is_symlink() else {}
    files = _skill_files()
    for name in files:
        destination = target / name
        if destination.exists() and name not in previous:
            raise ValueError(f"unmanaged installed file: {destination}")
    target.mkdir(parents=True, exist_ok=True)
    for name in previous.keys() - files.keys():
        (target / name).unlink(missing_ok=True)
    for name, content in files.items():
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
    manifest = {
        "schema": 1,
        "version": __version__,
        "files": {name: hashlib.sha256(value).hexdigest() for name, value in files.items()},
    }
    (target / _MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
    return target


def uninstall_skill(directory: Path) -> None:
    target = directory.expanduser().absolute() / "agent-mail"
    files = _owned(target)
    for name in files:
        (target / name).unlink(missing_ok=True)
    (target / _MANIFEST).unlink()
    for path in sorted(target.rglob("*"), reverse=True):
        if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()
    if not any(target.iterdir()):
        target.rmdir()


def _hooks(cli: Path, client: str, config: Path) -> dict[str, object]:
    prefix = f"env AGENT_MAIL_CONFIG={shlex.quote(str(config))} {shlex.quote(str(cli))}"

    def command(action: str) -> dict[str, object]:
        result: dict[str, object] = {
            "type": "command",
            "command": f"{prefix} hook {action} --client {client}",
            "timeout": 10 if action == "session-start" else 5700,
        }
        if action == "reply-wait":
            result["async"] = True
        if client == "codex":
            result["additionalContextLimit"] = 2000 if action == "session-start" else 1000
        return result

    return {
        "hooks": {
            "SessionStart": [{"hooks": [command("session-start")]}],
            "PostToolUse": [{"matcher": "Bash", "hooks": [command("reply-wait")]}],
        }
    }


def generate_setup(
    output: Path, config: Path, spool: Path, *, cli: Path | None = None, mcp: Path | None = None
) -> None:
    output = output.expanduser().absolute()
    if output.is_symlink() or (output.exists() and any(output.iterdir())):
        raise ValueError("setup output must be a new or empty directory, never a managed symlink")
    cli = cli or Path(sysconfig.get_path("scripts")) / "agent-mail"
    cli = cli.absolute()
    if not cli.is_file() and mcp is None:
        raise ValueError(f"running Python environment has no agent-mail script: {cli}")
    mcp = mcp or cli.with_name("agent-mail-mcp")
    env = {"AGENT_MAIL_CONFIG": str(config.absolute()), "AGENT_MAIL_ROOT": str(spool.absolute())}
    output.mkdir(parents=True, exist_ok=True, mode=0o700)

    def write(name: str, value: str | bytes) -> None:
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.encode() if isinstance(value, str) else value)
        path.chmod(0o600)

    def j(value: object) -> str:
        return json.dumps(value, indent=2) + "\n"

    write(
        "codex.toml",
        "[mcp_servers.agent_mail]\n"
        + f"command = {json.dumps(str(mcp))}\n"
        + 'env_vars = ["CODEX_SESSION_ID", "AGENT_MAIL_AGENT_ID", '
        '"CODEX_HOME", "AGENT_MAIL_CODEX_SOCKET", "T3CODE_CLI_PATH", '
        '"T3CODE_HOME", "AGENT_MAIL_T3_CLI"]\n'
        + "[mcp_servers.agent_mail.env]\n"
        + "".join(f"{key} = {json.dumps(value)}\n" for key, value in env.items()),
    )
    write("codex-hooks.json", j(_hooks(cli, "codex", config)))
    marketplace = "claude-marketplace"
    plugin = f"{marketplace}/plugins/agent-mail"
    write(
        f"{marketplace}/.claude-plugin/marketplace.json",
        j(
            {
                "name": "agent-mail-local",
                "metadata": {"description": "Local Agent Mail skill and MCP channel"},
                "owner": {"name": "Agent Mail operator"},
                "plugins": [
                    {
                        "name": "agent-mail",
                        "source": "./plugins/agent-mail",
                        "description": "Local role-oriented agent mail",
                    }
                ],
            }
        ),
    )
    write(
        f"{plugin}/.claude-plugin/plugin.json",
        j(
            {
                "name": "agent-mail",
                "version": __version__,
                "description": "Local role-oriented agent mail",
                "author": {"name": "Agent Mail contributors"},
                "mcpServers": {
                    "agent_mail": {
                        "command": str(mcp),
                        "env": {**env, "MCP_PROTOCOL_NEGOTIATION": "legacy"},
                    }
                },
                "channels": [{"server": "agent_mail", "displayName": "Agent Mail"}],
            }
        ),
    )
    write(f"{plugin}/hooks/hooks.json", j(_hooks(cli, "claude", config)))
    for name, value in _skill_files().items():
        write(f"{plugin}/skills/agent-mail/{name}", value)
    write(
        "claude-managed-settings.fragment.json",
        j(
            {
                "channelsEnabled": True,
                "allowedChannelPlugins": [
                    {"marketplace": "agent-mail-local", "plugin": "agent-mail"}
                ],
            }
        ),
    )
    # Absolute commands and an explicit environment are required in user services.
    ordinary = [
        entry
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry
        and Path(entry).is_absolute()
        and not any(
            marker in entry
            for marker in (
                "/nix/",
                "/.nix-",
                "/.local/state/nix/",
                "/etc/profiles/",
                "/run/current-system/",
            )
        )
    ]
    service_path = os.pathsep.join(
        dict.fromkeys(
            [str(cli.parent), *ordinary, "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        )
    )
    service_env = {**env, "PATH": service_path}
    tmux = shutil.which("tmux", path=service_path)
    if tmux:
        service_env["AGENT_MAIL_TMUX_SOCKET"] = "agent-mail"
        write("tmux.conf", "set -g exit-empty off\n")

    def systemd_quote(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'

    service = "[Unit]\nDescription=Agent Mail wake daemon\n"
    if tmux:
        service += "Requires=agent-mail-tmux.service\nAfter=agent-mail-tmux.service\n"
    service += "\n[Service]\nType=simple\n"
    service += "".join(
        f"Environment={systemd_quote(key + '=' + value)}\n" for key, value in service_env.items()
    )
    service += f"ExecStart=:{systemd_quote(str(cli))} waked\nRestart=on-failure\n"
    service += "KillMode=process\nUMask=0077\n\n[Install]\nWantedBy=default.target\n"
    write("agent-mail-waked.service", service)
    if tmux:
        write(
            "agent-mail-tmux.service",
            "[Unit]\nDescription=Agent Mail independent tmux server\n\n[Service]\nType=simple\n"
            + f"ExecStart=:{systemd_quote(tmux)} -D -L agent-mail -f "
            + systemd_quote(str(output / "tmux.conf"))
            + "\nRestart=on-failure\nUMask=0077\n\n[Install]\nWantedBy=default.target\n",
        )
        write(
            "com.agent-mail.tmux.plist",
            plistlib.dumps(
                {
                    "Label": "com.agent-mail.tmux",
                    "ProgramArguments": [
                        tmux,
                        "-D",
                        "-L",
                        "agent-mail",
                        "-f",
                        str(output / "tmux.conf"),
                    ],
                    "EnvironmentVariables": service_env,
                    "RunAtLoad": True,
                    "KeepAlive": True,
                }
            ),
        )
    write(
        "com.agent-mail.waked.plist",
        plistlib.dumps(
            {
                "Label": "com.agent-mail.waked",
                "ProgramArguments": [str(cli), "waked"],
                "EnvironmentVariables": service_env,
                "RunAtLoad": True,
                "KeepAlive": {"SuccessfulExit": False},
                "AbandonProcessGroup": True,
                "StandardErrorPath": str(output / "waked.stderr.log"),
                "StandardOutPath": str(output / "waked.stdout.log"),
            }
        ),
    )
    write(
        "README.txt",
        "Generated setup files. Review and merge fragments; do not replace existing configs.\n"
        f"CLI: {cli}\nMCP: {mcp}\nService PATH: {service_path}\n"
        "Review PATH for your authenticated harnesses; Nix profile paths were excluded.\n"
        "See docs/installation.md for channel approval, hook trust, "
        "service installation and upgrades.\n"
        "Do not install alongside an existing Home Manager managed Agent Mail integration.\n",
    )
