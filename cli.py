"""Command-line interface for DeployFlow."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__
from .config import Settings, require_project
from .gitops import Reconciler
from .manifest_repo import ManifestRepo
from .pipeline import Pipeline, run_summary
from .registry import LocalRegistry, registry_stats
from .security import run_validations
from .sitegen import build_site
from .utils import human_ms

console = Console()
STATUS_STYLE = {
    "success": "bold green",
    "succeeded": "bold green",
    "failed": "bold red",
    "running": "bold yellow",
    "pending": "dim",
    "skipped": "dim",
    "Synced": "bold green",
    "Healthy": "bold green",
    "OutOfSync": "bold yellow",
    "Progressing": "bold yellow",
    "Degraded": "bold red",
    "Missing": "bold red",
}
SEVERITY_STYLE = {"error": "bold red", "warning": "yellow", "info": "cyan"}
SERVICE_COLORS = {
    "pipeline": "cyan",
    "image": "magenta",
    "promote": "blue",
    "sync": "yellow",
    "verify": "green",
    "drift": "orange3",
}


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------
def _add_common(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    default: Any = argparse.SUPPRESS if suppress else None
    parser.add_argument("--project", type=Path, default=default, help="Project root (default: current directory)")
    parser.add_argument("--home", type=Path, default=default, help="State directory (default: <project>/.deployflow)")
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="Emit machine-readable JSON",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deployflow",
        description="A Python GitOps delivery platform for the portfolio site.",
    )
    parser.add_argument("--version", action="version", version=f"DeployFlow {__version__}")
    _add_common(parser)

    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        child = sub.add_parser(name, help=help_text, description=help_text)
        _add_common(child, suppress=True)
        return child

    init = command("init", "Create runtime state, bootstrap the manifest repository and build the site")
    init.add_argument("--no-build", action="store_true", help="Skip the initial site build")

    build = command("build", "Build the static portfolio site")
    build.add_argument("--output", type=Path, help="Output directory (default: state/dist)")
    build.add_argument("--tag", default="", help="Tag to embed in build metadata")

    validate = command("validate", "Run every local validation gate")
    validate.add_argument("--site", type=Path, help="Existing site directory to validate (builds if omitted)")
    validate.add_argument("--warnings-as-errors", action="store_true")

    pipeline = command("pipeline", "Run the full CI/CD pipeline")
    pipeline.add_argument("--mode", choices=("ci", "pr"), default="ci", help="PR mode stops before publishing")
    pipeline.add_argument("--no-deploy", action="store_true", help="Publish the image but skip promotion and sync")
    pipeline.add_argument("--logs", action="store_true", help="Print every stage log")

    deploy = command("deploy", "Build, publish, promote and reconcile (shortcut for pipeline)")
    deploy.add_argument("--mode", choices=("ci", "pr"), default="ci")
    deploy.add_argument("--logs", action="store_true")

    command("sync", "Reconcile the cluster with the manifest repository")
    command("status", "Show application, cluster, registry and pipeline status")
    command("registry", "List immutable image tags in the local registry")

    drift = command("drift", "Inject out-of-band drift to demonstrate self-healing")
    drift.add_argument("--replicas", type=int, default=5, help="Scale the live deployment to this many replicas")
    drift.add_argument("--delete-service", action="store_true", help="Delete Service/portfolio-svc instead of scaling")

    rollback = command("rollback", "Revert the manifest to a previous image and reconcile")
    rollback.add_argument("--revision", help="Manifest commit SHA to restore (default: previous image commit)")

    serve = command("serve", "Serve the portfolio and the DeployFlow dashboard")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)

    demo = command("demo", "Run a deployment, then serve the site and dashboard")
    demo.add_argument("--host", default=None)
    demo.add_argument("--port", type=int, default=None)
    demo.add_argument("--skip-pipeline", action="store_true", help="Serve the current state without deploying")

    destroy = command("destroy", "Delete all local runtime state (never touches source files)")
    destroy.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")

    return parser


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _settings(args: argparse.Namespace) -> Settings:
    project = getattr(args, "project", None) or Path.cwd()
    home = getattr(args, "home", None)
    settings = Settings(project_dir=project, data_dir=home, auto_sync=False)
    return settings


def _json_enabled(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False))


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


def _status_text(value: str) -> Text:
    return Text(value or "unknown", style=STATUS_STYLE.get(value, "white"))


def _exit_for_run(run: dict[str, Any]) -> int:
    return 0 if run.get("status") == "succeeded" else 1


def _print_run(run: dict[str, Any], *, logs: bool = False) -> None:
    status = str(run.get("status", ""))
    title = (
        f"Pipeline {run.get('build_id', '')} · {str(run.get('mode', '')).upper()} · "
        f"{status.upper()}"
    )
    console.print()
    console.print(Panel(title, style=STATUS_STYLE.get(status, "white"), expand=False))

    source = run.get("source", {})
    image = run.get("image", {})
    sync = run.get("sync", {})
    manifest = run.get("manifest", {})
    console.print(
        f"[dim]commit[/] {source.get('short_sha', '')}  "
        f"[dim]tag[/] {run.get('tag', '')}  "
        f"[dim]trigger[/] {run.get('trigger', '')}  "
        f"[dim]duration[/] {human_ms(run.get('duration_ms', 0))}"
    )
    if image:
        console.print(
            f"[dim]image[/] {image.get('tag', '')}  "
            f"[dim]digest[/] {image.get('digest', '')}  "
            f"[dim]size[/] {image.get('size_mb', 0)} MB"
        )
    if manifest:
        console.print(
            f"[dim]manifest[/] {manifest.get('short_commit', '')}  "
            f"[dim]image[/] {manifest.get('image', '')}"
        )
    if sync:
        console.print(
            f"[dim]sync[/] {sync.get('sync_status', '')}  "
            f"[dim]health[/] {sync.get('health_status', '')}  "
            f"[dim]revision[/] {str(sync.get('revision', ''))[:7]}"
        )

    table = Table(box=None, pad_edge=False, show_header=True, header_style="bold dim")
    table.add_column("#", justify="right", width=2)
    table.add_column("Stage", min_width=22)
    table.add_column("Status", width=10)
    table.add_column("Duration", justify="right", width=10)
    table.add_column("Detail", overflow="fold")
    for index, stage in enumerate(run.get("stages", []), start=1):
        stage_status = str(stage.get("status", ""))
        detail = stage.get("logs", [""])[-1] if stage.get("logs") else ""
        table.add_row(
            str(index),
            stage.get("name", ""),
            Text(stage_status, style=STATUS_STYLE.get(stage_status, "white")),
            human_ms(stage.get("duration_ms", 0)) if stage.get("duration_ms") else "—",
            detail,
        )
    console.print(table)

    if run.get("error"):
        console.print(f"[bold red]Error:[/] {run['error']}")

    if logs:
        for stage in run.get("stages", []):
            body = "\n".join(stage.get("logs", [])) or "(no output)"
            console.print(
                Panel(
                    body,
                    title=f"{stage.get('name', '')} · {stage.get('status', '')}",
                    border_style=STATUS_STYLE.get(str(stage.get("status")), "dim"),
                    expand=False,
                )
            )
    console.print()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def cmd_init(args: argparse.Namespace) -> int:
    settings = _settings(args)
    require_project(settings)
    settings.ensure()
    repo = ManifestRepo(settings)
    repo.ensure()
    result = None
    if not args.no_build:
        result = build_site(settings)
    payload = {
        "ok": True,
        "project": str(settings.project_dir),
        "state": str(settings.data),
        "manifest_repo": str(settings.manifest_repo_dir),
        "manifest_revision": repo.head_sha(),
        "site": result.to_dict() if result else None,
    }
    if _json_enabled(args):
        _emit_json(payload)
        return 0

    console.print(Panel.fit("[bold]DeployFlow initialized[/]", border_style="green"))
    table = Table(box=None, show_header=False, pad_edge=False)
    table.add_column(style="dim", width=20)
    table.add_column()
    table.add_row("Project", str(settings.project_dir))
    table.add_row("State", str(settings.data))
    table.add_row("Manifest repo", str(settings.manifest_repo_dir))
    table.add_row("Manifest HEAD", repo.head_sha()[:12])
    if result:
        table.add_row("Site", f"{result.files} files · {result.bytes / 1024:.1f} KB")
        table.add_row("Content hash", f"sha256:{result.content_hash[:16]}…")
    console.print(table)
    console.print("\n[dim]Next:[/] python -m deployflow pipeline  [dim]or[/]  python -m deployflow demo")
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    settings = _settings(args)
    output = args.output or settings.dist_dir
    result = build_site(settings, output, tag=args.tag)
    payload = {"ok": True, **result.to_dict()}
    if _json_enabled(args):
        _emit_json(payload)
        return 0
    console.print(
        Panel.fit(
            f"[bold green]Site built[/] · {result.files} files · "
            f"{result.bytes / 1024:.1f} KB · {human_ms(result.duration_ms)}",
            border_style="green",
        )
    )
    console.print(f"[dim]output[/] {result.output_dir}")
    console.print(f"[dim]content hash[/] sha256:{result.content_hash[:20]}…")
    console.print(f"[dim]assets[/] {len(result.asset_map)} fingerprinted")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    settings = _settings(args)
    require_project(settings)
    site = args.site
    if site is None:
        site = settings.dist_dir
        if not site.exists():
            console.print("[dim]Building site before validation…[/]")
            build_site(settings)
    if not Path(site).exists():
        console.print(f"[red]Site directory not found:[/] {site}")
        return 1

    report = run_validations(settings, Path(site))
    payload = {"ok": report.ok and not (args.warnings_as_errors and report.warnings), "site": str(site), **report.summary()}
    if _json_enabled(args):
        _emit_json(payload)
        return 0 if payload["ok"] else 1

    table = Table(box=None, header_style="bold dim")
    table.add_column("Severity", width=9)
    table.add_column("Rule", width=24)
    table.add_column("Finding")
    for finding in report.findings:
        table.add_row(
            Text(finding.severity.upper(), style=SEVERITY_STYLE.get(finding.severity, "white")),
            finding.rule,
            finding.message + (f" [dim]({finding.path})[/]" if finding.path else ""),
        )
    if report.findings:
        console.print(table)
    else:
        console.print("[green]No findings.[/]")
    console.print(
        f"\n[bold]{len(report.errors)}[/] error(s) · [yellow]{len(report.warnings)}[/] warning(s)"
    )
    if report.ok and not (args.warnings_as_errors and report.warnings):
        console.print("[bold green]All validation gates passed.[/]")
        return 0
    console.print("[bold red]Validation failed.[/]")
    return 1


def _execute_pipeline(args: argparse.Namespace, *, deploy: bool) -> int:
    settings = _settings(args)
    require_project(settings)
    pipeline = Pipeline(settings)
    if _json_enabled(args):
        run = pipeline.run(mode=args.mode, deploy=deploy, trigger="cli")
        _emit_json(run)
        return _exit_for_run(run)

    with console.status("[bold green]Running DeployFlow pipeline…[/]", spinner="dots"):
        run = pipeline.run(mode=args.mode, deploy=deploy, trigger="cli")
    _print_run(run, logs=args.logs)
    return _exit_for_run(run)


def cmd_pipeline(args: argparse.Namespace) -> int:
    return _execute_pipeline(args, deploy=not args.no_deploy)


def cmd_deploy(args: argparse.Namespace) -> int:
    return _execute_pipeline(args, deploy=True)


def cmd_sync(args: argparse.Namespace) -> int:
    settings = _settings(args)
    require_project(settings)
    reconciler = Reconciler(settings)
    operation = reconciler.sync(trigger="cli")
    ok = operation.get("phase") == "Succeeded"
    if _json_enabled(args):
        _emit_json({"ok": ok, "operation": operation, "application": reconciler.status()})
        return 0 if ok else 1

    style = "green" if ok else "red"
    console.print(
        Panel.fit(
            f"[bold {style}]Sync {operation.get('phase', '')}[/] · "
            f"{operation.get('sync_status', '')} · {operation.get('health_status', '')}",
            border_style=style,
        )
    )
    table = Table(box=None, show_header=False, pad_edge=False)
    table.add_column(style="dim", width=18)
    table.add_column()
    table.add_row("Revision", operation.get("revision", "")[:12])
    table.add_row("Image", operation.get("image_tag", ""))
    table.add_row("Trigger", operation.get("trigger", ""))
    table.add_row("Duration", human_ms(operation.get("duration_ms", 0)))
    table.add_row("Message", operation.get("message", ""))
    console.print(table)
    return 0 if ok else 1


def cmd_status(args: argparse.Namespace) -> int:
    settings = _settings(args)
    reconciler = Reconciler(settings)
    status = reconciler.status()
    pipeline = Pipeline(settings)
    latest = pipeline.latest_run()
    registry = LocalRegistry(settings)
    repo = ManifestRepo(settings)
    payload = {
        "application": status,
        "pipeline": run_summary(latest),
        "registry": registry_stats(registry),
        "manifest": repo.status(),
    }
    if _json_enabled(args):
        _emit_json(payload)
        return 0

    sync = status["sync_status"]
    health = status["health_status"]
    console.print()
    console.print(
        Panel.fit(
            f"[bold]{status['name']}[/] [dim]· namespace[/] {status['namespace']}\n"
            f"{_status_text(sync)}  {_status_text(health)}  "
            f"[dim]{status['message']}[/]",
            border_style="green" if sync == "Synced" and health == "Healthy" else "yellow",
        )
    )

    table = Table(box=None, show_header=False, pad_edge=False)
    table.add_column(style="dim", width=22)
    table.add_column()
    table.add_row("Git revision", status["revision"][:12])
    table.add_row("Desired image", status["desired_image"])
    table.add_row("Live image", status["live_image"] or "—")
    table.add_row("Replicas", f"{status['ready_replicas']}/{status['desired_replicas']} ready")
    table.add_row("Pods", str(len(status["pods"])))
    table.add_row("Last sync", status["last_synced_at"] or "never")
    table.add_row("Resources", ", ".join(f"{k} {v}" for k, v in sorted(status["cluster"]["resource_counts"].items())) or "—")
    console.print(table)

    if status["diff"]:
        console.print("\n[bold yellow]Drift[/]")
        for key, value in status["diff"].items():
            if isinstance(value, dict):
                console.print(f"  [dim]{key}:[/] desired {value.get('desired')} · live {value.get('live')}")

    console.print("\n[bold]Recent syncs[/]")
    history = status["history"][:6]
    if history:
        sync_table = Table(box=None, header_style="bold dim")
        sync_table.add_column("When", width=20)
        sync_table.add_column("Revision", width=10)
        sync_table.add_column("Tag", min_width=20)
        sync_table.add_column("Phase", width=10)
        sync_table.add_column("Health", width=12)
        for item in history:
            sync_table.add_row(
                item.get("finished_at", item.get("started_at", "")),
                str(item.get("short_revision", ""))[:7],
                item.get("image_tag", ""),
                Text(item.get("phase", ""), style=STATUS_STYLE.get(item.get("phase"), "white")),
                Text(item.get("health_status", ""), style=STATUS_STYLE.get(item.get("health_status"), "white")),
            )
        console.print(sync_table)
    else:
        console.print("[dim]No syncs yet.[/]")

    stats = registry_stats(registry)
    console.print(
        f"\n[bold]Registry[/] [dim]{stats['registry']}/{stats['repository']}[/] · "
        f"{stats['tag_count']} tag(s) · {stats['total_bytes'] / 1024:.1f} KB"
    )
    if latest:
        summary = run_summary(latest)
        console.print(
            f"[bold]Latest pipeline[/] {summary['build_id']} · "
            f"{_status_text(summary['status'])} · {summary['tag']} · "
            f"{human_ms(summary['duration_ms'])}"
        )
    else:
        console.print("[bold]Latest pipeline[/] [dim]no runs yet[/]")
    console.print(f"[dim]Manifest repo:[/] {repo.root}")
    console.print()
    return 0


def cmd_drift(args: argparse.Namespace) -> int:
    settings = _settings(args)
    require_project(settings)
    reconciler = Reconciler(settings)
    if args.delete_service:
        deleted = reconciler.cluster.delete_object("Service", "portfolio-svc", actor="cli")
        if not deleted:
            console.print("[red]Service/portfolio-svc does not exist.[/]")
            return 1
        message = "Deleted Service/portfolio-svc out of band"
    else:
        try:
            reconciler.cluster.scale_deployment(args.replicas, actor="cli")
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            return 1
        message = f"Scaled Deployment/portfolio-web to {args.replicas} replicas out of band"
    reconciler.events.emit("drift.injected", message, actor="operator")
    status = reconciler.status()
    if _json_enabled(args):
        _emit_json({"ok": True, "message": message, "application": status})
        return 0
    console.print(Panel.fit(f"[bold yellow]Drift injected[/]\n{message}", border_style="yellow"))
    console.print(
        f"[dim]sync[/] {status['sync_status']} · [dim]health[/] {status['health_status']} · "
        f"[dim]diff[/] {', '.join(status['diff']) or 'none'}"
    )
    console.print("[dim]Run[/] python -m deployflow sync [dim]to watch the reconciler self-heal.[/]")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    settings = _settings(args)
    require_project(settings)
    reconciler = Reconciler(settings)
    try:
        result = reconciler.rollback(args.revision)
    except (ValueError, RuntimeError) as exc:
        console.print(f"[red]Rollback failed:[/] {exc}")
        return 1
    operation = result.get("sync", {})
    ok = operation.get("phase") == "Succeeded"
    if _json_enabled(args):
        _emit_json({"ok": ok, "rollback": result, "application": reconciler.status()})
        return 0 if ok else 1
    console.print(
        Panel.fit(
            f"[bold]Rollback[/] · restored {result.get('tag', '')}\n"
            f"[dim]from[/] {str(result.get('restored_from', ''))[:12]}  "
            f"[dim]new manifest[/] {result.get('short_commit', '')}",
            border_style="green" if ok else "red",
        )
    )
    console.print(f"[dim]sync[/] {operation.get('phase', '')} · {operation.get('message', '')}")
    return 0 if ok else 1


def cmd_registry(args: argparse.Namespace) -> int:
    settings = _settings(args)
    registry = LocalRegistry(settings)
    tags = registry.tags()
    stats = registry_stats(registry)
    if _json_enabled(args):
        _emit_json({"stats": stats, "tags": tags})
        return 0
    console.print(
        Panel.fit(
            f"[bold]{stats['registry']}/{stats['repository']}[/]\n"
            f"{stats['tag_count']} immutable tag(s) · {stats['total_bytes'] / 1024:.1f} KB",
            border_style="green",
        )
    )
    if not tags:
        console.print("[dim]No images published yet. Run[/] python -m deployflow pipeline")
        return 0
    table = Table(box=None, header_style="bold dim")
    table.add_column("Tag", min_width=26)
    table.add_column("Digest", min_width=24)
    table.add_column("Size", justify="right", width=9)
    table.add_column("Source", width=9)
    table.add_column("Created", width=20)
    for item in tags:
        source = item.get("source", {})
        table.add_row(
            item.get("tag", ""),
            str(item.get("digest", ""))[:19] + "…",
            f"{item.get('size_mb', 0):.2f} MB",
            str(source.get("short_commit", ""))[:7],
            item.get("created_at", "").replace("T", " ")[:19],
        )
    console.print(table)
    return 0


def _serve(settings: Settings, host: str | None, port: int | None) -> int:
    import uvicorn

    from .server import create_app

    settings.auto_sync = True
    if host:
        settings.host = host
    if port:
        settings.port = port
    app = create_app(settings)
    console.print(
        Panel.fit(
            f"[bold green]DeployFlow[/] running\n"
            f"[bold]Portfolio[/]  http://{settings.host}:{settings.port}/\n"
            f"[bold]Dashboard[/]  http://{settings.host}:{settings.port}/dashboard\n"
            f"[bold]API docs[/]   http://{settings.host}:{settings.port}/api/docs\n"
            f"[dim]Press Ctrl+C to stop.[/]",
            border_style="green",
        )
    )
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    settings = _settings(args)
    require_project(settings)
    return _serve(settings, args.host, args.port)


def cmd_demo(args: argparse.Namespace) -> int:
    settings = _settings(args)
    require_project(settings)
    settings.ensure()
    ManifestRepo(settings).ensure()
    if not args.skip_pipeline:
        pipeline = Pipeline(settings)
        with console.status("[bold green]Deploying the portfolio…[/]", spinner="dots"):
            run = pipeline.run(mode="ci", deploy=True, trigger="demo")
        _print_run(run)
        if run.get("status") != "succeeded":
            console.print("[red]Demo deployment failed; serving the previous healthy release.[/]")
    return _serve(settings, args.host, args.port)


def cmd_destroy(args: argparse.Namespace) -> int:
    settings = _settings(args)
    data = settings.data
    if not data.exists():
        console.print("[dim]Nothing to remove.[/]")
        return 0
    if not args.yes:
        answer = input(f"Delete all DeployFlow state under {data}? [y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            console.print("[dim]Cancelled.[/]")
            return 1
    shutil.rmtree(data)
    if _json_enabled(args):
        _emit_json({"ok": True, "removed": str(data)})
    else:
        console.print(f"[green]Removed[/] {data}")
    return 0


COMMANDS = {
    "init": cmd_init,
    "build": cmd_build,
    "validate": cmd_validate,
    "pipeline": cmd_pipeline,
    "deploy": cmd_deploy,
    "sync": cmd_sync,
    "status": cmd_status,
    "drift": cmd_drift,
    "rollback": cmd_rollback,
    "registry": cmd_registry,
    "serve": cmd_serve,
    "demo": cmd_demo,
    "destroy": cmd_destroy,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = COMMANDS[args.command]
    try:
        return int(handler(args))
    except KeyboardInterrupt:
        console.print("\n[dim]Interrupted.[/]")
        return 130
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        if _json_enabled(args):
            _emit_json({"ok": False, "error": str(exc)})
        else:
            console.print(f"[bold red]error:[/] {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
