"""Static site generation and résumé contract tests."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import FIXED_SOURCE
from deployflow.pdfwriter import build_resume_pdf
from deployflow.security import run_validations, validate_site
from deployflow.sitegen import build_site, fingerprint_assets, load_profile


def test_build_emits_every_required_artifact(settings, tmp_path):
    output = tmp_path / "site"
    result = build_site(settings, output, source=FIXED_SOURCE, tag="20260101.1-0123456")

    assert result.files >= 8
    assert result.bytes > 0
    for name in ("index.html", "404.html", "resume.pdf", "robots.txt", "build-info.json"):
        assert (output / name).is_file(), name
    assert (output / "projects" / "index.html").is_file()
    assert (output / "resume" / "index.html").is_file()

    html = (output / "index.html").read_text(encoding="utf-8")
    for section in ("about", "projects", "skills", "experience", "contact"):
        assert f'id="{section}"' in html
    assert "Anjali Dewangan" in html
    assert "http://" not in html.split("<body", 1)[0]

    info = json.loads((output / "build-info.json").read_text(encoding="utf-8"))
    assert info["commit"] == FIXED_SOURCE["sha"]
    assert info["tag"] == "20260101.1-0123456"
    assert info["content_hash"] == f"sha256:{result.content_hash}"


def test_generated_site_passes_validation(settings, built_site):
    findings = validate_site(settings, built_site.output_dir)
    assert not [item for item in findings if item.severity == "error"]

    report = run_validations(settings, built_site.output_dir)
    assert report.ok, [str(item) for item in report.errors]
    # Before the first promotion the bootstrap image is the only warning.
    assert all(item.rule == "k8s.bootstrap" for item in report.warnings)


def test_assets_are_content_fingerprinted(built_site):
    assets = list((built_site.output_dir / "assets").rglob("*"))
    files = [path for path in assets if path.is_file()]
    assert files
    assert any(path.name.startswith("style.") and path.name.endswith(".css") for path in files)
    for relative, public in built_site.asset_map.items():
        assert public.startswith("/assets/")
        assert (built_site.output_dir / public.removeprefix("/")).is_file()
        digest = public.rsplit(".", 2)[-2]
        assert len(digest) == 10


def test_fingerprinting_is_deterministic(settings, tmp_path):
    first = fingerprint_assets(settings.static_dir, tmp_path / "a")
    second = fingerprint_assets(settings.static_dir, tmp_path / "b")
    assert first == second
    for relative in first:
        assert (tmp_path / "a" / first[relative].removeprefix("/")).read_bytes() == (
            tmp_path / "b" / second[relative].removeprefix("/")
        ).read_bytes()


def test_resume_pdf_is_valid_and_matches_profile(settings):
    profile = load_profile(settings)
    payload = build_resume_pdf(
        profile,
        {"sha": FIXED_SOURCE["sha"], "short_sha": "0123456", "time": "2026-01-01T00:00:00Z"},
    )
    assert payload.startswith(b"%PDF-1.4")
    assert payload.rstrip().endswith(b"%%EOF")
    assert b"Anjali Dewangan" in payload
    # A one-page A4 résumé: one /Type /Page object plus the pages root.
    assert payload.count(b"/Type /Page ") == 1


def test_pdf_escapes_literal_strings(settings):
    profile = load_profile(settings)
    profile["person"]["name"] = r"Anjali (Dewangan) \ Portfolio"
    payload = build_resume_pdf(
        profile,
        {"sha": "x", "short_sha": "x", "time": "2026-01-01T00:00:00Z"},
    )
    assert rb"Anjali \(Dewangan\) \\ Portfolio" in payload
