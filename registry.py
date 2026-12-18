"""A small OCI-inspired local image registry.

Builds are tarred deterministically, addressed by digest, and only become
visible to the cluster when ``publish`` writes the tag index.  This mirrors
the build → scan → push → resolve flow of Azure Container Registry without
requiring Docker to be running.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import shutil
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings
from .utils import directory_size, read_json, utc_iso, write_json


def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def tar_directory(root: Path) -> bytes:
    """Create a deterministic tar.gz of a directory.

    Normalised metadata makes repeated builds of identical content produce an
    identical layer digest (FR-2.5).
    """
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            arcname = path.relative_to(root).as_posix()
            info = tarfile.TarInfo(arcname)
            info.size = path.stat().st_size
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mode = 0o755 if path.suffix.lower() in {".sh"} else 0o644
            with path.open("rb") as handle:
                tar.addfile(info, handle)
    return gzip.compress(raw.getvalue(), compresslevel=9, mtime=0)


@dataclass(slots=True)
class ImageArtifact:
    tag: str
    build_id: str
    repository: str
    digest: str
    layer_digest: str
    layer_size: int
    layer_path: Path
    manifest_path: Path
    manifest: dict[str, Any] = field(default_factory=dict)
    staging_dir: Path | None = None

    @property
    def size_mb(self) -> float:
        return round(self.layer_size / (1024 * 1024), 3)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "build_id": self.build_id,
            "repository": self.repository,
            "digest": self.digest,
            "layer_digest": self.layer_digest,
            "layer_size": self.layer_size,
            "size_mb": self.size_mb,
            "created_at": self.manifest.get("created", ""),
            "source": self.manifest.get("source", {}),
            "content_hash": self.manifest.get("config", {}).get("content_hash", ""),
            "files": self.manifest.get("config", {}).get("files", 0),
        }


class LocalRegistry:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.root = settings.registry_dir
        self.repository = settings.repository
        self.manifest_dir = settings.registry_manifest_dir / "manifests"
        self.tags_file = settings.registry_manifest_dir / "tags.json"
        self.staging_dir = settings.data / "builds"
        self.manifest_dir.mkdir(parents=True, exist_ok=True)
        self.settings.registry_blob_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Build (not yet visible to the cluster)
    # ------------------------------------------------------------------
    def create_image(
        self,
        dist_dir: Path,
        *,
        tag: str,
        build_id: str,
        source_sha: str,
        source_short_sha: str,
        content_hash: str,
        files: int,
    ) -> ImageArtifact:
        if not dist_dir.exists():
            raise FileNotFoundError(f"Site output does not exist: {dist_dir}")

        layer = tar_directory(dist_dir)
        layer_digest = "sha256:" + _sha256(layer)
        layer_size = len(layer)

        staging = self.staging_dir / tag
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, exist_ok=True)
        layer_path = staging / "layer.tar.gz"
        layer_path.write_bytes(layer)

        manifest: dict[str, Any] = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "artifactType": "application/vnd.deployflow.site.v1",
            "name": self.repository,
            "tag": tag,
            "created": utc_iso(),
            "source": {
                "commit": source_sha,
                "short_commit": source_short_sha,
                "build_id": build_id,
            },
            "config": {
                "content_hash": content_hash,
                "bytes": directory_size(dist_dir),
                "files": files,
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_digest,
                    "size": layer_size,
                }
            ],
        }
        manifest_bytes = _canonical(manifest)
        digest = "sha256:" + _sha256(manifest_bytes)
        manifest_path = staging / "manifest.json"
        manifest_path.write_bytes(manifest_bytes)

        return ImageArtifact(
            tag=tag,
            build_id=build_id,
            repository=self.repository,
            digest=digest,
            layer_digest=layer_digest,
            layer_size=layer_size,
            layer_path=layer_path,
            manifest_path=manifest_path,
            manifest=manifest,
            staging_dir=staging,
        )

    # ------------------------------------------------------------------
    # Push / resolve
    # ------------------------------------------------------------------
    def publish(self, artifact: ImageArtifact) -> ImageArtifact:
        tags = self._tags()
        existing = tags.get(artifact.tag)
        if existing and existing != artifact.digest:
            raise ValueError(
                f"Tag {artifact.tag} already resolves to {existing}; immutable tags may not be overwritten"
            )

        blob_name = artifact.layer_digest.replace("sha256:", "")
        blob_path = self.settings.registry_blob_dir / blob_name
        if not blob_path.exists():
            shutil.copyfile(artifact.layer_path, blob_path)

        manifest_name = artifact.digest.replace("sha256:", "") + ".json"
        manifest_target = self.manifest_dir / manifest_name
        manifest_target.write_bytes(artifact.manifest_path.read_bytes())

        tags[artifact.tag] = artifact.digest
        self._write_tags(tags)
        return artifact

    def resolve(self, tag: str) -> ImageArtifact | None:
        tags = self._tags()
        digest = tags.get(tag)
        if not digest:
            return None
        manifest_path = self.manifest_dir / (digest.replace("sha256:", "") + ".json")
        if not manifest_path.exists():
            return None
        manifest = read_json(manifest_path)
        if not isinstance(manifest, dict):
            return None
        layers = manifest.get("layers", [])
        layer_digest = layers[0]["digest"] if layers else ""
        layer_size = int(layers[0].get("size", 0)) if layers else 0
        blob_name = layer_digest.replace("sha256:", "")
        layer_path = self.settings.registry_blob_dir / blob_name
        return ImageArtifact(
            tag=tag,
            build_id=manifest.get("source", {}).get("build_id", ""),
            repository=manifest.get("name", self.repository),
            digest=digest,
            layer_digest=layer_digest,
            layer_size=layer_size,
            layer_path=layer_path,
            manifest_path=manifest_path,
            manifest=manifest,
        )

    def tags(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for tag, digest in self._tags().items():
            artifact = self.resolve(tag)
            if artifact is None:
                continue
            entry = artifact.to_dict()
            entry["digest"] = digest
            result.append(entry)
        return sorted(result, key=lambda item: item.get("created_at", ""), reverse=True)

    def latest(self) -> dict[str, Any] | None:
        tags = self.tags()
        return tags[0] if tags else None

    def exists(self, tag: str) -> bool:
        return self.resolve(tag) is not None

    def total_size(self) -> int:
        return directory_size(self.root)

    def extract(self, tag: str, destination: Path) -> Path:
        artifact = self.resolve(tag)
        if artifact is None:
            raise FileNotFoundError(f"Image tag not found in local registry: {tag}")
        if not artifact.layer_path.exists():
            raise FileNotFoundError(f"Image layer blob is missing: {artifact.layer_path}")
        if destination.exists():
            shutil.rmtree(destination)
        destination.mkdir(parents=True, exist_ok=True)
        with tarfile.open(artifact.layer_path, mode="r:gz") as tar:
            members = []
            for member in tar.getmembers():
                target = (destination / member.name).resolve()
                if not str(target).startswith(str(destination.resolve())):
                    raise ValueError(f"Unsafe path in image layer: {member.name}")
                members.append(member)
            try:
                tar.extractall(destination, members=members, filter="data")
            except TypeError:  # pragma: no cover - older Python
                tar.extractall(destination, members=members)
        return destination

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _tags(self) -> dict[str, str]:
        data = read_json(self.tags_file, default={})
        return data if isinstance(data, dict) else {}

    def _write_tags(self, tags: dict[str, str]) -> None:
        write_json(self.tags_file, tags)

    def reference(self, tag: str) -> str:
        return f"{self.settings.image_repository}:{tag}"


@dataclass(slots=True)
class RegistryStats:
    repository: str
    tag_count: int
    total_bytes: int
    latest_tag: str | None
    latest_digest: str | None


def registry_stats(registry: LocalRegistry) -> dict[str, Any]:
    tags = registry.tags()
    latest = tags[0] if tags else None
    return {
        "repository": registry.repository,
        "registry": registry.settings.registry_name,
        "tag_count": len(tags),
        "total_bytes": registry.total_size(),
        "latest_tag": latest.get("tag") if latest else None,
        "latest_digest": latest.get("digest") if latest else None,
    }


def timed(func, *args, **kwargs):
    """Small helper for stage logs."""
    started = time.perf_counter()
    result = func(*args, **kwargs)
    return result, (time.perf_counter() - started) * 1000
