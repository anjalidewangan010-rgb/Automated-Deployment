"""The manifest repository: a real Git repo holding desired cluster state.

Image promotion is a commit, rollback is a revert.  There is no imperative
kubectl path in the local simulation, just as there is none in the SRS.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from .config import Settings
from .utils import git_output, image_tag, read_yaml_all, run_command, write_text

BOT_NAME = "DeployFlow Bot"
BOT_EMAIL = "bot@deployflow.local"


class ManifestRepo:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.root = settings.manifest_repo_dir
        self.app_path = self.root / settings.manifest_path
        self.deployment_file = self.app_path / "deployment.yaml"
        self.deployment_relpath = (
            Path(settings.manifest_path) / "deployment.yaml"
        ).as_posix()
        self.app_relpath = Path(settings.manifest_path).as_posix()

    # ------------------------------------------------------------------
    # Bootstrap
    # ------------------------------------------------------------------
    def ensure(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        if not (self.root / ".git").exists():
            self._bootstrap()
        return self.root

    def _bootstrap(self) -> None:
        if self.app_path.exists():
            shutil.rmtree(self.app_path)
        self.app_path.mkdir(parents=True, exist_ok=True)

        source = self.settings.k8s_dir
        if not source.exists():
            raise FileNotFoundError(f"Kubernetes manifests not found: {source}")
        for manifest in sorted(source.glob("*.yaml")):
            target = self.app_path / manifest.name
            target.write_bytes(manifest.read_bytes())

        write_text(
            self.root / "README.md",
            (
                "# Portfolio desired state\n\n"
                "This repository is the single source of truth for the portfolio\n"
                "workload running in the `portfolio` namespace. ArgoCD (or the\n"
                "DeployFlow reconciler in local mode) continuously converges the\n"
                "cluster towards these files.\n\n"
                "The image tag is updated only by the CI pipeline. Rollback is a\n"
                "Git revert; do not edit the cluster directly.\n"
            ),
        )
        write_text(
            self.root / ".gitignore",
            ".DS_Store\n*.tmp\n",
        )

        run_command(["git", "init", "-b", "main"], cwd=self.root)
        self._configure_identity()
        run_command(["git", "add", "-A"], cwd=self.root)
        self._commit("chore: bootstrap portfolio desired state")

    def _configure_identity(self) -> None:
        run_command(["git", "config", "user.name", BOT_NAME], cwd=self.root)
        run_command(["git", "config", "user.email", BOT_EMAIL], cwd=self.root)
        run_command(["git", "config", "commit.gpgsign", "false"], cwd=self.root)

    def _commit(self, message: str) -> bool:
        staged = run_command(["git", "diff", "--cached", "--quiet"], cwd=self.root, check=False)
        if staged.returncode == 0:
            return False
        run_command(["git", "commit", "-m", message], cwd=self.root)
        return True

    # ------------------------------------------------------------------
    # Reading desired state
    # ------------------------------------------------------------------
    def head_sha(self) -> str:
        return git_output(self.root, "rev-parse", "HEAD")

    def short_sha(self) -> str:
        return git_output(self.root, "rev-parse", "--short", "HEAD")

    def manifests(self) -> list[dict[str, Any]]:
        self.ensure()
        documents: list[dict[str, Any]] = []
        for path in sorted(self.app_path.glob("*.yaml")):
            documents.extend(read_yaml_all(path))
        return documents

    def deployment(self) -> dict[str, Any]:
        for manifest in self.manifests():
            if manifest.get("kind") == "Deployment":
                return manifest
        raise ValueError("Manifest repository does not contain a Deployment")

    def current_image(self) -> str:
        deployment = self.deployment()
        containers = deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
        if not containers:
            raise ValueError("Deployment has no containers")
        return str(containers[0].get("image", ""))

    def current_tag(self) -> str:
        return image_tag(self.current_image())

    def desired_replicas(self) -> int:
        return int(self.deployment().get("spec", {}).get("replicas", 1))

    def image_reference(self, tag: str) -> str:
        return f"{self.settings.image_repository}:{tag}"

    # ------------------------------------------------------------------
    # Promotion and rollback
    # ------------------------------------------------------------------
    def promote_image(self, tag: str, *, source_sha: str, build_id: str) -> dict[str, Any]:
        self.ensure()
        if tag == "latest":
            raise ValueError("Refusing to promote the mutable 'latest' tag")
        image = self.image_reference(tag)
        path = self.deployment_file
        text = path.read_text(encoding="utf-8")
        previous_image = self.current_image()
        pattern = re.compile(r"(?m)^(?P<prefix>\s*image:\s*)(?P<image>\S+)(?P<suffix>.*)$")
        match = pattern.search(text)
        if not match:
            raise ValueError(f"No image field found in {path}")
        if match.group("image") == image:
            return {
                "changed": False,
                "commit": self.head_sha(),
                "short_commit": self.short_sha(),
                "image": image,
                "previous_image": previous_image,
                "replicas": self.desired_replicas(),
            }

        updated = text[: match.start("image")] + image + text[match.end("image") :]
        path.write_text(updated, encoding="utf-8", newline="\n")

        run_command(["git", "add", str(path.relative_to(self.root))], cwd=self.root)
        message = (
            f"ci: bump portfolio image to {tag}\n\n"
            f"source-commit: {source_sha}\n"
            f"build-id: {build_id}\n"
            f"promoted-by: {BOT_NAME} <{BOT_EMAIL}>"
        )
        self._commit(message)
        return {
            "changed": True,
            "commit": self.head_sha(),
            "short_commit": self.short_sha(),
            "image": image,
            "previous_image": previous_image,
            "replicas": self.desired_replicas(),
            "message": message.splitlines()[0],
        }

    def previous_image_revision(self) -> str | None:
        """Return the previous commit that changed the deployment file."""
        output = git_output(
            self.root,
            "log",
            "--format=%H",
            "-n",
            "12",
            "--",
            self.deployment_relpath,
        )
        revisions = [line for line in output.splitlines() if line]
        return revisions[1] if len(revisions) > 1 else None

    def rollback(self, revision: str | None = None) -> dict[str, Any]:
        self.ensure()
        target = revision or self.previous_image_revision()
        if not target:
            raise ValueError("No previous manifest revision is available for rollback")
        exists = run_command(["git", "cat-file", "-e", f"{target}^{{commit}}"], cwd=self.root, check=False)
        if exists.returncode != 0:
            raise ValueError(f"Unknown manifest revision: {target}")

        relative = self.deployment_relpath
        content = git_output(self.root, "show", f"{target}:{relative}")
        if not content:
            raise ValueError(f"Revision {target} does not contain {relative}")
        previous_image = self.current_image()
        self.deployment_file.write_text(content, encoding="utf-8", newline="\n")
        new_image = self.current_image()

        run_command(["git", "add", relative], cwd=self.root)
        diff = run_command(["git", "diff", "--cached", "--quiet"], cwd=self.root, check=False)
        changed = diff.returncode != 0
        if changed:
            message = (
                f"revert: restore portfolio image {image_tag(new_image)}\n\n"
                f"restored-from: {target}\n"
                f"previous-image: {previous_image}\n"
                f"performed-by: {BOT_NAME}"
            )
            self._commit(message)
        return {
            "changed": changed,
            "commit": self.head_sha(),
            "short_commit": self.short_sha(),
            "restored_from": target,
            "previous_image": previous_image,
            "image": new_image,
            "tag": image_tag(new_image),
        }

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------
    def revisions(self, limit: int = 10) -> list[dict[str, Any]]:
        self.ensure()
        output = git_output(
            self.root,
            "log",
            f"-n{limit}",
            "--format=%H%x1f%h%x1f%an%x1f%aI%x1f%s",
            "--",
            self.app_relpath,
        )
        revisions: list[dict[str, Any]] = []
        for line in output.splitlines():
            parts = line.split("\x1f")
            if len(parts) != 5:
                continue
            sha, short, author, date, subject = parts
            image = git_output(self.root, "show", f"{sha}:{self.deployment_relpath}")
            tag = ""
            if image:
                match = re.search(r"(?m)^\s*image:\s*\S+:(\S+)\s*$", image)
                tag = match.group(1) if match else ""
            revisions.append(
                {
                    "sha": sha,
                    "short_sha": short,
                    "author": author,
                    "date": date,
                    "subject": subject,
                    "image_tag": tag,
                }
            )
        return revisions

    def status(self) -> dict[str, Any]:
        self.ensure()
        return {
            "head": self.head_sha(),
            "short_head": self.short_sha(),
            "image": self.current_image(),
            "tag": self.current_tag(),
            "replicas": self.desired_replicas(),
            "path": str(self.root),
        }
