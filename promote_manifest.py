#!/usr/bin/env python3
"""Promote an immutable image tag into the GitOps manifest repository.

Used by the Azure Pipelines "Promote" stage after Trivy has approved an image.
The script edits only the image field, preserves the existing YAML layout and
creates a bot-authored commit. Rollback in production is a revert of this
commit.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

BOT_NAME = "DeployFlow Bot"
BOT_EMAIL = "bot@deployflow.local"


def run(args: list[str], *, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    process = subprocess.run(args, cwd=str(cwd), text=True, capture_output=True, check=False)
    if check and process.returncode != 0:
        raise SystemExit((process.stderr or process.stdout or "command failed").strip())
    return process


def promote(
    manifest_dir: Path,
    *,
    registry: str,
    repository: str,
    tag: str,
    source_sha: str,
    build_id: str,
    dry_run: bool = False,
) -> bool:
    deployment = manifest_dir / "deployment.yaml"
    if not deployment.exists():
        raise SystemExit(f"deployment.yaml not found in {manifest_dir}")
    if tag == "latest" or not tag:
        raise SystemExit("Refusing to promote a mutable or empty tag")

    image = f"{registry}/{repository}:{tag}"
    text = deployment.read_text(encoding="utf-8")
    pattern = re.compile(r"(?m)^(?P<prefix>\s*image:\s*)(?P<image>\S+)(?P<suffix>.*)$")
    match = pattern.search(text)
    if not match:
        raise SystemExit("No image field found in deployment.yaml")
    if match.group("image") == image:
        print(f"Manifest already references {image}; nothing to promote.")
        return False
    if dry_run:
        print(f"Would update {match.group('image')} -> {image}")
        return True

    deployment.write_text(
        text[: match.start("image")] + image + text[match.end("image") :],
        encoding="utf-8",
        newline="\n",
    )
    run(["git", "config", "user.name", BOT_NAME], cwd=manifest_dir)
    run(["git", "config", "user.email", BOT_EMAIL], cwd=manifest_dir)
    run(["git", "config", "commit.gpgsign", "false"], cwd=manifest_dir)
    run(["git", "add", "deployment.yaml"], cwd=manifest_dir)
    message = (
        f"ci: bump portfolio image to {tag}\n\n"
        f"source-commit: {source_sha}\n"
        f"build-id: {build_id}\n"
        f"promoted-by: {BOT_NAME} <{BOT_EMAIL}>"
    )
    run(["git", "commit", "-m", message], cwd=manifest_dir)
    print(f"Promoted {image} in {manifest_dir}")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest-dir", required=True, type=Path, help="Path to apps/portfolio")
    parser.add_argument("--registry", default="registry.deployflow.local")
    parser.add_argument("--repository", default="portfolio")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--source-sha", default="")
    parser.add_argument("--build-id", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    promote(
        args.manifest_dir.resolve(),
        registry=args.registry,
        repository=args.repository,
        tag=args.tag,
        source_sha=args.source_sha,
        build_id=args.build_id,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
