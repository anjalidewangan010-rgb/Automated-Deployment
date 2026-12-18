"""Pipeline stage contract: PR validation, publish-only and full delivery."""

from __future__ import annotations

from deployflow.pipeline import Pipeline, run_summary


def stage_map(run):
    return {stage["key"]: stage for stage in run["stages"]}


def test_pr_mode_stops_before_publishing(pipeline):
    run = pipeline.run(mode="pr", trigger="test")
    assert run["status"] == "succeeded"
    assert run["mode"] == "pr"

    stages = stage_map(run)
    assert stages["checkout"]["status"] == "success"
    assert stages["build"]["status"] == "success"
    assert stages["validate"]["status"] == "success"
    assert stages["image"]["status"] == "success"
    assert stages["scan"]["status"] == "success"
    for key in ("push", "promote", "sync", "verify"):
        assert stages[key]["status"] == "skipped"
    assert pipeline.registry.tags() == []
    assert pipeline.repo.current_tag() == "bootstrap"


def test_no_deploy_publishes_without_promoting(pipeline):
    run = pipeline.run(deploy=False, trigger="test")
    assert run["status"] == "succeeded"
    stages = stage_map(run)
    assert stages["push"]["status"] == "success"
    for key in ("promote", "sync", "verify"):
        assert stages[key]["status"] == "skipped"

    assert pipeline.registry.exists(run["tag"])
    assert pipeline.repo.current_tag() == "bootstrap"
    assert pipeline.reconciler.status()["live_image"] == ""


def test_full_pipeline_promotes_and_reconciles(pipeline):
    run = pipeline.run(trigger="test")
    assert run["status"] == "succeeded", run.get("error")
    stages = stage_map(run)
    assert all(stage["status"] == "success" for stage in stages.values())
    assert run["image"]["published"] is True
    assert run["manifest"]["commit"]
    assert run["sync"]["phase"] == "Succeeded"
    assert run["verification"]["healthy"] is True

    assert pipeline.repo.current_tag() == run["tag"]
    assert pipeline.registry.exists(run["tag"])
    assert pipeline.reconciler.status()["live_image"].endswith(run["tag"])

    latest = pipeline.latest_run()
    assert latest["build_id"] == run["build_id"]
    summary = run_summary(latest)
    assert summary["status"] == "succeeded"
    assert summary["health_status"] == "Healthy"
    assert len(pipeline.runs()) == 1


def test_build_ids_are_monotonic(pipeline):
    first = pipeline.run(mode="pr", trigger="test")
    second = pipeline.run(mode="pr", trigger="test")
    assert first["build_id"] != second["build_id"]
    assert int(second["build_id"].split(".")[-1]) == int(first["build_id"].split(".")[-1]) + 1
    assert len(pipeline.runs()) == 2


def test_unknown_run_is_not_found(pipeline):
    assert pipeline.load_run("../../etc/passwd") is None
    assert pipeline.load_run("20260101.999") is None
