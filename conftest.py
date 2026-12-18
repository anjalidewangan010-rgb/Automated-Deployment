"""Shared fixtures for the DeployFlow test suite.

Every test gets an isolated state directory.  The project source tree is used
read-only, exactly like CI would check it out.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from deployflow.config import Settings  # noqa: E402
from deployflow.pipeline import Pipeline  # noqa: E402
from deployflow.sitegen import build_site  # noqa: E402

FIXED_SOURCE = {
    "sha": "0123456789abcdef0123456789abcdef01234567",
    "short_sha": "0123456",
    "branch": "main",
    "subject": "test: deterministic fixture build",
    "author": "DeployFlow Tests",
    "committed_at": "2026-01-01T00:00:00Z",
    "is_git": "true",
}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        project_dir=PROJECT_ROOT,
        data_dir=tmp_path / "state",
        auto_sync=False,
        poll_interval=0.2,
    )


@pytest.fixture
def built_site(settings: Settings, tmp_path: Path):
    return build_site(settings, tmp_path / "dist", source=FIXED_SOURCE, tag="test-tag")


@pytest.fixture
def pipeline(settings: Settings) -> Pipeline:
    return Pipeline(settings)


@pytest.fixture
def deployed(pipeline: Pipeline):
    """Run two successful deployments, enough to exercise rollback."""
    first = pipeline.run(trigger="test")
    assert first["status"] == "succeeded", first.get("error")
    second = pipeline.run(trigger="test")
    assert second["status"] == "succeeded", second.get("error")
    return pipeline, first, second
