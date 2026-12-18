"""GitOps reconciliation: compare Git, registry and live cluster state.

This is the local stand-in for ArgoCD's application controller.  It polls the
manifest repository, applies desired state, self-heals drift, prunes removed
objects and retains ten sync operations for audit and rollback.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cluster import LocalCluster
from .config import Settings
from .events import EventLog
from .manifest_repo import ManifestRepo
from .registry import LocalRegistry
from .utils import (
    image_tag,
    now_utc,
    parse_image,
    read_json,
    short_id,
    utc_iso,
    write_json,
)

HISTORY_LIMIT = 10


def _duration_ms(started: datetime, finished: datetime) -> float:
    return max(0.0, (finished - started).total_seconds() * 1000)


class Reconciler:
    def __init__(
        self,
        settings: Settings,
        *,
        repo: ManifestRepo | None = None,
        cluster: LocalCluster | None = None,
        registry: LocalRegistry | None = None,
        events: EventLog | None = None,
    ) -> None:
        self.settings = settings
        self.repo = repo or ManifestRepo(settings)
        self.cluster = cluster or LocalCluster(settings)
        self.registry = registry or LocalRegistry(settings)
        self.events = events or EventLog(settings.events_file)
        self._lock = threading.RLock()
        self._last_emitted_signature = ""

    # ------------------------------------------------------------------
    # Desired vs live
    # ------------------------------------------------------------------
    def _desired(self) -> dict[str, Any]:
        manifests = self.repo.manifests()
        deployment = next(
            (manifest for manifest in manifests if manifest.get("kind") == "Deployment"),
            {},
        )
        keys = {
            f"{manifest.get('kind', 'Unknown')}/{manifest.get('metadata', {}).get('name', 'unnamed')}"
            for manifest in manifests
            if manifest.get("kind")
        }
        containers = (
            deployment.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("containers", [])
        )
        image = str(containers[0].get("image", "")) if containers else ""
        repository, tag = parse_image(image)
        return {
            "deployment": deployment,
            "manifests": manifests,
            "keys": keys,
            "image": image,
            "repository": repository,
            "tag": tag,
            "replicas": int(deployment.get("spec", {}).get("replicas", 0)),
        }

    def status(self) -> dict[str, Any]:
        self.repo.ensure()
        head = self.repo.head_sha()
        desired = self._desired()
        live_state = self.cluster.state()
        live = self.cluster.deployment()
        live_image = self.cluster.live_image()
        live_replicas = self.cluster.live_replicas()
        ready = self.cluster.ready_replicas()
        health, health_message = self.cluster.health()
        last_applied = live_state.get("last_applied_revision", "")

        diff: dict[str, Any] = {}
        if desired["image"] and live_image and desired["image"] != live_image:
            diff["image"] = {"desired": desired["image"], "live": live_image}
        if live is not None and desired["replicas"] != live_replicas:
            diff["replicas"] = {"desired": desired["replicas"], "live": live_replicas}
        if head and head != last_applied:
            diff.setdefault("revision", {"desired": head, "live": last_applied or "none"})
        live_keys = set(live_state.get("objects", {}).keys())
        missing = sorted(desired["keys"] - live_keys)
        extra = sorted(live_keys - desired["keys"])
        if missing:
            diff["missing"] = {"desired": ", ".join(missing), "live": "absent"}
        if extra:
            diff["prune"] = {"desired": "absent", "live": ", ".join(extra)}

        revision_changed = bool(head and head != last_applied)
        spec_drift = bool(diff.get("image") or diff.get("replicas"))
        resource_drift = bool(missing or extra)
        out_of_sync = revision_changed or spec_drift or resource_drift or live is None

        if live is None:
            message = "Deployment has not been created yet"
        elif spec_drift:
            message = "Drift detected: live spec no longer matches Git"
        elif resource_drift:
            message = "Drift detected: live resources no longer match Git"
        elif revision_changed:
            message = f"Manifest revision {head[:7]} has not been applied"
        elif live_state.get("last_sync_status") == "failed":
            message = live_state.get("last_sync_message", "Last sync failed")
        else:
            message = "Live state matches Git"

        if health == "Healthy" and out_of_sync:
            health = "Progressing"
        if live_state.get("last_sync_status") == "failed":
            health = "Degraded"
            health_message = live_state.get("last_sync_message", health_message)

        return {
            "name": self.settings.app_name,
            "namespace": self.settings.namespace,
            "sync_status": "OutOfSync" if out_of_sync else "Synced",
            "health_status": health,
            "health_message": health_message,
            "message": message,
            "revision": head,
            "short_revision": head[:7],
            "last_synced_revision": last_applied,
            "last_synced_at": live_state.get("last_sync_at", ""),
            "image": desired["image"],
            "tag": desired["tag"],
            "desired_image": desired["image"],
            "live_image": live_image,
            "desired_replicas": desired["replicas"],
            "live_replicas": live_replicas,
            "ready_replicas": ready,
            "pods": self.cluster.pods(),
            "replicas": {
                "desired": desired["replicas"],
                "live": live_replicas,
                "ready": ready,
                "total_pods": len(self.cluster.pods()),
            },
            "diff": diff,
            "self_heal": True,
            "prune": True,
            "auto_sync": self.settings.auto_sync,
            "revisions": self.repo.revisions(HISTORY_LIMIT),
            "history": self.history(),
            "resources": self.cluster.resources(),
            "last_sync_status": live_state.get("last_sync_status", "none"),
            "last_sync_message": live_state.get("last_sync_message", ""),
            "last_failed_revision": live_state.get("last_failed_revision", ""),
            "cluster": self.cluster.status(),
        }

    def history(self) -> list[dict[str, Any]]:
        data = read_json(self.settings.sync_history_file, default=[])
        return data if isinstance(data, list) else []

    def _record(self, operation: dict[str, Any]) -> None:
        history = self.history()
        history.insert(0, operation)
        write_json(self.settings.sync_history_file, history[:HISTORY_LIMIT])

    # ------------------------------------------------------------------
    # Reconciliation
    # ------------------------------------------------------------------
    def sync(self, trigger: str = "manual") -> dict[str, Any]:
        with self._lock:
            self.repo.ensure()
            started_dt = now_utc()
            started = time.perf_counter()
            revision = self.repo.head_sha()
            desired = self._desired()
            tag = desired["tag"]
            operation: dict[str, Any] = {
                "id": f"sync_{short_id(8)}",
                "revision": revision,
                "short_revision": revision[:7],
                "image_tag": tag,
                "trigger": trigger,
                "started_at": utc_iso(started_dt),
                "finished_at": "",
                "duration_ms": 0.0,
                "phase": "Running",
                "sync_status": "OutOfSync",
                "health_status": "Progressing",
                "message": "",
            }

            # A real cluster would attempt the pull; we fail the sync early so
            # the previous healthy pods keep serving traffic (IT-08).
            artifact = self.registry.resolve(tag) if tag else None
            if artifact is None:
                message = (
                    f"Image {desired['image']} is not present in the local registry; "
                    "the previous version remains live"
                )
                self.cluster.record_failed_sync(revision, message)
                operation.update(
                    {
                        "finished_at": utc_iso(),
                        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                        "phase": "Failed",
                        "sync_status": "OutOfSync",
                        "health_status": "Degraded",
                        "message": message,
                    }
                )
                self._record(operation)
                self.events.emit("sync.failed", message, actor=trigger, data={"revision": revision})
                return operation

            try:
                release_dir = self.settings.releases_dir / tag
                self.registry.extract(tag, release_dir)
                manifests = self.repo.manifests()
                result = self.cluster.apply(manifests, revision, prune=True)
                app_state = self._app_state()
                app_state.update(
                    {
                        "last_synced_revision": revision,
                        "last_synced_at": utc_iso(),
                        "last_image_tag": tag,
                        "last_image_digest": artifact.digest,
                        "last_sync_status": "success",
                        "last_message": result.message,
                        "active_release": str(release_dir),
                    }
                )
                write_json(self.settings.app_state_file, app_state)
                health, _ = self.cluster.health()
                operation.update(
                    {
                        "finished_at": utc_iso(),
                        "duration_ms": round(_duration_ms(started_dt, now_utc()), 2),
                        "phase": "Succeeded",
                        "sync_status": "Synced",
                        "health_status": health,
                        "message": f"Applied revision {revision[:7]} ({result.applied} resources)",
                        "pruned": result.pruned,
                        "image_digest": artifact.digest,
                        "release_dir": str(release_dir),
                    }
                )
                self._record(operation)
                self.events.emit(
                    "sync.succeeded",
                    f"Synced {revision[:7]} · {tag} · {health}",
                    actor=trigger,
                    data={"revision": revision, "tag": tag, "health": health},
                )
                self._last_emitted_signature = ""
                return operation
            except Exception as exc:  # pragma: no cover - defensive
                message = f"Sync failed: {exc}"
                self.cluster.record_failed_sync(revision, message)
                operation.update(
                    {
                        "finished_at": utc_iso(),
                        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                        "phase": "Failed",
                        "sync_status": "OutOfSync",
                        "health_status": "Degraded",
                        "message": message,
                    }
                )
                self._record(operation)
                self.events.emit("sync.failed", message, actor=trigger)
                return operation

    def _app_state(self) -> dict[str, Any]:
        data = read_json(self.settings.app_state_file, default={})
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------
    # Watch loop
    # ------------------------------------------------------------------
    def watch(self, stop_event: threading.Event) -> None:
        """Continuously reconcile; used by the dashboard process."""
        while not stop_event.is_set():
            try:
                status = self.status()
                if status["sync_status"] == "OutOfSync":
                    signature = "|".join(
                        [
                            status["revision"],
                            str(status["replicas"]["live"]),
                            status["live_image"],
                        ]
                    )
                    if not status["pods"] or status["diff"].get("image") or self._last_emitted_signature != signature:
                        if status["diff"].get("replicas") and not status["diff"].get("revision"):
                            self.events.emit(
                                "drift.detected",
                                f"Drift: desired {status['diff']['replicas']['desired']} replicas, live {status['diff']['replicas']['live']}",
                                actor="reconciler",
                            )
                        elif status["diff"].get("missing"):
                            self.events.emit(
                                "drift.detected",
                                f"Drift: missing {status['diff']['missing']['desired']}",
                                actor="reconciler",
                            )
                        self._last_emitted_signature = signature
                    # Do not retry a revision whose image is known to be missing
                    # until Git changes again.
                    failed_revision = self.cluster.state().get("last_failed_revision", "")
                    if self.cluster.state().get("last_sync_status") == "failed" and failed_revision == status["revision"]:
                        time.sleep(max(0.1, self.settings.poll_interval))
                        continue
                    self.sync(trigger="auto")
                time.sleep(max(0.2, self.settings.poll_interval))
            except Exception as exc:  # pragma: no cover - keep the watcher alive
                self.events.emit("reconciler.error", f"Reconciler error: {exc}", actor="reconciler")
                time.sleep(max(1.0, self.settings.poll_interval))

    # ------------------------------------------------------------------
    # Rollback
    # ------------------------------------------------------------------
    def _rollback_revision(self) -> str:
        """Pick the newest synced release that is still in the registry.

        ``git log`` alone is not enough: the first promotion's parent is the
        bootstrap manifest whose image was never built.  We therefore prefer
        successful sync records, newest first, skipping the tag that is
        currently live and any artifact that has since been removed.
        """
        current_tag = str(self.cluster.state().get("last_image_tag") or "")
        if not current_tag:
            current_tag = self.repo.current_tag()
        for operation in self.history():
            if operation.get("phase") != "Succeeded":
                continue
            tag = str(operation.get("image_tag") or "")
            revision = str(operation.get("revision") or "")
            if not tag or not revision or tag == current_tag:
                continue
            if self.registry.resolve(tag) is None:
                continue
            return revision
        raise ValueError(
            "No previous successful release is available for rollback "
            f"(current image: {current_tag or 'unknown'}). Deploy at least two "
            "releases before rolling back."
        )

    def rollback(self, revision: str | None = None) -> dict[str, Any]:
        with self._lock:
            target = revision or self._rollback_revision()
            result = self.repo.rollback(target)
            self.events.emit(
                "rollback",
                f"Restored {image_tag(result['image'])} from {result['restored_from'][:7]}",
                actor="operator",
                data=result,
            )
            operation = self.sync(trigger="rollback")
            result["sync"] = operation
            return result

    # ------------------------------------------------------------------
    # Release serving
    # ------------------------------------------------------------------
    def active_release(self) -> Path | None:
        state = self._app_state()
        release = state.get("active_release")
        if release and Path(release).exists():
            return Path(release)
        tag = state.get("last_image_tag")
        if tag:
            candidate = self.settings.releases_dir / tag
            if candidate.exists():
                return candidate
        return None

    def verify(self) -> dict[str, Any]:
        status = self.status()
        release = self.active_release()
        index = release / "index.html" if release else None
        return {
            "healthy": status["health_status"] == "Healthy" and status["sync_status"] == "Synced",
            "sync_status": status["sync_status"],
            "health_status": status["health_status"],
            "release": str(release) if release else "",
            "index_present": bool(index and index.exists()),
            "image": status["live_image"],
        }


# ---------------------------------------------------------------------------
# Helpers used by the API
# ---------------------------------------------------------------------------
def sync_summary(operation: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": operation.get("id", ""),
        "revision": operation.get("revision", "")[:7],
        "image_tag": operation.get("image_tag", ""),
        "trigger": operation.get("trigger", ""),
        "phase": operation.get("phase", ""),
        "sync_status": operation.get("sync_status", ""),
        "health_status": operation.get("health_status", ""),
        "started_at": operation.get("started_at", ""),
        "duration_ms": operation.get("duration_ms", 0),
        "message": operation.get("message", ""),
    }


def recent_syncs(settings: Settings, limit: int = 10) -> list[dict[str, Any]]:
    history = read_json(settings.sync_history_file, default=[])
    if not isinstance(history, list):
        return []
    return history[:limit]
