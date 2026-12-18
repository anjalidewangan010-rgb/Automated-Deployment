"""Small, dependency-light helpers shared across DeployFlow."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

import yaml

# One re-entrant lock per file keeps read/modify/write cycles safe inside a
# single process (the dashboard API and the reconcile loop share state).
_FILE_LOCKS: dict[str, threading.RLock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _FILE_LOCKS_GUARD:
        return _FILE_LOCKS.setdefault(key, threading.RLock())


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(moment: datetime | None = None) -> str:
    moment = moment or now_utc()
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with _lock_for(path):
        try:
            with path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except (json.JSONDecodeError, OSError):
            return default


def write_json(path: Path, data: Any) -> None:
    """Atomically write JSON so a crash can never leave a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock_for(path):
        fd, temp_name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(data, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


def read_yaml(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle) or default


def read_yaml_all(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as handle:
        return [doc for doc in yaml.safe_load_all(handle) if isinstance(doc, dict)]


def write_yaml(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        yaml.safe_dump(data, handle, sort_keys=False, allow_unicode=True)


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 128), b""):
            digest.update(chunk)
    return digest.hexdigest()


def bytes_sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def directory_size(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def iter_files(root: Path, suffixes: Iterable[str] | None = None) -> Iterable[Path]:
    allowed = {suffix.lower() for suffix in suffixes} if suffixes else None
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if allowed and path.suffix.lower() not in allowed:
            continue
        yield path


def run_command(
    args: Sequence[str],
    cwd: Path | None = None,
    *,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    merged_env.update(env or {})
    process = subprocess.run(
        list(args),
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=merged_env,
    )
    if check and process.returncode != 0:
        detail = (process.stderr or process.stdout or "").strip()
        raise RuntimeError(f"Command failed ({process.returncode}): {' '.join(args)}\n{detail}")
    return process


def git_output(cwd: Path, *args: str, default: str = "") -> str:
    try:
        result = run_command(["git", *args], cwd=cwd, check=False)
    except (OSError, RuntimeError):
        return default
    if result.returncode != 0:
        return default
    return result.stdout.strip()


def git_info(project_dir: Path) -> dict[str, str]:
    """Return source revision metadata, tolerating a non-Git working copy."""
    sha = git_output(project_dir, "rev-parse", "HEAD")
    if not sha:
        return {
            "sha": "local",
            "short_sha": "local",
            "branch": "local",
            "subject": "local build (no Git repository)",
            "author": "local",
            "committed_at": utc_iso(),
            "is_git": "false",
        }
    return {
        "sha": sha,
        "short_sha": sha[:7],
        "branch": git_output(project_dir, "rev-parse", "--abbrev-ref", "HEAD", default="HEAD"),
        "subject": git_output(project_dir, "log", "-1", "--pretty=%s", default=""),
        "author": git_output(project_dir, "log", "-1", "--pretty=%an", default=""),
        "committed_at": git_output(project_dir, "log", "-1", "--pretty=%cI", default=""),
        "is_git": "true",
    }


def parse_image(image: str) -> tuple[str, str]:
    """Split an image reference into (repository, tag).

    Handles registry ports correctly, e.g.
    ``registry.local:5000/portfolio:42-abc`` -> (..., "42-abc").
    """
    if "@" in image:
        return image, "sha256"
    head, sep, tail = image.rpartition(":")
    if sep and "/" not in tail:
        return head, tail
    return image, "latest"


def image_tag(image: str) -> str:
    return parse_image(image)[1]


def human_ms(milliseconds: float | int) -> str:
    value = float(milliseconds)
    if value < 1000:
        return f"{value:.0f} ms"
    if value < 60_000:
        return f"{value / 1000:.2f} s"
    return f"{value / 60_000:.1f} min"


def truncate(text: str, limit: int = 80) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def slugify(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower())
    return value.strip("-") or "item"


def short_id(length: int = 8) -> str:
    return hashlib.sha1(f"{time.time_ns()}-{os.getpid()}".encode()).hexdigest()[:length]


def ensure_within(path: Path, root: Path) -> bool:
    """Guard against path traversal when serving static files."""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False
