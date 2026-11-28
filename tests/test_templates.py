from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_mail.templates import (
    BUILTIN_TEMPLATES,
    EFFORTS,
    MODEL_NAME_RE,
    ROLE_MODELS,
    TOOLS,
    TemplateError,
    TemplateSource,
    load_template,
    template_source,
)


def roles_dir(checkout: Path) -> Path:
    path = checkout / ".agent-mail" / "roles"
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_project_override_wins(tmp_path: Path) -> None:
    (roles_dir(tmp_path) / "reviewer.yaml").write_text("tool: claude\n", encoding="utf-8")

    assert template_source(tmp_path, "reviewer") is TemplateSource.PROJECT


def test_builtin_roles_need_no_project_file(tmp_path: Path) -> None:
    for role in ("reviewer", "brainstormer", "qa", "product-owner", "domain-expert"):
        assert template_source(tmp_path, role) is TemplateSource.BUILTIN


def test_untemplated_roles_are_opt_in(tmp_path: Path) -> None:
    assert template_source(tmp_path, "reveiwer") is None

    (roles_dir(tmp_path) / "default.yaml").write_text("lifecycle: ephemeral\n", encoding="utf-8")

    assert template_source(tmp_path, "reveiwer") is TemplateSource.DEFAULT


def test_missing_checkout_is_a_configuration_error_for_known_roles(tmp_path: Path) -> None:
    assert template_source(None, "reviewer") is TemplateSource.MISSING_CHECKOUT
    assert template_source(tmp_path / "gone", "reviewer") is TemplateSource.MISSING_CHECKOUT
    assert template_source(None, "reveiwer") is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unreadable_roles_directory_is_a_configuration_error(tmp_path: Path) -> None:
    roles_dir(tmp_path)
    agent_mail = tmp_path / ".agent-mail"
    agent_mail.chmod(0)
    try:
        assert template_source(tmp_path, "reviewer") is TemplateSource.MISSING_CHECKOUT
        assert template_source(tmp_path, "reveiwer") is TemplateSource.MISSING_CHECKOUT
    finally:
        agent_mail.chmod(0o755)


def write_role(checkout: Path, role: str, text: str) -> None:
    (roles_dir(checkout) / f"{role}.yaml").write_text(text, encoding="utf-8")


def test_builtin_template_resolves_with_defaults(tmp_path: Path) -> None:
    template = load_template(tmp_path, "reviewer")

    assert template is not None
    assert (template.tool, template.lifecycle, template.source) == (
        "codex",
        "ephemeral",
        TemplateSource.BUILTIN,
    )
    assert "Review" in template.prompt


def test_project_override_merges_field_by_field(tmp_path: Path) -> None:
    write_role(tmp_path, "reviewer", "lifecycle: grace\n")

    template = load_template(tmp_path, "reviewer")

    assert template is not None
    assert (template.tool, template.lifecycle, template.source) == (
        "codex",
        "grace",
        TemplateSource.PROJECT,
    )


def test_tool_args_pass_through_in_order(tmp_path: Path) -> None:
    write_role(tmp_path, "reviewer", "tool_args: [-s, workspace-write]\n")

    template = load_template(tmp_path, "reviewer")

    assert template is not None
    assert template.tool_args == ("-s", "workspace-write")
    builtin = load_template(tmp_path, "qa")
    assert builtin is not None and builtin.tool_args == ()


def test_every_role_and_tool_has_a_valid_model_and_effort() -> None:
    for role, models in ROLE_MODELS.items():
        assert role in BUILTIN_TEMPLATES
        assert set(models) == set(TOOLS), role
        for tool, (model, effort) in models.items():
            assert MODEL_NAME_RE.fullmatch(model), (role, tool)
            assert effort in EFFORTS[tool], (role, tool)


def test_builtin_role_gets_its_model_and_effort(tmp_path: Path) -> None:
    template = load_template(tmp_path, "reviewer")

    assert template is not None
    assert (template.model, template.effort) == ("gpt-6-astra", "high")
    assert template.launch_args() == (
        "-m",
        "gpt-6-astra",
        "-c",
        'model_reasoning_effort="high"',
        "-c",
        "sandbox_workspace_write.network_access=true",
    )


def test_reviewer_prompt_posts_to_the_pull_request(tmp_path: Path) -> None:
    template = load_template(tmp_path, "reviewer")

    assert template is not None
    for phrase in ("pull request", "merge request", "event COMMENT", "never approve"):
        assert phrase in template.prompt


def test_only_codex_gets_the_builtin_config(tmp_path: Path) -> None:
    write_role(tmp_path, "reviewer", "tool: claude\n")

    reviewer = load_template(tmp_path, "reviewer")
    qa = load_template(tmp_path, "qa")

    assert reviewer is not None and reviewer.codex_config == ()
    assert qa is not None and qa.codex_config == ()


def test_config_key_in_tool_args_wins(tmp_path: Path) -> None:
    write_role(
        tmp_path, "reviewer", "tool_args: [-c, sandbox_workspace_write.network_access=false]\n"
    )

    template = load_template(tmp_path, "reviewer")

    assert template is not None
    assert template.launch_args() == (
        "-m",
        "gpt-6-astra",
        "-c",
        'model_reasoning_effort="high"',
        "-c",
        "sandbox_workspace_write.network_access=false",
    )


def test_switching_tool_switches_the_model(tmp_path: Path) -> None:
    write_role(tmp_path, "reviewer", "tool: claude\ntool_args: [--verbose]\n")

    template = load_template(tmp_path, "reviewer")

    assert template is not None
    assert template.launch_args() == ("--model", "opus", "--effort", "xhigh", "--verbose")


def test_untemplated_role_uses_the_default_model(tmp_path: Path) -> None:
    write_role(tmp_path, "migrator", "tool: claude\nprompt: Migrate.\n")

    template = load_template(tmp_path, "migrator")

    assert template is not None
    assert (template.model, template.effort) == ("opus", "high")


def test_project_sets_or_clears_model_and_effort(tmp_path: Path) -> None:
    write_role(tmp_path, "qa", "model: gpt-6-luna\neffort: ultra\n")
    write_role(tmp_path, "reviewer", "model: ''\neffort: ''\n")

    qa = load_template(tmp_path, "qa")
    reviewer = load_template(tmp_path, "reviewer")

    assert qa is not None and (qa.model, qa.effort) == ("gpt-6-luna", "ultra")
    # Empty leaves the choice to the client's own configuration.
    assert reviewer is not None
    assert reviewer.launch_args() == ("-c", "sandbox_workspace_write.network_access=true")


def test_model_or_effort_in_tool_args_wins(tmp_path: Path) -> None:
    # codex refuses a repeated -m, so the template's own flag must be left out.
    write_role(tmp_path, "reviewer", "tool_args: [-m, o9, -c, 'model_reasoning_effort=low']\n")
    write_role(tmp_path, "qa", "tool: claude\ntool_args: [--model=haiku]\n")

    reviewer = load_template(tmp_path, "reviewer")
    qa = load_template(tmp_path, "qa")

    assert reviewer is not None
    assert reviewer.launch_args() == (
        "-c",
        "sandbox_workspace_write.network_access=true",
        "-m",
        "o9",
        "-c",
        "model_reasoning_effort=low",
    )
    assert qa is not None
    assert qa.launch_args() == ("--effort", "medium", "--model=haiku")


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("tool: claude\neffort: ultra\n", "effort for claude"),
        ("effort: hi\n", "effort for codex"),
        ("model: --dangerously-skip\n", "not a valid model name"),
        ("model: gpt 6\n", "not a valid model name"),
    ],
)
def test_invalid_model_or_effort_is_a_template_error(
    tmp_path: Path, text: str, reason: str
) -> None:
    write_role(tmp_path, "reviewer", text)

    with pytest.raises(TemplateError, match=reason):
        load_template(tmp_path, "reviewer")


def test_prompt_file_is_read_from_the_checkout(tmp_path: Path) -> None:
    (tmp_path / "charter.md").write_text("Check the migrations.\n", encoding="utf-8")
    write_role(tmp_path, "migrator", "tool: claude\nprompt_file: charter.md\n")
    write_role(tmp_path, "default", "lifecycle: ephemeral\n")

    template = load_template(tmp_path, "migrator")

    assert template is not None
    assert template.prompt == "Check the migrations."
    assert template.tool == "claude"


def test_untemplated_role_uses_the_project_default_when_opted_in(tmp_path: Path) -> None:
    assert load_template(tmp_path, "migrator") is None

    write_role(tmp_path, "default", "prompt: Do what the message asks.\n")

    template = load_template(tmp_path, "migrator")
    assert template is not None
    assert (template.source, template.prompt) == (
        TemplateSource.DEFAULT,
        "Do what the message asks.",
    )


@pytest.mark.parametrize(
    "text",
    [
        "lifecycle: forever\n",
        "tool: ''\n",
        "tool: gemini\n",
        "tool_args: -s workspace-write\n",
        "tool_args: [1]\n",
        "prompt: a\nprompt_file: b.md\n",
        "prompt_file: ../outside.md\n",
        "prompt_file: missing.md\n",
        "- not a mapping\n",
        "prompt: [1, 2]\n",
        "1: x\n",
        "null: x\n",
        "1: x\nfoo: y\n",
        'prompt_file: "a\\0b"\n',
        "prompt: " + "[" * 5000 + "]" * 5000 + "\n",
        "prompt: [unclosed\n",
    ],
)
def test_malformed_overrides_are_configuration_errors(tmp_path: Path, text: str) -> None:
    write_role(tmp_path, "reviewer", text)

    with pytest.raises(TemplateError) as raised:
        load_template(tmp_path, "reviewer")
    assert "\n" not in str(raised.value)


def test_unknown_override_fields_are_ignored_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    text = "tool: claude\neffort: low\nfuture: {options: [private-value, true]}\n"
    write_role(tmp_path, "reviewer", text)
    template = load_template(tmp_path, "reviewer")
    assert template is not None and template.tool == "claude" and template.effort == "low"
    assert "future" in caplog.text and "private-value" not in caplog.text
    assert (roles_dir(tmp_path) / "reviewer.yaml").read_text() == text


def test_undecodable_role_and_prompt_files_are_configuration_errors(tmp_path: Path) -> None:
    (roles_dir(tmp_path) / "reviewer.yaml").write_bytes("prompt: caf\xe9\n".encode("latin-1"))
    (tmp_path / "p.md").write_bytes("caf\xe9".encode("latin-1"))
    (roles_dir(tmp_path) / "qa.yaml").write_bytes(b"prompt_file: p.md\n")

    for role in ("reviewer", "qa"):
        with pytest.raises(TemplateError):
            load_template(tmp_path, role)


def test_prompt_file_must_be_a_regular_file(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe.md")
    (tmp_path / "dir.md").mkdir()

    for name in ("pipe.md", "dir.md"):
        write_role(tmp_path, "reviewer", f"prompt_file: {name}\n")
        with pytest.raises(TemplateError):
            load_template(tmp_path, "reviewer")


def test_oversized_prompt_file_is_a_configuration_error(tmp_path: Path) -> None:
    (tmp_path / "huge.md").write_text("x" * (64 * 1024 + 1), encoding="utf-8")
    (tmp_path / "fits.md").write_text("x" * (64 * 1024), encoding="utf-8")

    write_role(tmp_path, "reviewer", "prompt_file: huge.md\n")
    with pytest.raises(TemplateError, match="64 KiB"):
        load_template(tmp_path, "reviewer")

    write_role(tmp_path, "reviewer", "prompt_file: fits.md\n")
    template = load_template(tmp_path, "reviewer")
    assert template is not None and len(template.prompt) == 64 * 1024


def test_missing_checkout_and_bad_names_are_configuration_errors(tmp_path: Path) -> None:
    with pytest.raises(TemplateError, match="checkout"):
        load_template(None, "reviewer")
    with pytest.raises(TemplateError, match="role name"):
        load_template(tmp_path, "../reviewer")
    with pytest.raises(TemplateError, match="role name"):
        load_template(tmp_path, "r" * 65)
