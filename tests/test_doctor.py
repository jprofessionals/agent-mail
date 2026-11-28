from pathlib import Path

import pytest

from agent_mail.config import Configuration
from agent_mail.doctor import diagnose


def test_disabled_auto_launch_needs_no_harness_or_tmux(
    spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_MAIL_ROOT", raising=False)
    config = Configuration(tmp_path / "config.yaml")
    config.write({"schema": 1, "spool": str(spool), "defaults": {"auto_launch": False}})
    monkeypatch.setenv("AGENT_MAIL_CONFIG", str(config.path))
    monkeypatch.setattr("agent_mail.doctor.shutil.which", lambda command: None)
    checks = diagnose()
    assert not [check for check in checks if check["state"] == "error"]


def test_project_opt_in_and_sender_profiles_require_their_harnesses(
    spool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_MAIL_ROOT", raising=False)
    config = Configuration(tmp_path / "config.yaml")
    config.write(
        {
            "schema": 1,
            "spool": str(spool),
            "defaults": {"auto_launch": False},
            "wake": {"launcher": "headless"},
            "projects": {
                "sample": {
                    "roles": {
                        "reviewer": {
                            "auto_launch": True,
                            "tool": "claude",
                            "profiles": {"codex": {}},
                            "sender_rules": [{"harness": "claude", "tool": "codex"}],
                        }
                    }
                }
            },
        }
    )
    monkeypatch.setenv("AGENT_MAIL_CONFIG", str(config.path))
    monkeypatch.setattr("agent_mail.doctor.shutil.which", lambda command: None)
    errors = {check["name"] for check in diagnose() if check["state"] == "error"}
    assert errors == {"harness:claude", "harness:codex"}


def test_doctor_reports_malformed_heartbeat(spool: Path, monkeypatch) -> None:
    (spool / ".agent-mail-waked.yaml").write_text("broken: [")
    checks = diagnose(spool)
    assert any(
        check["state"] == "error" and check["name"] == "configuration/spool" for check in checks
    )


def test_doctor_identifies_checkout_launch_settings_needing_approval(
    spool: Path, tmp_path: Path, monkeypatch
) -> None:
    from agent_mail.registry import ProjectRegistry
    from agent_mail.store import AgentMailStore

    checkout = tmp_path / "checkout"
    roles = checkout / ".agent-mail/roles"
    roles.mkdir(parents=True)
    (roles / "reviewer.yaml").write_text("tool: claude\ntool_args: [--verbose]")
    ProjectRegistry(AgentMailStore(spool)).register("sample", checkout)
    checks = diagnose(spool)
    assert any(
        check["name"] == "role:sample#reviewer" and "config import-roles" in check["detail"]
        for check in checks
    )


def test_doctor_lists_withheld_environment_names_without_values(
    spool: Path, tmp_path: Path, monkeypatch
) -> None:
    from agent_mail.registry import ProjectRegistry
    from agent_mail.store import AgentMailStore

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register("sample", checkout)
    config = Configuration(tmp_path / "config.yaml")
    config.write({"schema": 1, "defaults": {"environment": ["LOCALE_ARCHIVE_2_27"]}})
    monkeypatch.setenv("AGENT_MAIL_CONFIG", str(config.path))
    monkeypatch.setenv("WITHHELD_TOKEN", "must-never-appear-in-output")
    monkeypatch.setenv("LOCALE_ARCHIVE_2_27", "private-locale-path")
    monkeypatch.setattr("agent_mail.doctor.shutil.which", lambda command: None)
    checks = diagnose(spool)
    baseline = [check for check in checks if check["name"] == "environment:baseline"]
    assert len(baseline) == 1
    assert "LOCALE_ARCHIVE_2_27" in baseline[0]["detail"]
    details = [
        check["detail"] for check in checks if check["name"].startswith("environment:sample#")
    ]
    assert details
    assert all("WITHHELD_TOKEN" in detail for detail in details)
    assert all("declared names only: LOCALE_ARCHIVE_2_27" in detail for detail in details)
    assert all(
        "LOCALE_ARCHIVE_2_27" not in detail.split("inherited names withheld")[1]
        for detail in details
    )
    assert "must-never-appear-in-output" not in str(checks)
    assert "private-locale-path" not in str(checks)


def test_doctor_reports_baseline_environment_once_for_unconfigured_roles(
    spool: Path, tmp_path: Path, monkeypatch
) -> None:
    from agent_mail.registry import ProjectRegistry
    from agent_mail.store import AgentMailStore

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    registry = ProjectRegistry(AgentMailStore(spool))
    registry.register("sample", checkout)
    config = Configuration(tmp_path / "config.yaml")
    config.write({"schema": 1, "defaults": {"auto_launch": False}})
    monkeypatch.setenv("AGENT_MAIL_CONFIG", str(config.path))
    monkeypatch.setenv("WITHHELD_TOKEN", "must-never-appear-in-output")
    monkeypatch.setattr("agent_mail.doctor.shutil.which", lambda command: None)
    checks = diagnose(spool)
    environment = [check for check in checks if check["name"].startswith("environment:")]
    assert len(environment) == 1
    assert environment[0]["name"] == "environment:baseline"
    assert "WITHHELD_TOKEN" in environment[0]["detail"]
    assert "must-never-appear-in-output" not in str(checks)
