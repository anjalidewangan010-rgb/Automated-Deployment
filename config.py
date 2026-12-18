"""Central configuration and path layout for DeployFlow."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True)
class Settings:
    """Runtime settings.

    ``project_dir`` points at the repository that contains ``portfolio/`` and
    ``deploy/``.  ``data_dir`` holds all mutable runtime state; keeping it
    separate is what makes the simulator safe to run and easy to reset.
    """

    project_dir: Path = Path(".")
    data_dir: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8000
    auto_sync: bool = True
    poll_interval: float = 2.0

    # Delivery identifiers
    registry_name: str = "registry.deployflow.local"
    repository: str = "portfolio"
    app_name: str = "portfolio"
    namespace: str = "portfolio"
    manifest_path: str = "apps/portfolio"
    cluster_name: str = "deployflow-local"
    node_name: str = "aks-system-0"

    def __post_init__(self) -> None:
        self.project_dir = Path(self.project_dir).expanduser().resolve()
        if self.data_dir is not None:
            self.data_dir = Path(self.data_dir).expanduser().resolve()

    # ------------------------------------------------------------------
    # Content (read-only source of truth)
    # ------------------------------------------------------------------
    @property
    def portfolio_dir(self) -> Path:
        return self.project_dir / "portfolio"

    @property
    def profile_file(self) -> Path:
        return self.portfolio_dir / "content" / "profile.yaml"

    @property
    def template_dir(self) -> Path:
        return self.portfolio_dir / "templates"

    @property
    def static_dir(self) -> Path:
        return self.portfolio_dir / "static"

    @property
    def k8s_dir(self) -> Path:
        return self.project_dir / "deploy" / "k8s"

    @property
    def argocd_dir(self) -> Path:
        return self.project_dir / "deploy" / "argocd"

    @property
    def dockerfile(self) -> Path:
        return self.project_dir / "deploy" / "docker" / "Dockerfile"

    @property
    def nginx_conf(self) -> Path:
        return self.project_dir / "deploy" / "docker" / "nginx" / "default.conf"

    # ------------------------------------------------------------------
    # Mutable runtime state
    # ------------------------------------------------------------------
    @property
    def data(self) -> Path:
        return self.data_dir or (self.project_dir / ".deployflow")

    @property
    def dist_dir(self) -> Path:
        return self.data / "dist"

    @property
    def registry_dir(self) -> Path:
        return self.data / "registry"

    @property
    def manifest_repo_dir(self) -> Path:
        return self.data / "manifest-repo"

    @property
    def cluster_dir(self) -> Path:
        return self.data / "cluster"

    @property
    def cluster_state_file(self) -> Path:
        return self.cluster_dir / "state.json"

    @property
    def releases_dir(self) -> Path:
        return self.data / "releases"

    @property
    def runs_dir(self) -> Path:
        return self.data / "runs"

    @property
    def events_file(self) -> Path:
        return self.data / "events.json"

    @property
    def app_state_file(self) -> Path:
        return self.data / "app-state.json"

    @property
    def sync_history_file(self) -> Path:
        return self.data / "sync-history.json"

    @property
    def registry_manifest_dir(self) -> Path:
        return self.registry_dir / "repositories" / self.repository

    @property
    def registry_blob_dir(self) -> Path:
        return self.registry_dir / "blobs" / "sha256"

    @property
    def image_repository(self) -> str:
        return f"{self.registry_name}/{self.repository}"

    def ensure(self) -> None:
        """Create every mutable directory used by the platform."""
        for path in (
            self.data,
            self.registry_dir,
            self.registry_manifest_dir,
            self.registry_blob_dir,
            self.manifest_repo_dir,
            self.cluster_dir,
            self.releases_dir,
            self.runs_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


def load_settings() -> Settings:
    """Build settings from environment variables, with sensible defaults."""
    project = os.environ.get("DEPLOYFLOW_PROJECT", os.getcwd())
    home = os.environ.get("DEPLOYFLOW_HOME")
    return Settings(
        project_dir=Path(project),
        data_dir=Path(home) if home else None,
    )


def require_project(settings: Settings) -> None:
    """Fail with a helpful message when pointed at the wrong directory."""
    missing = [
        str(path)
        for path in (settings.profile_file, settings.template_dir, settings.k8s_dir)
        if not path.exists()
    ]
    if missing:
        raise FileNotFoundError(
            "DeployFlow content is missing. Run from the project root or pass "
            "--project.\nMissing:\n  " + "\n  ".join(missing)
        )
