"""HTTP surface: portfolio serving, dashboard, JSON API, actions and CSP."""

from __future__ import annotations

from fastapi.testclient import TestClient

from deployflow.server import create_app


def make_client(settings):
    return TestClient(create_app(settings, start_watcher=False))


def test_health_dashboard_docs_and_security_headers(settings):
    with make_client(settings) as client:
        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.text == "ok"

        dashboard = client.get("/dashboard")
        assert dashboard.status_code == 200
        assert "DeployFlow" in dashboard.text
        assert dashboard.headers["content-security-policy"].startswith("default-src 'self'")
        assert dashboard.headers["x-content-type-options"] == "nosniff"
        assert dashboard.headers["x-frame-options"] == "DENY"

        docs = client.get("/api/docs")
        assert docs.status_code == 200
        assert "/api/pipeline/run" in docs.text
        assert "/api/events/stream" in docs.text

        version = client.get("/api/version").json()
        assert version["name"] == "deployflow"

        # Before any deployment the site shows the waiting room, not a 404.
        placeholder = client.get("/")
        assert placeholder.status_code == 200
        assert "waiting for its" in placeholder.text
        assert "/dashboard" in placeholder.text


def test_pipeline_api_deploys_and_serves_the_portfolio(settings):
    with make_client(settings) as client:
        response = client.post("/api/pipeline/run", json={"mode": "ci", "deploy": True})
        assert response.status_code == 200
        payload = response.json()
        assert payload["ok"] is True, payload.get("run", {}).get("error")
        assert payload["summary"]["health_status"] == "Healthy"
        tag = payload["summary"]["tag"]

        site = client.get("/")
        assert site.status_code == 200
        assert "Anjali Dewangan" in site.text
        assert "no-cache" in site.headers["cache-control"]

        pdf = client.get("/resume.pdf")
        assert pdf.status_code == 200
        assert pdf.content.startswith(b"%PDF-1.4")
        assert pdf.headers["content-type"] == "application/pdf"

        missing = client.get("/does-not-exist")
        assert missing.status_code == 404
        assert "404" in missing.text or "not found" in missing.text.lower()

        status = client.get("/api/status").json()
        assert status["application"]["sync_status"] == "Synced"
        assert status["application"]["live_image"].endswith(tag)
        assert status["registry"]["tag_count"] == 1

        tags = client.get("/api/registry/tags").json()
        assert tags["tags"][0]["tag"] == tag

        diff = client.get("/api/diff").json()
        assert diff["sync_status"] == "Synced"
        assert diff["diff"] == {}

        runs = client.get("/api/pipeline/runs").json()
        assert runs["latest"]["build_id"] == payload["run"]["build_id"]

        one = client.get(f"/api/pipeline/runs/{payload['run']['build_id']}")
        assert one.status_code == 200
        assert len(one.json()["stages"]) == 9
        assert client.get("/api/pipeline/runs/nope").status_code == 404

        events = client.get("/api/events").json()["events"]
        assert any(event["type"] == "pipeline.succeeded" for event in events)


def test_pr_pipeline_api_never_publishes(settings):
    with make_client(settings) as client:
        payload = client.post("/api/pipeline/run", json={"mode": "pr"}).json()
        assert payload["ok"] is True
        assert payload["run"]["status"] == "succeeded"
        assert payload["run"]["image"].get("published") is None
        assert client.get("/api/registry/tags").json()["tags"] == []


def test_drift_and_sync_api(settings):
    with make_client(settings) as client:
        assert client.post("/api/pipeline/run", json={"mode": "ci"}).json()["ok"] is True

        drift = client.post("/api/drift", json={"replicas": 5})
        assert drift.status_code == 200
        body = drift.json()
        assert body["application"]["sync_status"] == "OutOfSync"
        assert body["application"]["diff"]["replicas"] == {"desired": 2, "live": 5}

        synced = client.post("/api/sync").json()
        assert synced["ok"] is True
        assert synced["application"]["sync_status"] == "Synced"
        assert synced["application"]["replicas"]["live"] == 2

        delete = client.post("/api/drift", json={"delete_service": True})
        assert delete.status_code == 200
        assert delete.json()["application"]["diff"]["missing"]["desired"] == "Service/portfolio-svc"

        healed = client.post("/api/sync").json()
        assert healed["ok"] is True
        assert healed["application"]["sync_status"] == "Synced"

        rejected = client.post("/api/rollback", json={})
        assert rejected.status_code == 400
        assert "at least two releases" in rejected.json()["detail"]


def test_invalid_drift_request_is_rejected(settings):
    with make_client(settings) as client:
        assert client.post("/api/drift", json={"replicas": 99}).status_code == 422
        assert client.post("/api/drift", json={"replicas": -1}).status_code == 422
        assert client.post("/api/pipeline/run", json={"mode": "nope"}).status_code == 422
