"""GitOps reconciliation: drift detection, self-heal and rollback."""

from __future__ import annotations

from deployflow.gitops import Reconciler


def test_two_deployments_are_synced_and_healthy(deployed):
    pipeline, first, second = deployed
    reconciler = pipeline.reconciler
    status = reconciler.status()

    assert status["sync_status"] == "Synced"
    assert status["health_status"] == "Healthy"
    assert status["live_image"].endswith(second["tag"])
    assert status["replicas"]["live"] == 2
    assert len(status["pods"]) == 2
    assert len(reconciler.registry.tags()) == 2
    assert first["tag"] != second["tag"]
    assert len(status["history"]) == 2


def test_drift_is_detected_then_self_healed(deployed):
    pipeline, _, _ = deployed
    reconciler = pipeline.reconciler

    reconciler.cluster.scale_deployment(5, actor="test")
    drifted = reconciler.status()
    assert drifted["sync_status"] == "OutOfSync"
    assert drifted["diff"]["replicas"] == {"desired": 2, "live": 5}
    assert drifted["replicas"]["live"] == 5
    assert len(drifted["pods"]) == 5

    operation = reconciler.sync(trigger="test")
    assert operation["phase"] == "Succeeded"
    healed = reconciler.status()
    assert healed["sync_status"] == "Synced"
    assert healed["replicas"]["live"] == 2
    assert len(healed["pods"]) == 2


def test_missing_object_is_restored(deployed):
    pipeline, _, _ = deployed
    reconciler = pipeline.reconciler
    assert reconciler.cluster.delete_object("Service", "portfolio-svc", actor="test") is True

    drifted = reconciler.status()
    assert drifted["sync_status"] == "OutOfSync"
    assert "Service/portfolio-svc" in drifted["diff"]["missing"]["desired"]

    operation = reconciler.sync(trigger="test")
    assert operation["phase"] == "Succeeded"
    assert reconciler.cluster.get_object("Service", "portfolio-svc") is not None
    assert reconciler.status()["sync_status"] == "Synced"


def test_extra_object_is_pruned(deployed):
    pipeline, _, _ = deployed
    reconciler = pipeline.reconciler
    manifests = reconciler.repo.manifests()
    manifests.append(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "rogue-config", "namespace": "portfolio"},
            "data": {"injected": "true"},
        }
    )
    reconciler.cluster.apply(manifests, reconciler.repo.head_sha())

    drifted = reconciler.status()
    assert drifted["sync_status"] == "OutOfSync"
    assert "ConfigMap/rogue-config" in drifted["diff"]["prune"]["live"]

    operation = reconciler.sync(trigger="test")
    assert operation["phase"] == "Succeeded"
    assert operation.get("pruned", 0) >= 1
    assert reconciler.cluster.get_object("ConfigMap", "rogue-config") is None
    assert reconciler.status()["sync_status"] == "Synced"


def test_rollback_restores_the_previous_release(deployed):
    pipeline, first, second = deployed
    reconciler = pipeline.reconciler

    result = reconciler.rollback()
    assert result["tag"] == first["tag"]
    assert result["restored_from"]
    assert result["sync"]["phase"] == "Succeeded"
    assert result["sync"]["trigger"] == "rollback"

    status = reconciler.status()
    assert status["sync_status"] == "Synced"
    assert status["health_status"] == "Healthy"
    assert status["live_image"].endswith(first["tag"])
    assert status["tag"] == first["tag"]


def test_rollback_requires_two_releases(pipeline):
    first = pipeline.run(trigger="test")
    assert first["status"] == "succeeded"

    try:
        pipeline.reconciler.rollback()
    except ValueError as exc:
        assert "at least two releases" in str(exc)
    else:  # pragma: no cover - explicit failure path
        raise AssertionError("rollback should not invent a target")


def test_sync_rejects_image_missing_from_registry(pipeline):
    pipeline.repo.ensure()
    pipeline.repo.promote_image("20260101.9-deadbee", source_sha="d" * 40, build_id="20260101.9")
    operation = pipeline.reconciler.sync(trigger="test")

    assert operation["phase"] == "Failed"
    assert "not present in the local registry" in operation["message"]
    status = pipeline.reconciler.status()
    assert status["sync_status"] == "OutOfSync"
    assert status["last_sync_status"] == "failed"
    assert status["health_status"] == "Degraded"


def test_reconciler_verify_reports_release(pipeline):
    run = pipeline.run(trigger="test")
    assert run["status"] == "succeeded"
    verification = pipeline.reconciler.verify()
    assert verification["healthy"] is True
    assert verification["sync_status"] == "Synced"
    assert verification["index_present"] is True
    assert verification["release"]
