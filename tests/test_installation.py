import json
from pathlib import Path

import pytest


def test_package_skill_install_is_owned_repeatable_and_removable(tmp_path: Path) -> None:
    from agent_mail.installation import install_skill, uninstall_skill

    target = tmp_path / "skills"
    installed = install_skill(target)
    assert (installed / "SKILL.md").is_file()
    assert (installed / "PROTOCOL.md").is_file()
    assert "MIT License" in (installed / "LICENSE").read_text()
    assert "../../PROTOCOL.md" not in (installed / "SKILL.md").read_text()
    assert install_skill(target) == installed
    (installed / "my-notes.md").write_text("mine")
    uninstall_skill(target)
    assert (installed / "my-notes.md").read_text() == "mine"
    assert not (installed / "SKILL.md").exists()


def test_install_refuses_unowned_and_managed_targets(tmp_path: Path) -> None:
    from agent_mail.installation import install_skill

    existing = tmp_path / "agent-mail"
    existing.mkdir()
    (existing / "SKILL.md").write_text("operator content")
    with pytest.raises(ValueError, match="unmanaged"):
        install_skill(tmp_path)
    existing.rename(tmp_path / "original")
    existing.symlink_to(tmp_path / "original", target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        install_skill(tmp_path)
    assert (existing / "SKILL.md").read_text() == "operator content"


def test_setup_generates_absolute_client_hooks_and_services(tmp_path: Path) -> None:
    import plistlib
    import tomllib

    from agent_mail.installation import generate_setup

    output = tmp_path / "setup"
    generate_setup(
        output,
        tmp_path / "config.yaml",
        tmp_path / "spool",
        cli=Path("/opt/agent mail/bin/agent-mail"),
        mcp=Path("/opt/agent mail/bin/agent-mail-mcp"),
    )
    codex = tomllib.loads((output / "codex.toml").read_text())
    server = codex["mcp_servers"]["agent_mail"]
    assert server["command"] == "/opt/agent mail/bin/agent-mail-mcp"
    assert "CODEX_SESSION_ID" in server["env_vars"]
    assert {"T3CODE_CLI_PATH", "T3CODE_HOME", "AGENT_MAIL_T3_CLI"} <= set(server["env_vars"])
    hooks = json.loads((output / "codex-hooks.json").read_text())
    assert hooks["hooks"]["SessionStart"][0]["hooks"][0]["command"].startswith(
        "env AGENT_MAIL_CONFIG="
    )
    manifest = json.loads(
        (output / "claude-marketplace/plugins/agent-mail/.claude-plugin/plugin.json").read_text()
    )
    assert manifest["channels"] == [{"server": "agent_mail", "displayName": "Agent Mail"}]
    marketplace = json.loads(
        (output / "claude-marketplace/.claude-plugin/marketplace.json").read_text()
    )
    assert marketplace["plugins"][0]["description"]
    assert manifest["mcpServers"]["agent_mail"]["env"]["MCP_PROTOCOL_NEGOTIATION"] == "legacy"
    launchd = plistlib.loads((output / "com.agent-mail.waked.plist").read_bytes())
    assert launchd["ProgramArguments"][0] == "/opt/agent mail/bin/agent-mail"
    assert (
        'ExecStart=:"/opt/agent mail/bin/agent-mail"'
        in (output / "agent-mail-waked.service").read_text()
    )
    with pytest.raises(ValueError, match="empty"):
        generate_setup(output, tmp_path / "config.yaml", tmp_path / "spool")


def test_setup_prefers_running_environment_over_path(tmp_path: Path, monkeypatch) -> None:
    import tomllib

    from agent_mail.installation import generate_setup

    scripts = tmp_path / "current/bin"
    scripts.mkdir(parents=True)
    (scripts / "agent-mail").write_text("current")
    (scripts / "agent-mail-mcp").write_text("current")
    old = tmp_path / "old/bin"
    old.mkdir(parents=True)
    (old / "agent-mail").write_text("old")
    (old / "agent-mail").chmod(0o755)
    monkeypatch.setenv("PATH", str(old))
    monkeypatch.setattr("agent_mail.installation.sysconfig.get_path", lambda key: str(scripts))
    output = tmp_path / "setup"
    generate_setup(output, tmp_path / "config", tmp_path / "spool")
    server = tomllib.loads((output / "codex.toml").read_text())["mcp_servers"]["agent_mail"]
    assert server["command"] == str(scripts / "agent-mail-mcp")
    assert str(scripts / "agent-mail") in (output / "README.txt").read_text()


def test_generated_service_goldens_and_literal_special_paths(tmp_path: Path, monkeypatch) -> None:
    from agent_mail.installation import generate_setup

    monkeypatch.setenv("PATH", "/nix/store/ignored/bin:/home/alex/.nix-profile/bin:/usr/bin:/bin")
    monkeypatch.setattr(
        "agent_mail.installation.shutil.which",
        lambda command, **kwargs: "/usr/bin/tmux" if command == "tmux" else None,
    )
    output = tmp_path / "setup"
    generate_setup(
        output,
        Path("/CONFIG/config.yaml"),
        Path("/SPOOL"),
        cli=Path("/opt/agent $mail%/bin/agent-mail"),
        mcp=Path("/opt/agent $mail%/bin/agent-mail-mcp"),
    )
    fixtures = Path(__file__).parent / "fixtures/services"
    for name in (
        "agent-mail-waked.service",
        "agent-mail-tmux.service",
        "com.agent-mail.waked.plist",
        "com.agent-mail.tmux.plist",
    ):
        content = (output / name).read_text().replace(str(output), "/SETUP")
        assert content == (fixtures / name).read_text()
        assert "/nix/" not in content and ".nix-profile" not in content
    assert (
        'ExecStart=:"/opt/agent $mail%%/bin/agent-mail" waked'
        in (output / "agent-mail-waked.service").read_text()
    )
