"""Local OCI-style registry: immutable tags, deterministic layers, extraction."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from deployflow.registry import LocalRegistry, registry_stats, tar_directory


def make_artifact(settings, dist: Path, tag: str, build_id: str = "build-1"):
    registry = LocalRegistry(settings)
    artifact = registry.create_image(
        dist,
        tag=tag,
        build_id=build_id,
        source_sha="a" * 40,
        source_short_sha="aaaaaaa",
        content_hash="b" * 64,
        files=sum(1 for item in dist.rglob("*") if item.is_file()),
    )
    return registry, artifact


def test_publish_resolve_and_list(settings, built_site):
    registry, artifact = make_artifact(settings, built_site.output_dir, "20260101.1-aaaaaaa")
    assert registry.resolve(artifact.tag) is None
    registry.publish(artifact)

    resolved = registry.resolve(artifact.tag)
    assert resolved is not None
    assert resolved.digest == artifact.digest
    assert resolved.layer_digest == artifact.layer_digest
    assert resolved.layer_path.exists()

    tags = registry.tags()
    assert [item["tag"] for item in tags] == [artifact.tag]
    stats = registry_stats(registry)
    assert stats["tag_count"] == 1
    assert stats["latest_tag"] == artifact.tag


def test_layers_are_deterministic(settings, built_site, tmp_path):
    payload = tar_directory(built_site.output_dir)
    assert payload == tar_directory(built_site.output_dir)

    _, first = make_artifact(settings, built_site.output_dir, "one")
    _, second = make_artifact(settings, built_site.output_dir, "two")
    assert first.layer_digest == second.layer_digest
    assert first.layer_size == second.layer_size


def test_tags_are_immutable(settings, built_site, tmp_path):
    registry, first = make_artifact(settings, built_site.output_dir, "release-1")
    registry.publish(first)

    changed = tmp_path / "changed"
    shutil.copytree(built_site.output_dir, changed)
    (changed / "index.html").write_text("different content\n", encoding="utf-8")
    _, second = make_artifact(settings, changed, "release-1")

    assert second.digest != first.digest
    with pytest.raises(ValueError, match="immutable"):
        registry.publish(second)
    assert registry.resolve("release-1").digest == first.digest


def test_extract_restores_the_site(settings, built_site, tmp_path):
    registry, artifact = make_artifact(settings, built_site.output_dir, "release-1")
    registry.publish(artifact)
    destination = tmp_path / "extracted"
    registry.extract("release-1", destination)
    assert (destination / "index.html").read_bytes() == (built_site.output_dir / "index.html").read_bytes()
    assert (destination / "resume.pdf").is_file()
    with pytest.raises(FileNotFoundError):
        registry.extract("missing", tmp_path / "nope")
