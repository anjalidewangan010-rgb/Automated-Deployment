"""FastAPI server: live portfolio, GitOps dashboard, API and event stream."""

from __future__ import annotations

import json
import mimetypes
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.routing import APIRoute
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel, Field
from starlette.staticfiles import StaticFiles

from . import __version__
from .config import Settings, load_settings
from .events import EventLog
from .gitops import Reconciler
from .manifest_repo import ManifestRepo
from .pipeline import Pipeline, run_summary
from .registry import LocalRegistry, registry_stats
from .utils import ensure_within, human_ms, image_tag, read_json, utc_iso

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

_templates = Environment(
    loader=FileSystemLoader(str(TEMPLATE_DIR)),
    autoescape=select_autoescape(("html", "xml")),
    trim_blocks=True,
    lstrip_blocks=True,
)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "geolocation=(), camera=(), microphone=(), payment=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; font-src 'self'; connect-src 'self'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'"
    ),
}

PLACEHOLDER = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>DeployFlow · waiting for first deployment</title>
  <style>
    :root { color-scheme: dark; }
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center;
      background: #0a0b0a; color: #f3f0e8; font-family: "Segoe UI", system-ui, sans-serif; padding: 24px; }
    main { max-width: 580px; }
    .eyebrow { font-family: Consolas, monospace; font-size: 11px; letter-spacing: .16em;
      text-transform: uppercase; color: #a8ab9f; }
    h1 { font-size: clamp(2rem, 6vw, 3.2rem); line-height: 1.05; letter-spacing: -.04em; margin: 18px 0 0; }
    h1 em { font-family: Georgia, serif; color: #d6ff5f; font-weight: 400; }
    p { color: #a8ab9f; line-height: 1.7; }
    code { background: #141712; border: 1px solid #2a2e27; border-radius: 6px; padding: 2px 7px;
      color: #d6ff5f; font-family: Consolas, monospace; font-size: .88em; }
    .actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 26px; }
    a { display: inline-flex; min-height: 46px; align-items: center; padding: 0 20px; border-radius: 999px;
      text-decoration: none; font-weight: 600; font-size: .9rem; }
    .primary { background: #d6ff5f; color: #0a0b0a; }
    .ghost { border: 1px solid #34382f; color: #f3f0e8; }
  </style>
</head>
<body>
  <main>
    <p class="eyebrow">● DeployFlow · cluster is ready</p>
    <h1>The pipeline is waiting for its <em>first deployment.</em></h1>
    <p>Run <code>python -m deployflow pipeline</code> (or click <strong>Run pipeline</strong> in the dashboard)
       to build the site, publish an immutable image, promote the manifest and reconcile the cluster.</p>
    <div class="actions">
      <a class="primary" href="/dashboard">Open DeployFlow dashboard</a>
      <a class="ghost" href="/healthz">Check health</a>
    </div>
  </main>
</body>
</html>
"""


class DriftRequest(BaseModel):
    replicas: int = Field(default=5, ge=0, le=20)
    delete_service: bool = False


class RollbackRequest(BaseModel):
    revision: str | None = None


class PipelineRequest(BaseModel):
    mode: str = Field(default="ci", pattern="^(ci|pr)$")
    deploy: bool = True


def _site_url(settings: Settings) -> str:
    host = "127.0.0.1" if settings.host in {"0.0.0.0", "::"} else settings.host
    return f"http://{host}:{settings.port}"


def _cache_header(path: Path) -> str:
    name = path.name
    if path.suffix.lower() in {".html", ""}:
        return "no-cache, must-revalidate"
    if path.suffix.lower() in {".css", ".js", ".svg", ".png", ".webp", ".ico"}:
        parts = name.rsplit(".", 2)
        if len(parts) >= 3 and len(parts[-2]) == 10 and all(c in "0123456789abcdef" for c in parts[-2]):
            return "public, max-age=31536000, immutable"
    if path.suffix.lower() == ".pdf":
        return "public, max-age=3600"
    return "public, max-age=300"


def create_app(settings: Settings | None = None, *, start_watcher: bool | None = None) -> FastAPI:
    settings = settings or load_settings()
    repo = ManifestRepo(settings)
    cluster_registry = LocalRegistry(settings)
    reconciler = Reconciler(settings, repo=repo, registry=cluster_registry)
    events = EventLog(settings.events_file)
    pipeline = Pipeline(
        settings, registry=cluster_registry, repo=repo, reconciler=reconciler, events=events
    )
    should_watch = settings.auto_sync if start_watcher is None else start_watcher

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings.ensure()
        if settings.profile_file.exists():
            repo.ensure()
        stop_event = threading.Event()
        thread: threading.Thread | None = None
        if should_watch:
            thread = threading.Thread(
                target=reconciler.watch,
                args=(stop_event,),
                name="deployflow-reconciler",
                daemon=True,
            )
            thread.start()
        app.state.stop_event = stop_event
        try:
            yield
        finally:
            stop_event.set()
            if thread:
                thread.join(timeout=2)

    app = FastAPI(
        title="DeployFlow",
        version=__version__,
        description="A Python GitOps delivery platform for a project showcase portfolio.",
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.reconciler = reconciler
    app.state.pipeline = pipeline
    app.state.registry = cluster_registry
    app.state.events = events

    app.mount("/dashboard/assets", StaticFiles(directory=str(STATIC_DIR)), name="dashboard-assets")

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path.startswith(("/api", "/dashboard")) or request.url.path in {"/healthz", "/livez"}:
            response.headers.setdefault("Cache-Control", "no-store")
        if request.headers.get("x-forwarded-proto") == "https":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------
    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok", headers={"Cache-Control": "no-store"})

    @app.get("/livez", response_class=PlainTextResponse)
    def livez() -> PlainTextResponse:
        status = reconciler.status()
        return PlainTextResponse(status["health_status"], headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------------
    # Dashboard
    # ------------------------------------------------------------------
    @app.get("/dashboard", response_class=HTMLResponse)
    @app.get("/dashboard/", response_class=HTMLResponse)
    def dashboard(request: Request) -> HTMLResponse:
        template = _templates.get_template("dashboard.html")
        html = template.render(
            version=__version__,
            app_name=settings.app_name,
            site_url=_site_url(settings),
            poll_interval=settings.poll_interval,
        )
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/api/docs", response_class=HTMLResponse)
    def api_docs() -> HTMLResponse:
        descriptions = {
            "/api/status": "Application, cluster, registry and latest pipeline snapshot",
            "/api/application": "GitOps application state including resources and pods",
            "/api/diff": "Desired-versus-live difference used by the reconciler",
            "/api/pipeline/runs": "Recent pipeline runs and the latest summary",
            "/api/pipeline/runs/{build_id}": "Full stage log and artifacts for one run",
            "/api/registry/tags": "Immutable image tags and registry statistics",
            "/api/events": "Recent activity events",
            "/api/version": "Platform name and version",
            "/api/sync": "Reconcile the cluster with the manifest repository",
            "/api/drift": "Scale or delete a live object out of band",
            "/api/rollback": "Revert the manifest to a previous image and reconcile",
            "/api/pipeline/run": "Run the full build, publish, promote and sync pipeline",
            "/api/events/stream": "Server-sent event stream of delivery activity",
        }
        routes = []
        for route in app.routes:
            if not isinstance(route, APIRoute) or not route.path.startswith("/api") or route.path == "/api/docs":
                continue
            methods = sorted(
                route.methods - {"HEAD", "OPTIONS"},
                key=lambda method: {"GET": 0, "POST": 1}.get(method, 9),
            )
            if not methods:
                continue
            routes.append(
                {
                    "path": route.path,
                    "methods": methods,
                    "summary": descriptions.get(route.path) or route.name.replace("_", " ").title(),
                }
            )
        routes.sort(key=lambda item: item["path"])
        template = _templates.get_template("api.html")
        return HTMLResponse(template.render(routes=routes, version=__version__))

    # ------------------------------------------------------------------
    # API: read
    # ------------------------------------------------------------------
    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        app_status = reconciler.status()
        latest = pipeline.latest_run()
        runs = pipeline.runs(6)
        return {
            "application": app_status,
            "cluster": app_status["cluster"],
            "pipeline": {"latest": run_summary(latest), "recent": runs, "total": len(pipeline.runs(100))},
            "registry": registry_stats(cluster_registry),
            "events": events.latest(8),
            "site_url": _site_url(settings),
            "server_time": utc_iso(),
            "version": __version__,
        }

    @app.get("/api/application")
    def api_application() -> dict[str, Any]:
        status = reconciler.status()
        return {
            "application": status,
            "resources": status["resources"],
            "pods": status["pods"],
            "revisions": status["revisions"],
            "history": status["history"],
        }

    @app.get("/api/diff")
    def api_diff() -> dict[str, Any]:
        status = reconciler.status()
        return {
            "sync_status": status["sync_status"],
            "health_status": status["health_status"],
            "diff": status["diff"],
            "message": status["message"],
        }

    @app.get("/api/pipeline/runs")
    def api_pipeline_runs() -> dict[str, Any]:
        return {"runs": pipeline.runs(20), "latest": run_summary(pipeline.latest_run())}

    @app.get("/api/pipeline/runs/{build_id}")
    def api_pipeline_run(build_id: str) -> dict[str, Any]:
        run = pipeline.load_run(build_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Unknown pipeline run: {build_id}")
        return run

    @app.get("/api/registry/tags")
    def api_registry_tags() -> dict[str, Any]:
        return {"stats": registry_stats(cluster_registry), "tags": cluster_registry.tags()}

    @app.get("/api/events")
    def api_events(limit: int = 50) -> dict[str, Any]:
        return {"events": events.latest(max(1, min(limit, 200)))}

    @app.get("/api/version")
    def api_version() -> dict[str, str]:
        return {"name": "deployflow", "version": __version__}

    # ------------------------------------------------------------------
    # API: actions
    # ------------------------------------------------------------------
    @app.post("/api/sync")
    def api_sync() -> dict[str, Any]:
        operation = reconciler.sync(trigger="manual")
        return {"ok": operation.get("phase") == "Succeeded", "operation": operation, "application": reconciler.status()}

    @app.post("/api/drift")
    def api_drift(body: DriftRequest) -> dict[str, Any]:
        if body.delete_service:
            deleted = reconciler.cluster.delete_object("Service", "portfolio-svc", actor="api")
            if not deleted:
                raise HTTPException(status_code=404, detail="Service portfolio-svc does not exist")
            message = "Deleted Service/portfolio-svc out of band"
        else:
            try:
                reconciler.cluster.scale_deployment(body.replicas, actor="api")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            message = f"Scaled Deployment/portfolio-web to {body.replicas} replicas out of band"
        events.emit("drift.injected", message, actor="operator")
        status = reconciler.status()
        return {"ok": True, "message": message, "application": status}

    @app.post("/api/rollback")
    def api_rollback(body: RollbackRequest) -> dict[str, Any]:
        try:
            result = reconciler.rollback(body.revision)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": result.get("sync", {}).get("phase") == "Succeeded",
            "rollback": {key: value for key, value in result.items() if key != "sync"},
            "operation": result.get("sync", {}),
            "application": reconciler.status(),
        }

    @app.post("/api/pipeline/run")
    def api_pipeline_run(body: PipelineRequest | None = None) -> dict[str, Any]:
        request_body = body or PipelineRequest()
        run = pipeline.run(mode=request_body.mode, deploy=request_body.deploy, trigger="dashboard")
        return {
            "ok": run.get("status") == "succeeded",
            "run": run,
            "summary": run_summary(run),
            "application": reconciler.status(),
        }

    # ------------------------------------------------------------------
    # SSE stream
    # ------------------------------------------------------------------
    @app.get("/api/events/stream")
    def api_event_stream() -> StreamingResponse:
        initial = events.list(limit=1)
        last_seq = int(initial[-1]["seq"]) if initial else 0

        def generator():  # type: ignore[no-untyped-def]
            nonlocal last_seq
            yield ": connected to deployflow events\n\n"
            for _ in range(450):
                for event in events.list(after_seq=last_seq, limit=50):
                    last_seq = int(event["seq"])
                    yield f"data: {json.dumps(event)}\n\n"
                yield ": heartbeat\n\n"
                time.sleep(max(1.0, settings.poll_interval))
            yield "data: {\"type\":\"stream.end\",\"message\":\"Reconnect to continue\"}\n\n"

        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ------------------------------------------------------------------
    # Live portfolio (NGINX stand-in)
    # ------------------------------------------------------------------
    @app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def site_root(request: Request):  # type: ignore[no-untyped-def]
        return _serve_site(request, "")

    @app.api_route("/{path:path}", methods=["GET", "HEAD"])
    def site_path(path: str, request: Request):  # type: ignore[no-untyped-def]
        return _serve_site(request, path)

    def _serve_site(request: Request, requested: str):  # type: ignore[no-untyped-def]
        release = reconciler.active_release()
        if release is None:
            return HTMLResponse(PLACEHOLDER, status_code=200, headers={"Cache-Control": "no-store"})

        clean = requested.strip("/")
        if not clean:
            target = release / "index.html"
        else:
            target = (release / clean).resolve()
            if not ensure_within(target, release):
                return HTMLResponse("Forbidden", status_code=403)
            if target.is_dir():
                target = target / "index.html"

        if target.is_file():
            media_type, _ = mimetypes.guess_type(str(target))
            return FileResponse(
                target,
                media_type=media_type,
                headers={"Cache-Control": _cache_header(target)},
            )

        not_found = release / "404.html"
        if not_found.exists():
            return FileResponse(
                not_found,
                status_code=404,
                media_type="text/html",
                headers={"Cache-Control": "no-cache"},
            )
        return HTMLResponse("<h1>404</h1><p>Page not found.</p>", status_code=404)

    return app


app = create_app()
