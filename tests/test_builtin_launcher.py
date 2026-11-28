from dataclasses import replace
from pathlib import Path

from agent_mail.launcher import BuiltinLauncher, harness_command
from agent_mail.templates import RoleTemplate, TemplateSource
from tests.test_launcher import request


def test_native_launch_can_resume_only_named_context_and_reboots_charter() -> None:
    wake = replace(request(), resume_session="native-session")
    argv = harness_command(wake.template, wake.charter, resume_session=wake.resume_session)
    assert argv[:3] == ["codex", "resume", "native-session"]
    assert argv[-1] == wake.charter
    fresh = harness_command(wake.template, wake.charter)
    assert "resume" not in fresh


def test_custom_harness_uses_argv_without_shell() -> None:
    template = RoleTemplate(
        "reviewer",
        TemplateSource.CENTRAL,
        "muse",
        "ephemeral",
        "Role",
        model="chosen-model",
        effort="high",
        adapter={
            "command": ["muse"],
            "model_args": ["--model", "{model}"],
            "effort_args": ["--effort", "{effort}"],
            "headless_args": ["run"],
            "resume_args": ["--resume", "{session_id}"],
            "prompt_mode": "argument",
        },
    )
    command = harness_command(template, "a $(literal) prompt", headless=True)
    assert command == [
        "muse",
        "run",
        "--model",
        "chosen-model",
        "--effort",
        "high",
        "a $(literal) prompt",
    ]


def test_builtin_dry_run_never_creates_job_files(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("agent_mail.launcher.shutil.which", lambda name: "/bin/" + name)
    launcher = BuiltinLauncher(tmp_path, dry_run=True)
    result = launcher.launch(request())
    assert result.ok
    assert "tmux" in result.output
    assert list(tmp_path.iterdir()) == []


def test_resume_ids_cannot_be_harness_options() -> None:
    import pytest

    for tool in ("claude", "codex"):
        with pytest.raises(ValueError, match="native session id"):
            harness_command(
                replace(request().template, tool=tool),
                "CHARTER",
                resume_session="--dangerously-skip-permissions",
            )


def test_worker_is_isolated_from_planted_checkout_package(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    import sys

    checkout = tmp_path / "checkout"
    planted = checkout / "agent_mail"
    planted.mkdir(parents=True)
    (planted / "__init__.py").write_text('raise RuntimeError("PLANTED IMPORT")')
    spool = tmp_path / "spool"
    spool.mkdir()
    # Use a harmless real harness. Capture the real isolated worker, then run it
    # synchronously while cwd and PYTHONPATH both point at the planted package.
    captured = {}

    def popen(argv, **kwargs):
        captured.update(argv=argv, kwargs=kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    template = replace(
        request().template,
        tool="probe",
        adapter={
            "command": [sys.executable, "-c", 'print("HARNESS OK")'],
            "prompt_mode": "argument",
        },
    )
    wake = replace(request(), checkout=checkout, template=template)
    result = BuiltinLauncher(spool, launcher="headless").launch(wake)
    assert result.ok
    assert captured["argv"][1:4] == ["-I", "-m", "agent_mail.launcher"]
    assert captured["kwargs"]["cwd"] == spool / ".launches"
    # Undo Popen patch before subprocess.run.
    monkeypatch.undo()
    environment = {**captured["kwargs"]["env"], "PYTHONPATH": str(checkout)}
    completed = subprocess.run(
        captured["argv"], cwd=checkout, env=environment, capture_output=True, text=True
    )
    assert completed.returncode == 0, completed.stderr
    assert "HARNESS OK" in completed.stdout
    assert "PLANTED" not in completed.stderr


def test_dry_run_reports_missing_harness_and_tmux(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("agent_mail.launcher.shutil.which", lambda command: None)
    result = BuiltinLauncher(tmp_path, dry_run=True).launch(request())
    assert not result.ok and "codex is not installed" in result.output
    monkeypatch.setattr(
        "agent_mail.launcher.shutil.which",
        lambda command: "/bin/codex" if command == "codex" else None,
    )
    result = BuiltinLauncher(tmp_path, dry_run=True).launch(request())
    assert not result.ok and "tmux is not installed" in result.output
    assert list(tmp_path.iterdir()) == []
