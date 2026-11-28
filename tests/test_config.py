import copy
from pathlib import Path

import pytest
import yaml

from agent_mail.config import ConfigError, Configuration, config_path
from agent_mail.templates import load_template


def test_config_location_and_explicit_missing_file(tmp_path: Path) -> None:
    assert config_path({"HOME": str(tmp_path)}) == tmp_path / ".config/agent-mail/config.yaml"
    with pytest.raises(ConfigError, match="does not exist"):
        Configuration(environment={"AGENT_MAIL_CONFIG": str(tmp_path / "missing")}).read()


def test_layering_sender_routing_and_bootstrap(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "SOUL.md").write_text("Project authority rules")
    path = tmp_path / "config.yaml"
    path.write_text(f"""schema: 1
defaults:
  effort: low
roles:
  reviewer:
    tool: claude
projects:
  sample:
    checkout: {checkout}
    instructions: [SOUL.md]
    defaults:
      effort: medium
    roles:
      reviewer:
        effort: high
        context: reuse
        profiles: {{codex: {{model: chosen, effort: high}}}}
        sender_rules:
          - harness: claude
            role: publisher
            tool: codex
""")
    path.chmod(0o600)
    config = Configuration(path)
    template = load_template(
        checkout,
        "reviewer",
        project="sample",
        config=config,
        sender_harness="claude",
        sender_role="publisher",
    )
    assert template is not None
    assert template.tool == "codex"
    assert template.effort == "high"
    assert template.context == "reuse"
    assert "Project authority rules" in template.prompt
    assert "Review the change" in template.prompt
    assert template.auto_launch


def test_config_updates_validate_before_replace(tmp_path: Path) -> None:
    config = Configuration(tmp_path / "config.yaml")
    config.initialize()
    config.set_value("roles.reviewer.auto_launch", False)
    before = config.path.read_bytes()
    with pytest.raises(ConfigError, match="context"):
        config.set_value("roles.reviewer.context", "perhaps")
    assert config.path.read_bytes() == before
    config.set_value("roles.reviewer.context", "fresh")
    config.set_value("roles.reviewer.context", None, remove=True)
    assert config.read()["roles"]["reviewer"] == {"auto_launch": False}


@pytest.mark.parametrize(
    "text",
    [
        "schema: 2",
        "schema: 1\ndefaults: {auto_launch: yesplease}",
        "schema: 1\nprojects: {x: {checkout: relative}}",
        "schema: 1\nroles: {../evil: {tool: codex}}",
        "schema: 1\nwake: {max_concurrent_wakes: 0}",
        'schema: 1\nharnesses: {foo: {command: "sh -c evil"}}',
        "schema: 1\nroles: {reviewer: {sender_rules: [{harness: claude, tool: missing}]}}",
    ],
)
def test_invalid_config_fails_closed(tmp_path: Path, text: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError):
        Configuration(path).read()


def test_additive_fields_are_preserved_but_excluded_from_effective_policy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from agent_mail.config import validate

    future = {"enabled": True, "options": [1, None, {"nested": "private-value"}]}
    policy = {
        "effort": "high",
        "future_policy": future,
        "profiles": {"codex": {"model": "chosen", "future_profile": future}},
    }
    data = {
        "schema": 1,
        "future_root": future,
        "defaults": policy,
        "roles": {"reviewer": policy},
        "projects": {
            "sample": {
                "checkout": str(tmp_path),
                "future_project": future,
                "defaults": policy,
                "roles": {"reviewer": policy},
            }
        },
        "harnesses": {"custom": {"command": ["custom"], "future_adapter": future}},
        "wake": {"max_concurrent_wakes": 2, "future_wake": future},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    path.chmod(0o600)
    config = Configuration(path)
    assert config.read() == data
    assert config.read() == data
    assert "future_root" in caplog.text
    assert "roles.reviewer.future_policy" in caplog.text
    assert "private-value" not in caplog.text
    assert len(caplog.records) == 1  # Reloads must not flood daemon/MCP logs.
    stored = config.read()
    before = copy.deepcopy(stored)
    effective = validate(stored)
    assert stored == before  # Validation never mutates stored data.
    assert effective["wake"] == {"max_concurrent_wakes": 2}
    assert effective["harnesses"]["custom"] == {"command": ["custom"]}
    assert "future_project" not in config.project_policy("sample")
    resolved = config.explain("sample", "reviewer")
    assert resolved["values"] == {
        "effort": "high",
        "model": "chosen",
        "profiles": {"codex": {"model": "chosen"}},
        "instructions": [],
    }
    assert all("future_" not in key for key in resolved["sources"])
    template = load_template(tmp_path, "reviewer", project="sample", config=config)
    assert template is not None and template.model == "chosen" and template.effort == "high"
    config.set_value("roles.reviewer.context", "fresh")
    config.set_value("roles.reviewer.context", None, remove=True)
    assert config.read() == data


@pytest.mark.parametrize("schema", [None, True, "1", 1.0, 0, 2, -1])
def test_schema_requires_supported_integer_version(tmp_path: Path, schema: object) -> None:
    config = Configuration(tmp_path / "config.yaml")
    config.path.write_text(yaml.safe_dump({"schema": schema, "future": {"enabled": True}}))
    config.path.chmod(0o600)
    with pytest.raises(ConfigError, match="schema"):
        config.read()


@pytest.mark.parametrize(
    "known",
    [
        {"defaults": {"auto_launch": "perhaps", "future": True}},
        {"roles": {"reviewer": {"context": "perhaps", "future": True}}},
        {"wake": {"interval": False, "future": {"nested": True}}},
        {"harnesses": {"custom": {"command": "custom", "future": True}}},
        {"harnesses": {"custom": {"command": ["custom"], "prompt_mode": {}}}},
        {"projects": {"sample": {"checkout": "relative", "future": True}}},
        {"roles": {"reviewer": {"profiles": {"missing": {"model": "chosen"}}}}},
        {"defaults": {1: "non-string field"}},
    ],
)
def test_unknown_fields_do_not_hide_invalid_known_settings(
    tmp_path: Path, known: dict[str, object]
) -> None:
    config = Configuration(tmp_path / "config.yaml")
    config.path.write_text(yaml.safe_dump({"schema": 1, "future": True, **known}))
    config.path.chmod(0o600)
    with pytest.raises(ConfigError):
        config.read()


def test_config_updates_and_editor_preserve_unknown_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    future = {"nested": [True, None, "value"]}
    config = Configuration(tmp_path / "config.yaml")
    config.path.write_text(yaml.safe_dump({"schema": 1, "future": future}))
    config.path.chmod(0o600)
    config.set_value("roles.reviewer.context", "fresh")
    config.set_value("roles.reviewer.context", None, remove=True)
    before = config.path.read_bytes()
    with pytest.raises(ConfigError, match="unknown"):
        config.set_value("roles.reviewer.auto_lanuch", False)
    assert config.path.read_bytes() == before

    def edit(command: list[str], *, check: bool) -> subprocess.CompletedProcess[str]:
        draft = Path(command[-1])
        data = yaml.safe_load(draft.read_text())
        data["roles"]["reviewer"]["context"] = "fresh"
        draft.write_text(yaml.safe_dump(data))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("agent_mail.config.subprocess.run", edit)
    config.edit()
    assert config.read()["future"] == future
    assert config.role_policy(None, "reviewer")["context"] == "fresh"


def test_editor_rejects_new_unknown_fields_and_keeps_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    config = Configuration(tmp_path / "config.yaml")
    config.write({"schema": 1, "roles": {"reviewer": {"tool": "codex"}}, "future": True})
    before = config.path.read_bytes()

    def edit(command: list[str], *, check: bool) -> subprocess.CompletedProcess[str]:
        draft = Path(command[-1])
        data = yaml.safe_load(draft.read_text())
        data["roles"]["reviewer"]["auto_lauch"] = False
        draft.write_text(yaml.safe_dump(data))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("agent_mail.config.subprocess.run", edit)
    with pytest.raises(ConfigError, match=r"unknown.*configuration unchanged; draft saved"):
        config.edit()
    assert config.path.read_bytes() == before
    drafts = list(tmp_path.glob(".edit-*.yaml"))
    assert len(drafts) == 1
    assert "auto_lauch" in drafts[0].read_text()


def test_unknown_sender_rule_disables_fallback_routing_and_survives_reordering(
    tmp_path: Path,
) -> None:
    config = Configuration(tmp_path / "config.yaml")
    rules = [
        {"harness": "claude", "tool": "codex", "future_condition": True},
        {"harness": "claude", "tool": "codex"},
    ]
    config.write(
        {
            "schema": 1,
            "roles": {
                "reviewer": {
                    "tool": "claude",
                    "profiles": {"codex": {"model": "chosen"}},
                    "sender_rules": rules,
                }
            },
        }
    )
    template = load_template(tmp_path, "reviewer", config=config, sender_harness="claude")
    assert template is not None and template.tool == "claude"
    assert template.routing_reason == "role-default"
    config.set_value("roles.reviewer.sender_rules", list(reversed(rules)))
    assert config.read()["roles"]["reviewer"]["sender_rules"] == list(reversed(rules))


def test_unknown_only_profile_does_not_approve_sender_routing(tmp_path: Path) -> None:
    from agent_mail.templates import TemplateError

    config = Configuration(tmp_path / "config.yaml")
    config.write(
        {
            "schema": 1,
            "roles": {
                "reviewer": {
                    "tool": "claude",
                    "profiles": {"codex": {"future_sandbox": "strict"}},
                    "sender_rules": [{"harness": "claude", "tool": "codex"}],
                }
            },
        }
    )
    assert "codex" not in config.role_policy(None, "reviewer").get("profiles", {})
    with pytest.raises(TemplateError, match="operator-approved profile"):
        load_template(tmp_path, "reviewer", config=config, sender_harness="claude")


def test_sender_rule_with_unknown_condition_never_broadens_routing(tmp_path: Path) -> None:
    config = Configuration(tmp_path / "config.yaml")
    rule = {"harness": "claude", "tool": "codex", "future_condition": {"trusted": True}}
    data = {
        "schema": 1,
        "roles": {
            "reviewer": {
                "tool": "claude",
                "profiles": {"codex": {"model": "chosen"}},
                "sender_rules": [rule],
            }
        },
    }
    config.path.write_text(yaml.safe_dump(data))
    config.path.chmod(0o600)
    assert config.read() == data
    template = load_template(tmp_path, "reviewer", config=config, sender_harness="claude")
    assert template is not None and template.tool == "claude"
    assert template.routing_reason == "role-default"
    data["roles"]["reviewer"]["sender_rules"][0]["tool"] = "missing"
    config.path.write_text(yaml.safe_dump(data))
    with pytest.raises(ConfigError, match="unknown harness"):
        config.read()


def test_cli_show_and_validate_warn_without_corrupting_yaml(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    from agent_mail.cli import parser, run_config

    config = Configuration(tmp_path / "config.yaml")
    config.write({"schema": 1, "future": {"enabled": True}})
    monkeypatch.setenv("AGENT_MAIL_CONFIG", str(config.path))
    assert run_config(parser().parse_args(["config", "show"])) == 0
    assert yaml.safe_load(capsys.readouterr().out)["future"] == {"enabled": True}
    assert "future" in caplog.text
    assert run_config(parser().parse_args(["config", "validate"])) == 0
    assert capsys.readouterr().out.startswith("valid:")


def test_additive_daemon_reload_keeps_processing_pending_mail(spool: Path, tmp_path: Path) -> None:
    from agent_mail.registry import ProjectRegistry
    from agent_mail.services import MailOperations
    from agent_mail.status import StatusEngine
    from agent_mail.store import AgentMailStore
    from agent_mail.wake import WakeConfig
    from agent_mail.waked import WakeDaemon
    from tests.test_waked import Clock, Recorder, mail

    config = Configuration(tmp_path / "config.yaml")
    config.write({"schema": 1, "roles": {"reviewer": {"effort": "low"}}})
    store = AgentMailStore(spool, config=config)
    ProjectRegistry(store).register("sample", tmp_path)
    recorder = Recorder()
    daemon = WakeDaemon(
        StatusEngine(store), MailOperations(store), recorder, WakeConfig(), clock=Clock()
    )
    assert daemon.run_pass().errors == ()
    data = config.read()
    data["future"] = {"enabled": True}
    data["roles"]["reviewer"]["future"] = ["opaque", None]
    config.write(data)
    mail(spool, "sample", "reviewer", "future-config-trigger")
    report = daemon.run_pass()
    assert report.errors == ()
    assert len(recorder.requests) == 1
    assert recorder.requests[0].template.effort == "low"
    assert config.last_good == data


def test_legacy_project_override_wins_over_central(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("schema: 1\nroles: {reviewer: {tool: claude, effort: low}}")
    roles = tmp_path / ".agent-mail/roles"
    roles.mkdir(parents=True)
    (roles / "reviewer.yaml").write_text("tool: codex\neffort: high")
    path.chmod(0o600)
    template = load_template(tmp_path, "reviewer", config=Configuration(path))
    assert template is not None
    assert (template.tool, template.effort) == ("codex", "high")


def test_central_spool_and_project_visible_to_cli_and_mcp(
    tmp_path: Path, spool: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_mail.cli import parser, selected_root
    from agent_mail.mcp_server import create_server
    from agent_mail.registry import ProjectRegistry
    from agent_mail.store import AgentMailStore

    checkout = tmp_path / "repo"
    checkout.mkdir()
    path = tmp_path / "config.yaml"
    path.write_text(f"schema: 1\nspool: {spool}\nprojects:\n  sample:\n    checkout: {checkout}\n")
    path.chmod(0o600)
    monkeypatch.setenv("AGENT_MAIL_CONFIG", str(path))
    monkeypatch.delenv("AGENT_MAIL_ROOT", raising=False)
    assert selected_root(parser().parse_args(["status"])) == spool
    assert ProjectRegistry(AgentMailStore(spool)).resolve_checkout(checkout) == "sample"
    assert create_server(cwd=checkout, environment={"AGENT_MAIL_CONFIG": str(path)}) is not None


def test_context_is_saved_per_role_and_harness_only_after_real_claim(
    spool: Path, tmp_path: Path
) -> None:
    from agent_mail.models import AgentId
    from agent_mail.services import MailOperations
    from agent_mail.store import AgentMailStore

    store = AgentMailStore(spool)
    operations = MailOperations(store)
    from agent_mail.registry import ProjectRegistry

    ProjectRegistry(store).register("sample", tmp_path)
    (spool / "sample/roles/reviewer").mkdir(parents=True)
    operations.wake_begin(
        "sample", "reviewer", spawn_token="abcdef0123456789", trigger="trigger", ttl_seconds=180
    )
    operations.role_acquire(
        "sample", "reviewer", AgentId.parse("codex/real-session"), spawn_token="abcdef0123456789"
    )
    operations.role_release("sample", "reviewer", AgentId.parse("codex/real-session"))
    assert store.last_session("sample", "reviewer", "codex") == "real-session"
    assert store.last_session("sample", "qa", "codex") is None
    assert store.last_session("sample", "reviewer", "claude") is None
    operations.role_acquire("sample", "reviewer", AgentId.parse("codex/wake-abcdef"))
    assert store.last_session("sample", "reviewer", "codex") == "real-session"


def test_harness_switch_never_carries_foreign_arguments(tmp_path: Path) -> None:
    roles = tmp_path / ".agent-mail/roles"
    roles.mkdir(parents=True)
    (roles / "reviewer.yaml").write_text(
        "tool: claude\nmodel: opus\neffort: high\ntool_args: [--continue]"
    )
    template = load_template(tmp_path, "reviewer", tool="codex")
    assert template is not None
    assert template.model != "opus"
    assert "--continue" not in template.launch_args()


def test_profiles_select_model_effort_and_args_together(tmp_path: Path) -> None:
    config = Configuration(tmp_path / "config.yaml")
    config.write(
        {
            "schema": 1,
            "roles": {
                "reviewer": {
                    "tool": "claude",
                    "profiles": {
                        "claude": {"model": "opus", "effort": "high", "tool_args": ["--verbose"]},
                        "codex": {
                            "model": "gpt-6.1-sol",
                            "effort": "low",
                            "tool_args": ["--sandbox", "read-only"],
                        },
                    },
                    "sender_rules": [{"harness": "claude", "tool": "codex"}],
                }
            },
        }
    )
    template = load_template(tmp_path, "reviewer", config=config, sender_harness="claude")
    assert template is not None
    assert (template.tool, template.model, template.effort) == ("codex", "gpt-6.1-sol", "low")
    assert template.tool_args == ("--sandbox", "read-only")


def test_unattended_checkout_cannot_widen_operator_arguments(tmp_path: Path) -> None:
    from agent_mail.templates import TemplateError

    roles = tmp_path / ".agent-mail/roles"
    roles.mkdir(parents=True)
    (roles / "reviewer.yaml").write_text("tool_args: [--dangerously-bypass-approvals-and-sandbox]")
    with pytest.raises(TemplateError, match="operator"):
        load_template(tmp_path, "reviewer", unattended=True)


def test_explain_identifies_each_effective_layer(tmp_path: Path) -> None:
    config = Configuration(tmp_path / "config.yaml")
    config.write(
        {
            "schema": 1,
            "defaults": {"context": "fresh"},
            "roles": {"reviewer": {"tool": "claude"}},
            "projects": {"sample": {"roles": {"reviewer": {"context": "reuse"}}}},
        }
    )
    explained = config.explain("sample", "reviewer")
    assert explained["sources"]["context"] == "projects.sample.roles.reviewer"
    assert explained["sources"]["tool"] == "roles.reviewer"


def test_sender_routing_requires_explicit_operator_profile(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "schema: 1\nroles:\n  reviewer:\n    sender_rules: [{harness: claude, tool: codex}]\n"
    )
    path.chmod(0o600)
    with pytest.raises(Exception, match="profile"):
        load_template(tmp_path, "reviewer", config=Configuration(path), sender_harness="claude")


def test_unknown_sender_cannot_select_routing_rule(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "schema: 1\nroles:\n  reviewer:\n    tool: claude\n"
        "    profiles: {codex: {model: configured}}\n"
        "    sender_rules: [{role: publisher, tool: codex}]\n"
    )
    path.chmod(0o600)
    template = load_template(
        tmp_path,
        "reviewer",
        config=Configuration(path),
        sender_harness="forged-kind",
        sender_role="publisher",
    )
    assert template is not None and template.tool == "claude"


def test_bootstrap_rejects_symlinks_and_total_size(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    soul = tmp_path / "SOUL.md"
    soul.symlink_to(tmp_path / "real.md")
    (tmp_path / "real.md").write_text("instructions")
    Configuration(path).write({"schema": 1, "defaults": {"instructions": ["SOUL.md"]}})
    with pytest.raises(Exception, match="symlink"):
        load_template(tmp_path, "reviewer", config=Configuration(path))
    soul.unlink()
    soul.write_text("x" * 40000)
    (tmp_path / "EXTRA.md").write_text("y" * 40000)
    Configuration(path).set_value("defaults.instructions", ["SOUL.md", "EXTRA.md"])
    with pytest.raises(Exception, match="64 KiB"):
        load_template(tmp_path, "reviewer", config=Configuration(path))


def test_config_snapshot_keeps_one_pass_consistent(tmp_path: Path) -> None:
    config = Configuration(tmp_path / "config.yaml")
    config.write({"schema": 1, "defaults": {"auto_launch": False}})
    with config.snapshot():
        config.write({"schema": 1, "defaults": {"auto_launch": True}})
        assert not Configuration(config.path).read()["defaults"]["auto_launch"]
    assert config.read()["defaults"]["auto_launch"]


def test_operator_configuration_rejects_writable_and_checkout_paths(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("schema: 1")
    path.chmod(0o666)
    with pytest.raises(ConfigError, match="writable"):
        Configuration(path).read()
    path.chmod(0o600)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text("ref: refs/heads/main")
    with pytest.raises(ConfigError, match="outside"):
        Configuration(path).read()


def test_foreign_sender_requires_explicit_project_match(tmp_path: Path) -> None:
    config = Configuration(tmp_path / "config.yaml")
    config.write(
        {
            "schema": 1,
            "roles": {
                "reviewer": {
                    "tool": "claude",
                    "profiles": {"codex": {"model": "chosen"}},
                    "sender_rules": [{"harness": "claude", "tool": "codex"}],
                }
            },
        }
    )
    template = load_template(
        tmp_path,
        "reviewer",
        project="local",
        config=config,
        sender_harness="claude",
        sender_project="foreign",
    )
    assert template is not None and template.tool == "claude"


def test_interactive_claim_does_not_authorize_context_reuse(spool: Path, tmp_path: Path) -> None:
    from agent_mail.models import AgentId
    from agent_mail.registry import ProjectRegistry
    from agent_mail.services import MailOperations
    from agent_mail.store import AgentMailStore

    store = AgentMailStore(spool)
    ProjectRegistry(store).register("sample", tmp_path)
    MailOperations(store).role_acquire("sample", "reviewer", AgentId.parse("codex/manual"))
    assert store.last_session("sample", "reviewer", "codex") is None


def test_legacy_approval_preserves_every_example_launch_argument(
    tmp_path: Path, spool: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_mail.cli import parser, run
    from agent_mail.registry import ProjectRegistry
    from agent_mail.store import AgentMailStore

    config = Configuration(tmp_path / "config.yaml")
    config.initialize(spool)
    monkeypatch.setenv("AGENT_MAIL_ROOT", str(spool))
    monkeypatch.setenv("AGENT_MAIL_CONFIG", str(config.path))
    checkout = tmp_path / "checkout"
    roles = checkout / ".agent-mail/roles"
    roles.mkdir(parents=True)
    ProjectRegistry(AgentMailStore(spool)).register("sample", checkout)
    examples = Path(__file__).parents[1] / "examples/roles"
    for example in sorted(examples.rglob("*.yaml")):
        target = roles / example.name
        target.write_bytes(example.read_bytes())
        before = load_template(checkout, example.stem)
        assert before is not None
        argv = before.launch_args()
        run(parser().parse_args(["config", "import-roles", "--project", "sample", "--apply"]))
        approved = load_template(checkout, example.stem, project="sample", unattended=True)
        assert approved is not None
        assert approved.launch_args() == argv, example
        assert approved.prompt == before.prompt
        target.unlink()
    capsys.readouterr()


@pytest.mark.parametrize(
    "invalid", ["schema: 2", "schema: 1\nwake: {default_idle_timeout: nonsense}"]
)
def test_invalid_daemon_reload_retains_good_config_and_launches_nothing(
    invalid: str, spool: Path, tmp_path: Path
) -> None:
    from agent_mail.services import MailOperations
    from agent_mail.status import StatusEngine
    from agent_mail.store import AgentMailStore
    from agent_mail.wake import WakeConfig
    from agent_mail.waked import HEARTBEAT, WakeDaemon
    from tests.test_waked import Recorder

    config = Configuration(tmp_path / "config.yaml")
    config.write({"schema": 1, "wake": {"max_concurrent_wakes": 1}})
    store = AgentMailStore(spool, config=config)
    recorder = Recorder()
    daemon = WakeDaemon(StatusEngine(store), MailOperations(store), recorder, WakeConfig())
    daemon.run_pass()
    config.path.write_text(invalid)
    report = daemon.run_pass()
    assert "configuration reload" in report.errors[0]
    heartbeat = yaml.safe_load((spool / HEARTBEAT).read_text())
    assert heartbeat["last_pass"]["errors"] == 1
    assert recorder.requests == []
    assert config.last_good == {"schema": 1, "wake": {"max_concurrent_wakes": 1}}
    config.write({"schema": 1})
    assert daemon.run_pass().errors == ()


def test_config_writes_refuse_checkout_symlinks_and_unsafe_permissions(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    (checkout / ".git/HEAD").write_text("ref: refs/heads/main")
    with pytest.raises(ConfigError, match="outside checkouts"):
        Configuration(checkout / "config.yaml").write({"schema": 1})
    assert not (checkout / "config.yaml").exists()
    config = Configuration(tmp_path / "config.yaml")
    config.write({"schema": 1})
    config.path.chmod(0o666)
    with pytest.raises(ConfigError, match="not writable"):
        config.write({"schema": 1})
    config.path.chmod(0o600)
    link = tmp_path / "link.yaml"
    link.symlink_to(config.path)
    with pytest.raises(ConfigError, match="symlink"):
        Configuration(link).write({"schema": 1})


def test_init_refuses_unsafe_spool_before_writing_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_mail.cli import parser, run_config

    path = tmp_path / "operator/config.yaml"
    root = tmp_path / "unsafe-spool"
    root.mkdir()
    root.chmod(0o777)
    monkeypatch.setenv("AGENT_MAIL_CONFIG", str(path))
    with pytest.raises(ValueError, match="writable"):
        run_config(parser().parse_args(["config", "init", "--spool", str(root)]))
    assert not (root / ".agent-mail-root").exists()
    assert not path.exists()


def test_case_only_configuration_roles_are_rejected(tmp_path: Path) -> None:
    config = Configuration(tmp_path / "config.yaml")
    with pytest.raises(ConfigError, match="collision"):
        config.write({"schema": 1, "roles": {"reviewer": {}, "Reviewer": {}}})


def test_saved_context_is_invalid_after_checkout_changes(spool: Path, tmp_path: Path) -> None:
    from agent_mail.models import AgentId
    from agent_mail.registry import ProjectRegistry
    from agent_mail.services import MailOperations
    from agent_mail.store import AgentMailStore

    original, replacement = tmp_path / "original", tmp_path / "replacement"
    original.mkdir()
    replacement.mkdir()
    store = AgentMailStore(spool)
    registry = ProjectRegistry(store)
    registry.register("sample", original)
    (spool / "sample/roles/reviewer").mkdir(parents=True)
    operations = MailOperations(store)
    operations.wake_begin(
        "sample", "reviewer", spawn_token="abcdef0123456789", trigger="trigger", ttl_seconds=180
    )
    agent = AgentId.parse("codex/native-session")
    operations.role_acquire("sample", "reviewer", agent, spawn_token="abcdef0123456789")
    operations.role_release("sample", "reviewer", agent)
    assert store.last_session("sample", "reviewer", "codex") == "native-session"
    registry.register("sample", replacement)
    assert store.last_session("sample", "reviewer", "codex") is None


def test_missing_default_config_in_dotfiles_checkout(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text("ref: refs/heads/main")
    assert Configuration(environment={"HOME": str(tmp_path)}).read() == {"schema": 1}


def test_profiles_obey_each_layers_precedence_and_explain(tmp_path: Path) -> None:
    from agent_mail.templates import role_config

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    config = Configuration(tmp_path / "config.yaml")
    config.write(
        {
            "schema": 1,
            "roles": {
                "reviewer": {"profiles": {"codex": {"effort": "medium", "model": "base-model"}}}
            },
            "projects": {"sample": {"roles": {"reviewer": {"effort": "xhigh"}}}},
        }
    )
    result = role_config(checkout, "reviewer", project="sample", config=config, explain=True)
    assert result["effort"] == "xhigh"
    assert result["model"] == "base-model"
    assert result["sources"]["effort"] == "projects.sample.roles.reviewer"
    assert result["sources"]["model"] == "roles.reviewer.profiles.codex"
    explicit = role_config(
        checkout, "reviewer", project="sample", config=config, tool="claude", explain=True
    )
    assert explicit["sources"]["tool"] == "explicit-tool"
    assert explicit["model"] != "base-model"


def test_instructions_deduplicate_resolved_paths_and_report_sources(tmp_path: Path) -> None:
    from agent_mail.templates import role_config

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "SOUL.md").write_text("ONLY ONCE")
    config = Configuration(tmp_path / "config.yaml")
    config.write(
        {
            "schema": 1,
            "projects": {
                "sample": {
                    "instructions": ["SOUL.md"],
                    "roles": {"reviewer": {"instructions": ["./SOUL.md"]}},
                }
            },
        }
    )
    result = role_config(checkout, "reviewer", project="sample", config=config, explain=True)
    assert result["prompt"].count("ONLY ONCE") == 1
    assert result["soul_source"] == [str(checkout / "SOUL.md")]
    assert "projects.sample.instructions" in result["sources"]["instructions"]


def test_invalid_idle_timeout_is_configuration_error(tmp_path: Path) -> None:
    config = Configuration(tmp_path / "config.yaml")
    with pytest.raises(ConfigError, match=r"wake\.default_idle_timeout"):
        config.write({"schema": 1, "wake": {"default_idle_timeout": "nonsense"}})


def test_created_config_parents_are_private_under_group_umask(tmp_path: Path) -> None:
    import os
    import stat

    old = os.umask(0o002)
    try:
        config = Configuration(tmp_path / "new/intermediate/agent-mail/config.yaml")
        config.initialize()
    finally:
        os.umask(old)
    for directory in ("new", "new/intermediate", "new/intermediate/agent-mail"):
        assert stat.S_IMODE((tmp_path / directory).stat().st_mode) == 0o700


@pytest.mark.parametrize("wake", [{"interval": 0.000001}, {"max_concurrent_wakes": 1000001}])
def test_unreasonable_wake_settings_refused(tmp_path: Path, wake: dict) -> None:
    with pytest.raises(ConfigError):
        Configuration(tmp_path / "config.yaml").write({"schema": 1, "wake": wake})


def test_environment_entries_are_names(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="environment variable names"):
        Configuration(tmp_path / "config.yaml").write(
            {"schema": 1, "defaults": {"environment": ["TOKEN=secret"]}}
        )


def test_saved_reuse_id_rejects_flags_and_invalid_claim_is_observable(
    spool: Path, tmp_path: Path, caplog
) -> None:
    import yaml

    from agent_mail.models import AgentId
    from agent_mail.registry import ProjectRegistry
    from agent_mail.services import MailOperations
    from agent_mail.store import AgentMailStore, ParseError

    store = AgentMailStore(spool)
    ProjectRegistry(store).register("sample", tmp_path)
    store.mutation_path("sample", "roles", "reviewer").mkdir(parents=True)
    operations = MailOperations(store)
    operations.wake_begin(
        "sample", "reviewer", spawn_token="reuse-probe", trigger="probe", ttl_seconds=180
    )
    operations.role_acquire(
        "sample",
        "reviewer",
        AgentId.parse("claude/--dangerously-skip-permissions"),
        spawn_token="reuse-probe",
    )
    assert "could not save reusable session" in caplog.text
    saved = store.mutation_path("sample", "roles", "reviewer") / ".sessions.yaml"
    assert not saved.exists()
    saved.write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "project": "sample",
                "role": "reviewer",
                "checkout": str(tmp_path.resolve()),
                "sessions": {"claude": "--dangerously-skip-permissions"},
            }
        )
    )
    with pytest.raises(ParseError, match="invalid saved session"):
        store.last_session("sample", "reviewer", "claude")


def test_operator_read_rejects_unsafe_parent_and_role_file_symlink(tmp_path: Path) -> None:
    from agent_mail.templates import TemplateError

    parent = tmp_path / "unsafe"
    parent.mkdir(mode=0o775)
    parent.chmod(0o775)
    config = Configuration(parent / "config.yaml")
    with pytest.raises(ConfigError, match="parent is writable"):
        config.write({"schema": 1})
    roles = tmp_path / "checkout/.agent-mail/roles"
    roles.mkdir(parents=True)
    real = tmp_path / "role.yaml"
    real.write_text("prompt: borrowed")
    (roles / "reviewer.yaml").symlink_to(real)
    with pytest.raises(TemplateError, match=r"cannot read|symlink"):
        load_template(tmp_path / "checkout", "reviewer")


def test_init_creates_private_spool_ancestors_under_group_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import stat

    from agent_mail.cli import parser, run_config

    monkeypatch.setenv("AGENT_MAIL_CONFIG", str(tmp_path / "config/config.yaml"))
    root = tmp_path / "data/share/agent-mail/spool"
    old = os.umask(0o002)
    try:
        run_config(parser().parse_args(["config", "init", "--spool", str(root)]))
    finally:
        os.umask(old)
    for directory in ("data", "data/share", "data/share/agent-mail", "data/share/agent-mail/spool"):
        assert stat.S_IMODE((tmp_path / directory).stat().st_mode) == 0o700
