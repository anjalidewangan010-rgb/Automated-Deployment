"""Manifest repository: bootstrap, promotion commits and rollback."""

from __future__ import annotations

from pathlib import Path

import pytest

from deployflow.config import Settings
from deployflow.manifest_repo import ManifestRepo


def test_bootstrap_creates_git_history(settings):
    repo = ManifestRepo(settings)
    root = repo.ensure()
    assert (root / ".git").is_dir()
    assert repo.head_sha()
    assert repo.deployment_file.is_file()
    # Bootstrap copies every manifest from deploy/k8s.
    expected = {path.name for path in settings.k8s_dir.glob("*.yaml")}
    actual = {path.name for path in repo.app_path.glob("*.yaml")}
    assert expected == actual
    assert repo.current_tag() == "bootstrap"


def test_promotion_is_a_commit_and_rejects_latest(settings):
    repo = ManifestRepo(settings)
    repo.ensure()
    before = repo.head_sha()

    promotion = repo.promote_image("20260101.1-aaaaaaa", source_sha="a" * 40, build_id="20260101.1")
    assert promotion["changed"] is True
    assert promotion["commit"] != before
    assert repo.current_tag() == "20260101.1-aaaaaaa"
    assert "bump portfolio image" in promotion["message"]

    again = repo.promote_image("20260101.1-aaaaaaa", source_sha="a" * 40, build_id="20260101.1")
    assert again["changed"] is False
    assert again["commit"] == promotion["commit"]

    with pytest.raises(ValueError, match="latest"):
        repo.promote_image("latest", source_sha="a" * 40, build_id="x")


def test_previous_revision_and_rollback(settings):
    repo = ManifestRepo(settings)
    repo.ensure()
    first = repo.promote_image("20260101.1-aaaaaaa", source_sha="a" * 40, build_id="1")
    repo.promote_image("20260101.2-bbbbbbb", source_sha="b" * 40, build_id="2")

    assert repo.previous_image_revision() == first["commit"]
    result = repo.rollback()
    assert result["tag"] == "20260101.1-aaaaaaa"
    assert result["restored_from"] == first["commit"]
    assert result["commit"] != first["commit"]
    assert repo.current_tag() == "20260101.1-aaaaaaa"
    assert len(repo.revisions()) >= 4


def test_rollback_unknown_revision_is_rejected(settings):
    repo = ManifestRepo(settings)
    repo.ensure()
    with pytest.raises(ValueError, match="Unknown manifest revision"):
        repo.rollback("deadbeef")


def test_custom_manifest_path_round_trips(tmp_path):
    settings = Settings(
        project_dir=Path(__file__).resolve().parents[1],
        data_dir=tmp_path / "state",
        manifest_path="environments/prod/portfolio",
        auto_sync=False,
    )
    repo = ManifestRepo(settings)
    repo.ensure()
    assert repo.deployment_file == settings.manifest_repo_dir / "environments/prod/portfolio/deployment.yaml"
    first = repo.promote_image("20260101.1-aaaaaaa", source_sha="a" * 40, build_id="1")
    repo.promote_image("20260101.2-bbbbbbb", source_sha="b" * 40, build_id="2")
    result = repo.rollback()
    assert result["restored_from"] == first["commit"]
    assert repo.current_tag() == "20260101.1-aaaaaaa"
