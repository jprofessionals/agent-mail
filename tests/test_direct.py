from __future__ import annotations

import shlex
from dataclasses import replace
from pathlib import Path

import pytest

from agent_mail.cli import main
from agent_mail.config import Configuration
from agent_mail.direct import DirectRunError, direct_environment, direct_run, execute
from agent_mail.registry import ProjectRegistry
from agent_mail.store import AgentMailStore
from agent_mail.templates import (
    RoleTemplate,
    TemplateError,
    TemplateSource,
    load_template,
    with_launch_overrides,
)


def template(tool: str, tool_args: tuple[str, ...] = ()) -> RoleTemplate:
    return RoleTemplate(
        "reviewer", TemplateSource.BUILTIN, tool, "ephemeral", "Review the change.",
        tool_args, "m1", "high",
    )  # fmt: skip


@pytest.fixture
def checkout(spool: Path, tmp_path: Path) -> Path:
    path = tmp_path / "checkout"
    path.mkdir()
    ProjectRegistry(AgentMailStore(spool)).register("receiver", path)
    return path


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A PATH holding only the stub tools a test writes, so no real tool runs."""
    path = tmp_path / "bin"
    path.mkdir()
    monkeypatch.setenv("PATH", f"{path}:/usr/bin:/bin")
    return path


def stub(bin_dir: Path, name: str, body: str) -> Path:
    script = bin_dir / name
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def exec_cli(spool: Path, *args: str) -> int:
    with pytest.raises(SystemExit) as exit_info:
        main(["--root", str(spool), "role", "exec", *args])
    code = exit_info.value.code
    assert isinstance(code, int)
    return code


def test_codex_runs_exec_with_launch_args_cwd_and_stdin(tmp_path: Path) -> None:
    run = direct_run(template("codex", ("-s", "workspace-write")), "Check main.", tmp_path)

    assert run.argv == (
        "codex", "exec",
        "-m", "m1", "-c", 'model_reasoning_effort="high"', "-s", "workspace-write",
        "-C", str(tmp_path), "-",
    )  # fmt: skip
    assert run.cwd == tmp_path


def test_claude_runs_print_mode_with_launch_args_and_no_positional_prompt(
    tmp_path: Path,
) -> None:
    run = direct_run(template("claude", ("--permission-mode", "acceptEdits")), "x", tmp_path)

    assert run.argv == (
        "claude", "-p", "--model", "m1", "--effort", "high", "--permission-mode", "acceptEdits",
    )  # fmt: skip


@pytest.mark.parametrize(
    ("tool", "tool_args", "expected"),
    [
        ("codex", (), ("-m", "m2", "-c", 'model_reasoning_effort="low"')),
        (
            "codex",
            ("-m", "x", "-c", 'model_reasoning_effort="max"', "-s", "workspace-write"),
            ("-m", "m2", "-c", 'model_reasoning_effort="low"', "-s", "workspace-write"),
        ),
        (
            "codex",
            ("--model=x", '--config=model_reasoning_effort="max"', "-c", "other=1"),
            ("-m", "m2", "-c", 'model_reasoning_effort="low"', "-c", "other=1"),
        ),
        ("claude", (), ("--model", "m2", "--effort", "low")),
        (
            "claude",
            ("--model", "x", "--effort", "max", "--permission-mode", "plan"),
            ("--model", "m2", "--effort", "low", "--permission-mode", "plan"),
        ),
        ("claude", ("--model=x", "--effort=max"), ("--model", "m2", "--effort", "low")),
        ("codex", ("-mx",), ("-m", "m2", "-c", 'model_reasoning_effort="low"')),
        (
            "codex",
            ("-c", 'model_reasoning_effort = "max"'),
            ("-m", "m2", "-c", 'model_reasoning_effort="low"'),
        ),
        (
            "codex",
            ('-cmodel_reasoning_effort="max"',),
            ("-m", "m2", "-c", 'model_reasoning_effort="low"'),
        ),
        (
            "codex",
            ("-c", 'instructions="Explain model_reasoning_effort=high"'),
            (
                "-m",
                "m2",
                "-c",
                'model_reasoning_effort="low"',
                "-c",
                'instructions="Explain model_reasoning_effort=high"',
            ),
        ),
        (
            "claude",
            ("--append-system-prompt", "Explain --effort usage"),
            (
                "--model",
                "m2",
                "--effort",
                "low",
                "--append-system-prompt",
                "Explain --effort usage",
            ),
        ),
    ],
)
def test_overrides_replace_template_values_without_repeating_a_flag(
    tool: str, tool_args: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    overridden = with_launch_overrides(template(tool, tool_args), model="m2", effort="low")

    assert overridden.launch_args() == expected


def test_one_override_leaves_the_other_value_as_the_template_set_it() -> None:
    assert with_launch_overrides(template("claude"), model="m2").launch_args() == (
        "--model", "m2", "--effort", "high",
    )  # fmt: skip
    assert with_launch_overrides(
        template("claude", ("--model", "x")), effort="low"
    ).launch_args() == ("--effort", "low", "--model", "x")


@pytest.mark.parametrize(
    ("tool", "overrides", "message"),
    [
        ("codex", {"model": "--pasted flag"}, "not a valid model name"),
        ("codex", {"model": ""}, "not a valid model name"),
        ("codex", {"effort": "huge"}, "unsupported effort for codex"),
        ("claude", {"effort": "ultra"}, "unsupported effort for claude"),
    ],
)
def test_overrides_are_validated_like_configured_values(
    tool: str, overrides: dict[str, str], message: str
) -> None:
    with pytest.raises(TemplateError, match=message):
        with_launch_overrides(template(tool), **overrides)


def test_adapter_overrides_use_its_arguments_and_refuse_what_it_cannot_set() -> None:
    adapted = replace(template("custom"), adapter={"model_args": ["--use", "{model}"]})

    assert with_launch_overrides(adapted, model="m2").launch_args() == ("--use", "m2")
    with pytest.raises(TemplateError, match="adapter has no effort_args"):
        with_launch_overrides(adapted, effort="low")


def test_overrides_refuse_an_adapter_whose_tool_args_could_set_the_same_value() -> None:
    adapted = replace(
        template("custom", ("-c", 'sandbox_mode="read-only"')),
        adapter={"model_args": ["-m{model}"]},
    )

    with pytest.raises(TemplateError, match="adapter template with tool_args"):
        with_launch_overrides(adapted, model="m2")
    assert with_launch_overrides(adapted).launch_args() == (
        "-mm1",
        "-c",
        'sandbox_mode="read-only"',
    )


def test_a_mention_of_a_flag_in_another_value_does_not_count_as_setting_it() -> None:
    claude = template("claude", ("--append-system-prompt", "Explain --effort usage"))
    codex = template("codex", ("-c", 'instructions="model_reasoning_effort=max"'))

    assert "--effort" in claude.launch_args()
    assert 'model_reasoning_effort="high"' in codex.launch_args()


def test_prompt_is_the_charter_a_blank_line_then_the_task(tmp_path: Path) -> None:
    run = direct_run(template("codex"), "Review branch feature/x.", tmp_path)

    assert run.prompt == "Review the change.\n\nReview branch feature/x."


def test_tool_defaults_to_the_template_and_tool_overrides_it(checkout: Path) -> None:
    roles = checkout / ".agent-mail" / "roles"
    roles.mkdir(parents=True)
    (roles / "qa.yaml").write_text("tool: claude\n", encoding="utf-8")

    builtin = load_template(checkout, "reviewer")
    project = load_template(checkout, "qa")
    overridden = load_template(checkout, "qa", tool="codex")

    assert builtin is not None and project is not None and overridden is not None
    assert direct_run(builtin, "t", checkout).argv[:2] == ("codex", "exec")
    assert direct_run(project, "t", checkout).argv[:2] == ("claude", "-p")
    assert direct_run(overridden, "t", checkout).argv[:2] == ("codex", "exec")


def test_environment_drops_the_callers_session_and_binds_the_project() -> None:
    inherited = {
        "AGENT_MAIL_AGENT_ID": "claude/operator",
        "AGENT_MAIL_PROJECT": "elsewhere",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "AGENT_SESSIONS_SPAWN_TOKEN": "stale",
        "KEEP_ME": "yes",
    }

    assert direct_environment(inherited, "receiver") == {
        "KEEP_ME": "yes",
        "AGENT_MAIL_PROJECT": "receiver",
    }
    assert direct_environment(inherited, None) == {"KEEP_ME": "yes"}


def test_execute_passes_the_exit_code_through_and_feeds_the_prompt(
    tmp_path: Path, bin_dir: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    stub(bin_dir, "codex", 'echo "cwd: $(pwd)"\ncat\nexit 7')
    run = direct_run(template("codex"), "the task", tmp_path)

    assert execute(run) == 7
    out = capfd.readouterr().out
    assert f"cwd: {tmp_path}" in out
    assert "Review the change.\n\nthe task" in out


def test_execute_reports_a_missing_executable(tmp_path: Path, bin_dir: Path) -> None:
    run = direct_run(template("claude"), "t", tmp_path)

    with pytest.raises(DirectRunError, match="claude is not installed"):
        execute(run)


def test_cli_dry_run_prints_the_command_and_prompt_length(
    spool: Path, checkout: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = exec_cli(
        spool, "reviewer", "--project", "receiver", "--cwd", str(checkout), "--dry-run",
        "--", "--look at main",
    )  # fmt: skip

    assert code == 0
    command, prompt = capsys.readouterr().out.splitlines()
    argv = shlex.split(command)
    assert argv[:2] == ["codex", "exec"]
    assert argv[-3:] == ["-C", str(checkout), "-"]
    template = load_template(checkout, "reviewer")
    assert template is not None
    expected = len(f"{template.prompt}\n\n--look at main")
    assert prompt == f"prompt: {expected} characters on stdin, cwd {checkout}"


def test_cli_dry_run_shows_the_overrides_once(
    spool: Path, checkout: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = exec_cli(
        spool, "reviewer", "--project", "receiver", "--cwd", str(checkout), "--dry-run",
        "--model", "m2", "--effort", "low", "--", "t",
    )  # fmt: skip

    assert code == 0
    command = capsys.readouterr().out.splitlines()[0]
    argv = shlex.split(command)
    assert argv.count("-m") == 1
    assert argv[argv.index("-m") + 1] == "m2"
    assert sum("model_reasoning_effort=" in arg for arg in argv) == 1
    assert 'model_reasoning_effort="low"' in argv


def test_cli_run_uses_the_overrides_and_writes_no_configuration(
    spool: Path,
    checkout: Path,
    bin_dir: Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    config = Configuration()
    config.write({"schema": 1})
    before = config.path.read_bytes()
    stub(bin_dir, "claude", 'echo "args: $*"')

    code = exec_cli(
        spool, "reviewer", "--tool", "claude", "--cwd", str(checkout),
        "--model", "m2", "--effort", "low", "t",
    )  # fmt: skip

    assert code == 0
    assert "args: -p --model m2 --effort low" in capfd.readouterr().out
    assert config.path.read_bytes() == before
    assert list(checkout.rglob("*")) == []


def test_cli_rejects_an_invalid_override(
    spool: Path, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = exec_cli(
        spool, "reviewer", "--project", "receiver", "--cwd", str(checkout), "--effort", "huge", "t"
    )

    assert code == 2
    assert "unsupported effort for codex" in capsys.readouterr().err


def test_cli_resolves_the_project_from_cwd_and_runs_the_tool(
    spool: Path,
    checkout: Path,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    stub(bin_dir, "claude", 'echo "args: $*"\necho "project: $AGENT_MAIL_PROJECT"\n'
         'echo "nested: ${CLAUDECODE:-no}"\ncat\nexit 3')  # fmt: skip

    code = exec_cli(spool, "reviewer", "--tool", "claude", "--cwd", str(checkout), "review", "it")

    assert code == 3
    out = capfd.readouterr().out
    assert "args: -p --model opus" in out
    assert "project: receiver" in out
    assert "nested: no" in out
    assert out.rstrip().endswith("\n\nreview it")


def test_cli_missing_tool_is_exit_1_with_a_message(
    spool: Path, checkout: Path, bin_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = exec_cli(spool, "reviewer", "--project", "receiver", "--cwd", str(checkout), "t")

    assert code == 1
    assert "agent-mail role exec: codex is not installed or not on PATH" in capsys.readouterr().err


def test_cli_rejects_a_cwd_that_is_not_a_directory(
    spool: Path, checkout: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = exec_cli(
        spool, "reviewer", "--project", "receiver", "--cwd", str(tmp_path / "absent"), "t"
    )

    assert code == 2
    assert "--cwd is not a directory" in capsys.readouterr().err


def test_cli_rejects_a_role_without_a_template(
    spool: Path, checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = exec_cli(spool, "nobody", "--project", "receiver", "--cwd", str(checkout), "t")

    assert code == 2
    assert "no template for role: nobody" in capsys.readouterr().err
