"""Jinja2 static-site generator with content-hashed assets and a PDF résumé."""

from __future__ import annotations

import fnmatch
import hashlib
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from .config import Settings, require_project
from .pdfwriter import build_resume_pdf
from .utils import (
    directory_size,
    git_info,
    iter_files,
    read_yaml,
    utc_iso,
    write_text,
)

REQUIRED_SECTIONS = {
    "about": "about",
    "projects": "projects",
    "skills": "skills",
    "experience": "experience",
    "contact": "contact",
}


@dataclass(slots=True)
class BuildResult:
    output_dir: Path
    files: int
    bytes: int
    duration_ms: float
    content_hash: str
    asset_map: dict[str, str] = field(default_factory=dict)
    source: dict[str, str] = field(default_factory=dict)
    built_at: str = ""
    tag: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_dir": str(self.output_dir),
            "files": self.files,
            "bytes": self.bytes,
            "duration_ms": round(self.duration_ms, 2),
            "content_hash": self.content_hash,
            "assets": len(self.asset_map),
            "source": self.source,
            "built_at": self.built_at,
            "tag": self.tag,
        }


def load_profile(settings: Settings) -> dict[str, Any]:
    profile = read_yaml(settings.profile_file)
    if not isinstance(profile, dict):
        raise ValueError(f"Portfolio profile is missing or invalid: {settings.profile_file}")
    missing = [key for key in ("meta", "person", "about", "skills", "projects", "experience", "contact") if key not in profile]
    if missing:
        raise ValueError(f"Portfolio profile is missing required keys: {', '.join(missing)}")
    return profile


def _asset_digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()[:10]


def fingerprint_assets(static_dir: Path, output_dir: Path) -> dict[str, str]:
    """Copy static assets under a content-hashed filename.

    Returns a map of ``css/style.css`` -> ``/assets/css/style.<hash>.css``.
    """
    if not static_dir.exists():
        return {}
    mapping: dict[str, str] = {}
    for source in iter_files(static_dir):
        relative = source.relative_to(static_dir)
        payload = source.read_bytes()
        digest = _asset_digest(payload)
        candidates = [relative.parent / f"{relative.stem}.{digest}{relative.suffix}"]
        if source.suffix == "":
            candidates = [relative.parent / f"{relative.name}.{digest}"]
        target_relative = candidates[0]
        target = output_dir / "assets" / target_relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        mapping[relative.as_posix()] = "/assets/" + target_relative.as_posix()
    return mapping


def _content_hash(output_dir: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(output_dir.rglob("*")):
        if not path.is_file():
            continue
        digest.update(path.relative_to(output_dir).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _write_redirect(path: Path, target: str, title: str) -> None:
    write_text(
        path,
        (
            "<!DOCTYPE html>\n"
            '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
            f"<title>{title}</title>\n"
            f'<meta http-equiv="refresh" content="0; url={target}">\n'
            f'<link rel="canonical" href="{target}">\n'
            "</head>\n<body>\n"
            f'<p>This page moved to <a href="{target}">{target}</a>.</p>\n'
            "</body>\n</html>\n"
        ),
    )


def build_site(
    settings: Settings,
    output_dir: Path | None = None,
    *,
    source: dict[str, str] | None = None,
    tag: str = "",
) -> BuildResult:
    started = time.perf_counter()
    require_project(settings)
    profile = load_profile(settings)
    output = Path(output_dir) if output_dir else settings.dist_dir

    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True, exist_ok=True)

    source_info = dict(source or git_info(settings.project_dir))
    built_at = utc_iso()
    build = {
        "sha": source_info.get("sha", "local"),
        "short_sha": source_info.get("short_sha", "local"),
        "branch": source_info.get("branch", "local"),
        "time": built_at,
        "tag": tag,
        "year": str(datetime.now(timezone.utc).year),
    }

    asset_map = fingerprint_assets(settings.static_dir, output)

    def asset(path: str) -> str:
        try:
            return asset_map[path]
        except KeyError as exc:
            raise KeyError(f"Unknown static asset: {path}") from exc

    environment = Environment(
        loader=FileSystemLoader(str(settings.template_dir)),
        autoescape=select_autoescape(("html", "xml")),
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=StrictUndefined,
    )

    context: dict[str, Any] = {
        **profile,
        "profile": profile,
        "meta": profile["meta"],
        "person": profile["person"],
        "about": profile["about"],
        "skills": profile["skills"],
        "projects": profile["projects"],
        "experience": profile["experience"],
        "education": profile["education"],
        "certifications": profile.get("certifications", []),
        "contact": profile["contact"],
        "stats": profile.get("stats", []),
        "build": build,
        "year": build["year"],
        "asset": asset,
    }

    index = environment.get_template("index.html.j2").render(context)
    not_found = environment.get_template("404.html.j2").render(context)
    write_text(output / "index.html", index)
    write_text(output / "404.html", not_found)

    resume = build_resume_pdf(profile, build)
    (output / "resume.pdf").write_bytes(resume)

    _write_redirect(output / "projects" / "index.html", "/#projects", "Projects")
    _write_redirect(output / "resume" / "index.html", "/resume.pdf", "Résumé")

    write_text(output / "robots.txt", "User-agent: *\nAllow: /\n")
    # Hash the rendered output once, excluding build-info.json itself (it cannot
    # contain its own digest). The same value is written into the metadata file
    # and returned to the pipeline, so callers can verify provenance.
    content_hash = _content_hash(output)
    write_text(
        output / "build-info.json",
        (
            "{\n"
            f'  "commit": "{build["sha"]}",\n'
            f'  "short_commit": "{build["short_sha"]}",\n'
            f'  "built_at": "{built_at}",\n'
            f'  "tag": "{tag}",\n'
            f'  "content_hash": "sha256:{content_hash}"\n'
            "}\n"
        ),
    )

    # Defensive checks that guarantee the contract the pipeline validates.
    rendered = index.lower()
    for section_id in REQUIRED_SECTIONS.values():
        if f'id="{section_id}"' not in rendered:
            raise ValueError(f"Generated page is missing required section #{section_id}")
    for marker in ("about", "projects", "skills", "experience", "contact"):
        if marker not in profile:
            raise ValueError(f"Profile is missing section data: {marker}")

    duration = (time.perf_counter() - started) * 1000
    files = sum(1 for item in output.rglob("*") if item.is_file())
    total_bytes = directory_size(output)
    result = BuildResult(
        output_dir=output,
        files=files,
        bytes=total_bytes,
        duration_ms=duration,
        content_hash=content_hash,
        asset_map=asset_map,
        source=source_info,
        built_at=built_at,
        tag=tag,
    )
    return result


def changed_assets(previous: dict[str, str], current: dict[str, str]) -> list[str]:
    """Utility used by tests/docs to show which fingerprints changed."""
    return sorted(key for key in current if previous.get(key) != current[key])


def matches(path: Path, pattern: str) -> bool:
    return fnmatch.fnmatch(path.name, pattern)
