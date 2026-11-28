from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def test_installer_tells_legacy_binary_to_force_upgrade(tmp_path: Path) -> None:
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    legacy = binary_dir / "agent-mail"
    legacy.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
    legacy.chmod(0o755)
    environment = os.environ.copy()
    environment["HOME"] = str(tmp_path / "home")
    environment["PATH"] = f"{binary_dir}:{environment['PATH']}"
    script = Path(__file__).parents[1] / "skills" / "agent-mail" / "install.sh"

    result = subprocess.run(
        [str(script), "--list"],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert "installed version: legacy (no --version support)" in result.stdout
    assert "uv tool install --force" in result.stderr


def test_standalone_skill_installer_help_and_list_do_not_require_pyproject(
    tmp_path: Path,
) -> None:
    source = Path(__file__).parents[1] / "skills" / "agent-mail"
    standalone = tmp_path / "standalone" / "skills" / "agent-mail"
    standalone.mkdir(parents=True)
    shutil.copy2(source / "install.sh", standalone / "install.sh")
    shutil.copy2(source / "SKILL.md", standalone / "SKILL.md")
    environment = os.environ.copy()
    environment["HOME"] = str(tmp_path / "home")

    help_result = subprocess.run(
        [str(standalone / "install.sh"), "--help"],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )
    list_result = subprocess.run(
        [str(standalone / "install.sh"), "--list"],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert "./install.sh --list" in help_result.stdout
    assert "would install:" in list_result.stdout
    assert "pyproject.toml" not in list_result.stderr
