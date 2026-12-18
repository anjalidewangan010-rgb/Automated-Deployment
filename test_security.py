"""Validation gates: positive project checks and negative fixtures."""

from __future__ import annotations

import shutil
from pathlib import Path

from deployflow.config import Settings
from deployflow.security import (
    scan_secrets,
    validate_dockerfile,
    validate_nginx,
    validate_pipeline_yaml,
)


def test_validation_accepts_the_real_project(settings, built_site):
    report = __import__("deployflow.security", fromlist=["run_validations"]).run_validations(
        settings, built_site.output_dir
    )
    assert report.ok
    assert [item.rule for item in report.warnings] == ["k8s.bootstrap"]


def test_dockerfile_requires_hardening(settings, tmp_path):
    hardened = tmp_path / "Dockerfile"
    shutil.copyfile(settings.dockerfile, hardened)
    assert validate_dockerfile(hardened) == []

    insecure = tmp_path / "Insecure.Dockerfile"
    insecure.write_text(
        "FROM nginx:latest\nADD https://example.com/site.tar.gz /site\nEXPOSE 80\n",
        encoding="utf-8",
    )
    rules = {finding.rule for finding in validate_dockerfile(insecure)}
    assert {
        "dockerfile.multistage",
        "dockerfile.latest",
        "dockerfile.nonroot",
        "dockerfile.port",
        "dockerfile.healthcheck",
        "dockerfile.add-remote",
        "dockerfile.artifacts",
    } <= rules


def test_nginx_requires_headers_snippet(settings, tmp_path):
    assert validate_nginx(settings.nginx_conf) == []

    bare = tmp_path / "default.conf"
    shutil.copyfile(settings.nginx_conf, bare)
    findings = validate_nginx(bare)
    assert any(finding.rule == "nginx.csp" for finding in findings)
    assert any(finding.rule == "nginx.nosniff" for finding in findings)


def test_missing_manifests_are_reported(tmp_path):
    from deployflow.security import validate_manifests

    empty = Settings(project_dir=tmp_path, data_dir=tmp_path / "state", auto_sync=False)
    findings = validate_manifests(empty)
    assert any(finding.rule == "k8s.missing" for finding in findings)


def test_pipeline_yaml_contract(settings):
    assert validate_pipeline_yaml(settings) == []


def test_secret_scanner_flags_realistic_keys_and_ignores_placeholders(tmp_path):
    project = tmp_path / "project"
    deploy = project / "deploy"
    deploy.mkdir(parents=True)
    (deploy / "leak.yaml").write_text(
        "aws_access_key_id: AKIA3FJ7Q2Z9K4M8N6P1\n"
        'password: "s3cr3t-value-123"\n'
        "note: example placeholder changeme\n",
        encoding="utf-8",
    )
    found = scan_secrets(Settings(project_dir=project, data_dir=tmp_path / "state", auto_sync=False))
    rules = {finding.rule for finding in found}
    assert "secret.aws-key" in rules
    assert "secret.generic" in rules
    assert len(found) == 2
    assert all("s3cr3t" not in str(finding) for finding in found)
