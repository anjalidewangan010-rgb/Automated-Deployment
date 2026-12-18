"""CLI smoke tests: JSON output, build artifacts and clean failures."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def run_cli(*args: str, cwd: Path = PROJECT_ROOT) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-m", "deployflow", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


def test_build_command_emits_json(tmp_path):
    home = tmp_path / "state"
    result = run_cli("build", "--project", str(PROJECT_ROOT), "--home", str(home), "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["files"] >= 8
    assert payload["content_hash"]
    assert (home / "dist" / "index.html").is_file()
    assert Path(payload["output_dir"]) == home / "dist"


def test_status_command_on_empty_state(tmp_path):
    home = tmp_path / "state"
    result = run_cli("status", "--project", str(PROJECT_ROOT), "--home", str(home), "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["application"]["sync_status"] == "OutOfSync"
    assert payload["application"]["health_status"] == "Missing"
    assert payload["registry"]["tag_count"] == 0


def test_wrong_project_fails_clearly(tmp_path):
    result = run_cli("validate", "--project", str(tmp_path), "--home", str(tmp_path / "state"), "--json")
    assert result.returncode != 0
    assert "DeployFlow content is missing" in result.stdout + result.stderr
