"""A small but faithful local model of a Kubernetes namespace.

It stores the live objects, pods and rollout status that the reconciler
compares against Git.  It intentionally exposes an imperative ``scale`` and
``delete_object`` path so drift can be injected and self-healing demonstrated.
"""

from __future__ import annotations

import hashlib
import threading
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings
from .utils import now_utc, read_json, utc_iso, write_json

_STATE_LOCK = threading.RLock()


@dataclass(slots=True)
class ApplyResult:
    applied: int
    pruned: int
    revision: str
    message: str


def _object_key(manifest: dict[str, Any]) -> str:
    return f"{manifest.get('kind', 'Unknown')}/{manifest.get('metadata', {}).get('name', 'unnamed')}"


def _pod_suffix(image: str) -> str:
    return hashlib.sha256(image.encode("utf-8")).hexdigest()[:8]


class LocalCluster:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.state_file = settings.cluster_state_file
        self.state_file.parent.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # State plumbing
    # ------------------------------------------------------------------
    def _empty_state(self) -> dict[str, Any]:
        return {
            "cluster_name": self.settings.cluster_name,
            "namespace": self.settings.namespace,
            "objects": {},
            "pods": [],
            "generation": 0,
            "last_applied_revision": "",
            "last_failed_revision": "",
            "last_sync_at": "",
            "last_sync_status": "none",
            "last_sync_message": "No sync has run yet",
            "events": [],
        }

    def state(self) -> dict[str, Any]:
        with _STATE_LOCK:
            state = read_json(self.state_file, default=None)
            if not isinstance(state, dict) or "objects" not in state:
                state = self._empty_state()
                write_json(self.state_file, state)
            return deepcopy(state)

    def _save(self, state: dict[str, Any]) -> None:
        write_json(self.state_file, state)

    def reset(self) -> None:
        with _STATE_LOCK:
            write_json(self.state_file, self._empty_state())

    def _event(self, state: dict[str, Any], event_type: str, message: str, **data: Any) -> None:
        event = {
            "at": utc_iso(),
            "type": event_type,
            "message": message,
            "data": data,
        }
        events = list(state.get("events", []))
        events.append(event)
        state["events"] = events[-100:]

    # ------------------------------------------------------------------
    # Apply / prune
    # ------------------------------------------------------------------
    def apply(self, manifests: list[dict[str, Any]], revision: str, *, prune: bool = True) -> ApplyResult:
        with _STATE_LOCK:
            state = self.state()
            objects: dict[str, Any] = dict(state.get("objects", {}))
            pods: list[dict[str, Any]] = list(state.get("pods", []))
            valid_keys: set[str] = set()

            applied = 0
            for manifest in manifests:
                if not isinstance(manifest, dict) or "kind" not in manifest:
                    continue
                key = _object_key(manifest)
                valid_keys.add(key)
                kind = manifest.get("kind")
                name = manifest.get("metadata", {}).get("name", "unnamed")
                previous = objects.get(key)
                runtime: dict[str, Any] = {
                    "kind": kind,
                    "name": name,
                    "manifest": deepcopy(manifest),
                    "applied_revision": revision,
                    "applied_at": utc_iso(),
                }

                if kind == "Deployment":
                    spec = manifest.get("spec", {})
                    replicas = int(spec.get("replicas", 1))
                    containers = spec.get("template", {}).get("spec", {}).get("containers", [])
                    image = str(containers[0].get("image", "")) if containers else ""
                    previous_image = ""
                    previous_replicas = 0
                    if previous:
                        previous_containers = (
                            previous.get("manifest", {})
                            .get("spec", {})
                            .get("template", {})
                            .get("spec", {})
                            .get("containers", [])
                        )
                        previous_image = str(previous_containers[0].get("image", "")) if previous_containers else ""
                        previous_replicas = len(
                            [pod for pod in pods if pod.get("deployment") == name]
                        )

                    pods = [pod for pod in pods if pod.get("deployment") != name]
                    suffix = _pod_suffix(image or name)
                    for index in range(replicas):
                        pod = {
                            "name": f"{name}-{suffix}-{index}",
                            "deployment": name,
                            "image": image,
                            "ready": True,
                            "phase": "Running",
                            "restarts": 0,
                            "node": self.settings.node_name,
                            "started_at": utc_iso(),
                        }
                        pods.append(pod)

                    ready = len([pod for pod in pods if pod.get("deployment") == name and pod.get("ready")])
                    runtime["status"] = {
                        "observedGeneration": int(state.get("generation", 0)) + 1,
                        "replicas": replicas,
                        "readyReplicas": ready,
                        "updatedReplicas": ready,
                        "availableReplicas": ready,
                        "conditions": [
                            {
                                "type": "Available",
                                "status": "True" if ready >= replicas and replicas > 0 else "False",
                                "reason": "MinimumReplicasAvailable",
                            },
                            {
                                "type": "Progressing",
                                "status": "False",
                                "reason": "NewReplicaSetAvailable",
                            },
                        ],
                        "image": image,
                    }
                    if previous and (previous_image != image or previous_replicas != replicas):
                        self._event(
                            state,
                            "rollout",
                            f"Rolling update {name}: {previous_replicas}->{replicas} replicas",
                            previous_image=previous_image,
                            image=image,
                        )
                elif kind == "Namespace":
                    runtime["status"] = {"phase": "Active"}
                elif kind == "Service":
                    runtime["status"] = {"ready": True, "clusterIP": "10.0.0.42"}
                elif kind == "Ingress":
                    runtime["status"] = {"ready": True, "loadBalancer": "20.0.0.42"}
                else:
                    runtime["status"] = {"ready": True}

                objects[key] = runtime
                applied += 1

            pruned = 0
            if prune:
                for key in list(objects):
                    if key in valid_keys:
                        continue
                    old = objects.pop(key)
                    pruned += 1
                    if old.get("kind") == "Deployment":
                        pods = [pod for pod in pods if pod.get("deployment") != old.get("name")]
                    self._event(state, "prune", f"Pruned {key} (removed from Git)")

            state["objects"] = objects
            state["pods"] = pods
            state["generation"] = int(state.get("generation", 0)) + 1
            state["last_applied_revision"] = revision
            state["last_sync_at"] = utc_iso()
            state["last_sync_status"] = "success"
            state["last_sync_message"] = f"Applied {applied} resources at {revision[:7]}"
            state["last_failed_revision"] = ""
            self._event(
                state,
                "sync",
                f"Applied revision {revision[:7]} ({applied} resources, {pruned} pruned)",
                revision=revision,
            )
            self._save(state)
            return ApplyResult(applied=applied, pruned=pruned, revision=revision, message=state["last_sync_message"])

    def record_failed_sync(self, revision: str, message: str) -> None:
        with _STATE_LOCK:
            state = self.state()
            state["last_sync_at"] = utc_iso()
            state["last_sync_status"] = "failed"
            state["last_sync_message"] = message
            state["last_failed_revision"] = revision
            self._event(state, "sync-failed", f"Sync failed at {revision[:7]}: {message}", revision=revision)
            self._save(state)

    # ------------------------------------------------------------------
    # Live queries
    # ------------------------------------------------------------------
    def deployment(self) -> dict[str, Any] | None:
        state = self.state()
        for key, obj in state.get("objects", {}).items():
            if key.startswith("Deployment/"):
                return obj
        return None

    def get_object(self, kind: str, name: str) -> dict[str, Any] | None:
        return self.state().get("objects", {}).get(f"{kind}/{name}")

    def pods(self) -> list[dict[str, Any]]:
        return list(self.state().get("pods", []))

    def live_image(self) -> str:
        deployment = self.deployment()
        if not deployment:
            return ""
        containers = deployment.get("manifest", {}).get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
        return str(containers[0].get("image", "")) if containers else ""

    def live_replicas(self) -> int:
        deployment = self.deployment()
        if not deployment:
            return 0
        return int(deployment.get("manifest", {}).get("spec", {}).get("replicas", 0))

    def ready_replicas(self) -> int:
        deployment = self.deployment()
        if not deployment:
            return 0
        name = deployment.get("name")
        return len([pod for pod in self.pods() if pod.get("deployment") == name and pod.get("ready")])

    def health(self) -> tuple[str, str]:
        state = self.state()
        deployment = self.deployment()
        if deployment is None:
            return "Missing", "Deployment has not been created"
        if state.get("last_sync_status") == "failed":
            return "Degraded", state.get("last_sync_message", "Last sync failed")
        desired = self.live_replicas()
        ready = self.ready_replicas()
        if desired == 0:
            return "Progressing", "Deployment has zero replicas"
        if ready >= desired:
            return "Healthy", f"{ready}/{desired} pods ready"
        if ready == 0:
            return "Degraded", f"0/{desired} pods ready"
        return "Progressing", f"{ready}/{desired} pods ready"

    def status(self) -> dict[str, Any]:
        state = self.state()
        deployment = self.deployment()
        health, health_message = self.health()
        pods = self.pods()
        containers = []
        replicas = 0
        image = ""
        if deployment:
            containers = (
                deployment.get("manifest", {})
                .get("spec", {})
                .get("template", {})
                .get("spec", {})
                .get("containers", [])
            )
            replicas = int(deployment.get("manifest", {}).get("spec", {}).get("replicas", 0))
            image = str(containers[0].get("image", "")) if containers else ""
        return {
            "cluster_name": state.get("cluster_name", self.settings.cluster_name),
            "namespace": state.get("namespace", self.settings.namespace),
            "health": health,
            "health_message": health_message,
            "deployment": {
                "name": deployment.get("name") if deployment else self.settings.app_name,
                "exists": deployment is not None,
                "image": image,
                "replicas": replicas,
                "ready_replicas": self.ready_replicas(),
                "pods": len(pods),
            },
            "pods": pods,
            "resource_counts": self.resource_counts(),
            "last_applied_revision": state.get("last_applied_revision", ""),
            "last_failed_revision": state.get("last_failed_revision", ""),
            "last_sync_at": state.get("last_sync_at", ""),
            "last_sync_status": state.get("last_sync_status", "none"),
            "last_sync_message": state.get("last_sync_message", ""),
            "events": state.get("events", [])[-12:],
        }

    def resource_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for obj in self.state().get("objects", {}).values():
            kind = str(obj.get("kind", "Unknown"))
            counts[kind] = counts.get(kind, 0) + 1
        return counts

    def resources(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for key, obj in self.state().get("objects", {}).items():
            kind = obj.get("kind", "")
            name = obj.get("name", "")
            status = obj.get("status", {})
            items.append(
                {
                    "key": key,
                    "kind": kind,
                    "name": name,
                    "status": status,
                    "revision": obj.get("applied_revision", ""),
                    "namespace": obj.get("manifest", {}).get("metadata", {}).get("namespace", self.settings.namespace),
                }
            )
        return sorted(items, key=lambda item: (item["kind"], item["name"]))

    def events(self, limit: int = 30) -> list[dict[str, Any]]:
        return list(reversed(self.state().get("events", [])[-limit:]))

    # ------------------------------------------------------------------
    # Imperative drift paths (used by the demo, never by the reconciler)
    # ------------------------------------------------------------------
    def scale_deployment(self, replicas: int, *, actor: str = "manual") -> dict[str, Any]:
        if replicas < 0 or replicas > 20:
            raise ValueError("replicas must be between 0 and 20")
        with _STATE_LOCK:
            state = self.state()
            deployment = None
            key = None
            for candidate_key, obj in state.get("objects", {}).items():
                if obj.get("kind") == "Deployment":
                    deployment = obj
                    key = candidate_key
                    break
            if deployment is None:
                raise ValueError("No Deployment exists in the cluster")
            name = deployment.get("name")
            deployment["manifest"]["spec"]["replicas"] = replicas
            pods = [pod for pod in state.get("pods", []) if pod.get("deployment") != name]
            image = self.live_image()
            suffix = _pod_suffix(image or name)
            for index in range(replicas):
                pods.append(
                    {
                        "name": f"{name}-{suffix}-{index}",
                        "deployment": name,
                        "image": image,
                        "ready": True,
                        "phase": "Running",
                        "restarts": 0,
                        "node": self.settings.node_name,
                        "started_at": utc_iso(),
                    }
                )
            state["pods"] = pods
            deployment.setdefault("status", {})
            deployment["status"]["replicas"] = replicas
            deployment["status"]["readyReplicas"] = replicas
            deployment["status"]["availableReplicas"] = replicas
            state["objects"][key] = deployment
            self._event(
                state,
                "drift",
                f"Out-of-band scale to {replicas} replicas by {actor}",
                replicas=replicas,
                actor=actor,
            )
            self._save(state)
        return {"deployment": name, "replicas": replicas}

    def delete_object(self, kind: str, name: str, *, actor: str = "manual") -> bool:
        with _STATE_LOCK:
            state = self.state()
            key = f"{kind}/{name}"
            if key not in state.get("objects", {}):
                return False
            obj = state["objects"].pop(key)
            if obj.get("kind") == "Deployment":
                state["pods"] = [pod for pod in state.get("pods", []) if pod.get("deployment") != name]
            self._event(state, "drift", f"Out-of-band delete of {key} by {actor}", actor=actor)
            self._save(state)
            return True
