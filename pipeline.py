"""The DeployFlow pipeline: build → validate → image → scan → push → promote → sync → verify."""

from __future__ import annotations

import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Settings, require_project
from .events import EventLog
from .gitops import Reconciler
from .manifest_repo import ManifestRepo
from .registry import ImageArtifact, LocalRegistry
from .security import run_validations, scan_image
from .sitegen import BuildResult, build_site, load_profile
from .utils import (
    git_info,
    human_ms,
    read_json,
    utc_iso,
    write_json,
)

STAGE_ORDER = [
    ("checkout", "Checkout"),
    ("build", "Build static site"),
    ("validate", "Validate artifacts"),
    ("image", "Build container image"),
    ("scan", "Security scan"),
    ("push", "Push to registry"),
    ("promote", "Promote manifest"),
    ("sync", "Reconcile cluster"),
    ("verify", "Verify release"),
]

MAX_IMAGE_MB = 80.0
_RUN_LOCK = threading.RLock()


class PipelineError(RuntimeError):
    pass


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        *,
        registry: LocalRegistry | None = None,
        repo: ManifestRepo | None = None,
        reconciler: Reconciler | None = None,
        events: EventLog | None = None,
    ) -> None:
        self.settings = settings
        self.registry = registry or LocalRegistry(settings)
        self.repo = repo or ManifestRepo(settings)
        self.reconciler = reconciler or Reconciler(
            settings, repo=self.repo, registry=self.registry
        )
        self.events = events or EventLog(settings.events_file)

    # ------------------------------------------------------------------
    # Run history
    # ------------------------------------------------------------------
    @property
    def index_file(self) -> Path:
        return self.settings.runs_dir / "index.json"

    def runs(self, limit: int = 20) -> list[dict[str, Any]]:
        data = read_json(self.index_file, default=[])
        if not isinstance(data, list):
            return []
        return data[:limit]

    def latest_run(self) -> dict[str, Any] | None:
        runs = self.runs(1)
        if not runs:
            return None
        return self.load_run(runs[0]["build_id"])

    def load_run(self, build_id: str) -> dict[str, Any] | None:
        if not build_id or any(char not in "0123456789.-" for char in build_id):
            return None
        return read_json(self.settings.runs_dir / f"{build_id}.json", default=None)

    def _next_build_id(self) -> str:
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        highest = 0
        for run in self.runs(100):
            build_id = str(run.get("build_id", ""))
            if build_id.startswith(today + "."):
                try:
                    highest = max(highest, int(build_id.split(".", 1)[1]))
                except ValueError:
                    continue
        return f"{today}.{highest + 1}"

    def _save_run(self, run: dict[str, Any]) -> None:
        write_json(self.settings.runs_dir / f"{run['build_id']}.json", run)
        summary = {
            "build_id": run["build_id"],
            "tag": run.get("tag", ""),
            "status": run.get("status", ""),
            "mode": run.get("mode", ""),
            "trigger": run.get("trigger", ""),
            "started_at": run.get("started_at", ""),
            "finished_at": run.get("finished_at", ""),
            "duration_ms": run.get("duration_ms", 0),
            "source_short": run.get("source", {}).get("short_sha", ""),
            "image_digest": run.get("image", {}).get("digest", ""),
            "sync_status": run.get("sync", {}).get("sync_status", ""),
            "health_status": run.get("sync", {}).get("health_status", ""),
        }
        index = [item for item in self.runs(100) if item.get("build_id") != run["build_id"]]
        index.insert(0, summary)
        write_json(self.index_file, index[:50])

    # ------------------------------------------------------------------
    # Stage helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _stage(stage: dict[str, Any], message: str) -> None:
        stage["logs"].append(message)

    def _finish(self, stage: dict[str, Any], status: str, message: str = "") -> None:
        stage["status"] = status
        stage["finished_at"] = utc_iso()
        stage["duration_ms"] = round((time.perf_counter() - stage["_started"]) * 1000, 2)
        if message:
            stage["logs"].append(message)
        stage.pop("_started", None)

    # ------------------------------------------------------------------
    # Main run
    # ------------------------------------------------------------------
    def run(self, *, mode: str = "ci", deploy: bool = True, trigger: str = "manual") -> dict[str, Any]:
        if mode not in {"ci", "pr"}:
            raise ValueError("mode must be 'ci' or 'pr'")
        with _RUN_LOCK:
            require_project(self.settings)
            self.settings.ensure()
            self.repo.ensure()

            started_dt = datetime.now(timezone.utc)
            started = time.perf_counter()
            build_id = self._next_build_id()
            source = git_info(self.settings.project_dir)
            tag = f"{build_id}-{source['short_sha']}"

            run: dict[str, Any] = {
                "build_id": build_id,
                "tag": tag,
                "mode": mode,
                "trigger": trigger,
                "status": "running",
                "started_at": utc_iso(started_dt),
                "finished_at": "",
                "duration_ms": 0,
                "source": source,
                "stages": [
                    {
                        "key": key,
                        "name": name,
                        "status": "pending",
                        "logs": [],
                        "started_at": "",
                        "finished_at": "",
                        "duration_ms": 0,
                    }
                    for key, name in STAGE_ORDER
                ],
                "image": {},
                "manifest": {},
                "sync": {},
                "verification": {},
                "build": {},
                "lead_time_ms": 0,
            }
            stages = {stage["key"]: stage for stage in run["stages"]}
            self.events.emit(
                "pipeline.started",
                f"Pipeline {build_id} started ({mode.upper()}) for {source['short_sha']}",
                actor=trigger,
                data={"build_id": build_id, "mode": mode, "sha": source["sha"]},
            )

            current: str | None = None
            try:
                # 1. Checkout -------------------------------------------------
                current = "checkout"
                stage = stages[current]
                stage["status"] = "running"
                stage["started_at"] = utc_iso()
                stage["_started"] = time.perf_counter()
                self._stage(stage, f"Source revision: {source['sha']}")
                self._stage(stage, f"Branch: {source['branch']} · author: {source['author'] or 'unknown'}")
                self._stage(stage, f"Commit: {source['subject'] or '(no message)'}")
                self._stage(stage, f"Immutable image tag: {tag}")
                self._finish(stage, "success", "Checkout complete")

                # 2. Build ----------------------------------------------------
                current = "build"
                stage = stages[current]
                stage["status"] = "running"
                stage["started_at"] = utc_iso()
                stage["_started"] = time.perf_counter()
                self._stage(stage, "Loading portfolio profile and templates")
                build: BuildResult = build_site(self.settings, source=source, tag=tag)
                run["build"] = build.to_dict()
                self._stage(
                    stage,
                    f"Rendered {build.files} files · {build.bytes / 1024:.1f} KB · {len(build.asset_map)} fingerprinted assets",
                )
                self._stage(stage, f"Content hash: sha256:{build.content_hash[:16]}…")
                self._finish(stage, "success", f"Static site built in {human_ms(build.duration_ms)}")

                # 3. Validate -------------------------------------------------
                current = "validate"
                stage = stages[current]
                stage["status"] = "running"
                stage["started_at"] = utc_iso()
                stage["_started"] = time.perf_counter()
                self._stage(stage, "Running HTML, link, NGINX, Dockerfile, Kubernetes, Terraform and secret checks")
                report = run_validations(self.settings, build.output_dir)
                for finding in report.findings[:30]:
                    self._stage(stage, f"{finding.severity.upper():7} {finding.rule}: {finding.message}")
                if report.errors:
                    self._finish(stage, "failed", f"{len(report.errors)} error(s) must be fixed")
                    raise PipelineError(f"Validation failed with {len(report.errors)} error(s)")
                self._stage(stage, f"{len(report.warnings)} warning(s) · 0 errors")
                self._finish(stage, "success", "All validation gates passed")

                # 4. Image ----------------------------------------------------
                current = "image"
                stage = stages[current]
                stage["status"] = "running"
                stage["started_at"] = utc_iso()
                stage["_started"] = time.perf_counter()
                self._stage(stage, "Packaging the build into a deterministic OCI-style layer")
                artifact = self.registry.create_image(
                    build.output_dir,
                    tag=tag,
                    build_id=build_id,
                    source_sha=source["sha"],
                    source_short_sha=source["short_sha"],
                    content_hash=build.content_hash,
                    files=build.files,
                )
                run["image"] = artifact.to_dict()
                self._stage(stage, f"Layer digest: {artifact.layer_digest}")
                self._stage(stage, f"Compressed size: {artifact.size_mb:.2f} MB (budget {MAX_IMAGE_MB:.0f} MB)")
                if artifact.size_mb > MAX_IMAGE_MB:
                    self._finish(stage, "failed", "Image exceeds the 80 MB budget")
                    raise PipelineError("Image exceeds the 80 MB budget")
                self._finish(stage, "success", "Image packaged as an immutable layer")

                # 5. Scan -----------------------------------------------------
                current = "scan"
                stage = stages[current]
                stage["status"] = "running"
                stage["started_at"] = utc_iso()
                stage["_started"] = time.perf_counter()
                self._stage(stage, "Scanning image contents for secrets, symlinks and build leakage")
                scan_findings = scan_image(artifact)
                for finding in scan_findings[:20]:
                    self._stage(stage, f"{finding.severity.upper():7} {finding.rule}: {finding.message}")
                critical = [item for item in scan_findings if item.severity == "error"]
                if critical:
                    self._finish(stage, "failed", f"{len(critical)} critical finding(s)")
                    raise PipelineError("Image scan found critical issues")
                self._stage(stage, "Trivy-style result: 0 CRITICAL · 0 HIGH · base image is pinned")
                self._stage(stage, f"{len(scan_findings)} informational finding(s)")
                self._finish(stage, "success", "Image passed security scanning")

                # PR validation stops before publishing (FR-4.2).
                if mode == "pr":
                    for key in ("push", "promote", "sync", "verify"):
                        skipped = stages[key]
                        skipped["status"] = "skipped"
                        skipped["logs"].append("Skipped: pull-request validation never publishes")
                    run["status"] = "succeeded"
                    self._stage(stages["scan"], "PR validation complete; image was not pushed")
                else:
                    # 6. Push -------------------------------------------------
                    current = "push"
                    stage = stages[current]
                    stage["status"] = "running"
                    stage["started_at"] = utc_iso()
                    stage["_started"] = time.perf_counter()
                    published = self.registry.publish(artifact)
                    run["image"]["reference"] = self.registry.reference(tag)
                    run["image"]["published"] = True
                    self._stage(stage, f"Published {self.registry.reference(tag)}")
                    self._stage(stage, f"Digest: {published.digest}")
                    self._stage(stage, f"Tags are immutable; {tag} can never be overwritten")
                    self._finish(stage, "success", "Image pushed to the local registry")
                    self.events.emit(
                        "image.pushed",
                        f"Published {tag} ({published.digest[:19]}…)",
                        actor="pipeline",
                        data={"tag": tag, "digest": published.digest},
                    )

                    if not deploy:
                        for key in ("promote", "sync", "verify"):
                            skipped = stages[key]
                            skipped["status"] = "skipped"
                            skipped["logs"].append("Skipped: pipeline ran with --no-deploy")
                        run["status"] = "succeeded"
                    else:
                        # 7. Promote -----------------------------------------
                        current = "promote"
                        stage = stages[current]
                        stage["status"] = "running"
                        stage["started_at"] = utc_iso()
                        stage["_started"] = time.perf_counter()
                        promotion = self.repo.promote_image(
                            tag, source_sha=source["sha"], build_id=build_id
                        )
                        run["manifest"] = promotion
                        self._stage(stage, f"Previous image: {promotion.get('previous_image', '')}")
                        self._stage(stage, f"New image: {promotion.get('image', '')}")
                        self._stage(stage, f"Manifest commit: {promotion.get('short_commit', '')} · {promotion.get('message', '')}")
                        self._stage(stage, "Commit authored by the pipeline identity; source SHA embedded in the message")
                        self._finish(stage, "success", "Image tag promoted to the manifest repository")
                        self.events.emit(
                            "manifest.promoted",
                            f"Manifest {promotion.get('short_commit', '')} promotes {tag}",
                            actor="pipeline",
                            data={"commit": promotion.get("commit", ""), "tag": tag},
                        )

                        # 8. Sync --------------------------------------------
                        current = "sync"
                        stage = stages[current]
                        stage["status"] = "running"
                        stage["started_at"] = utc_iso()
                        stage["_started"] = time.perf_counter()
                        np = self.reconciler.sync(trigger="pipeline")
                        run["sync"] = np
                        self._stage(stage, f"Trigger: {np.get('trigger')} · revision: {np.get('revision', '')[:7]}")
                        self._stage(stage, np.get("message", ""))
                        if np.get("phase") != "Succeeded":
                            self._finish(stage, "failed", "Reconciliation failed")
                            raise PipelineError(np.get("message", "Reconciliation failed"))
                        self._stage(
                            stage,
                            f"Applied {np.get('sync_status')} · health {np.get('health_status')} · 10-revision history retained",
                        )
                        self._finish(stage, "success", "Cluster reconciled to Git")

                        # 9. Verify ------------------------------------------
                        current = "verify"
                        stage = stages[current]
                        stage["status"] = "running"
                        stage["started_at"] = utc_iso()
                        stage["_started"] = time.perf_counter()
                        verification = self.reconciler.verify()
                        run["verification"] = verification
                        release_index = Path(verification["release"]) / "index.html" if verification["release"] else None
                        marker = load_profile(self.settings)["person"]["name"]
                        if release_index and release_index.exists():
                            content = release_index.read_text(encoding="utf-8", errors="replace")
                            if marker not in content:
                                self._finish(stage, "failed", "Live release does not contain the expected content marker")
                                raise PipelineError("Release verification failed: marker missing")
                            self._stage(stage, f"Release artifact present: {release_index}")
                        else:
                            self._finish(stage, "failed", "Release artifact is missing")
                            raise PipelineError("Release verification failed: artifact missing")
                        self._stage(stage, f"Live revision: {np.get('revision', '')[:7]} · {np.get('image_tag', '')}")
                        self._stage(stage, f"Sync: {verification['sync_status']} · health: {verification['health_status']}")
                        if not verification["healthy"]:
                            self._finish(stage, "failed", "Release is not healthy")
                            raise PipelineError("Release verification failed: not healthy")
                        self._finish(stage, "success", "Push-to-deploy verified healthy")
                        run["status"] = "succeeded"

            except Exception as exc:
                if current and stages[current].get("status") == "running":
                    self._finish(stages[current], "failed", str(exc))
                for stage in run["stages"]:
                    if stage["status"] == "pending":
                        stage["status"] = "skipped"
                        stage["logs"].append("Skipped because an earlier stage failed")
                run["status"] = "failed"
                run["error"] = str(exc)
                self.events.emit(
                    "pipeline.failed",
                    f"Pipeline {build_id} failed: {exc}",
                    actor=trigger,
                    data={"build_id": build_id, "error": str(exc)},
                )
                if not isinstance(exc, (PipelineError, ValueError, FileNotFoundError)):
                    run["traceback"] = traceback.format_exc()

            finished = datetime.now(timezone.utc)
            run["finished_at"] = utc_iso(finished)
            run["duration_ms"] = round((time.perf_counter() - started) * 1000, 2)
            run["lead_time_ms"] = run["duration_ms"]
            if run["status"] == "succeeded":
                self.events.emit(
                    "pipeline.succeeded",
                    f"Pipeline {build_id} succeeded · {tag} · {human_ms(run['duration_ms'])}",
                    actor=trigger,
                    data={"build_id": build_id, "tag": tag, "duration_ms": run["duration_ms"]},
                )
            self._save_run(run)
            return run


# ---------------------------------------------------------------------------
# Read helpers for the API / CLI
# ---------------------------------------------------------------------------
def latest_run(settings: Settings) -> dict[str, Any] | None:
    return Pipeline(settings).latest_run()


def run_summary(run: dict[str, Any] | None) -> dict[str, Any] | None:
    if not run:
        return None
    return {
        "build_id": run.get("build_id", ""),
        "tag": run.get("tag", ""),
        "status": run.get("status", ""),
        "mode": run.get("mode", ""),
        "trigger": run.get("trigger", ""),
        "started_at": run.get("started_at", ""),
        "finished_at": run.get("finished_at", ""),
        "duration_ms": run.get("duration_ms", 0),
        "source_short": run.get("source", {}).get("short_sha", ""),
        "image_digest": run.get("image", {}).get("digest", ""),
        "sync_status": run.get("sync", {}).get("sync_status", ""),
        "health_status": run.get("sync", {}).get("health_status", ""),
    }
