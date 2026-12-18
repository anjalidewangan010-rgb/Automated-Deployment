"""Append-only activity log powering the dashboard event stream."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from .utils import read_json, short_id, utc_iso, write_json

_LOCK = threading.RLock()
MAX_EVENTS = 200


class EventLog:
    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, Any]:
        data = read_json(self.path, default=None)
        if not isinstance(data, dict) or "events" not in data:
            data = {"last_seq": 0, "events": []}
        return data

    def emit(
        self,
        event_type: str,
        message: str,
        *,
        actor: str = "system",
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with _LOCK:
            state = self._load()
            seq = int(state.get("last_seq", 0)) + 1
            event = {
                "seq": seq,
                "id": f"evt_{short_id(10)}",
                "type": event_type,
                "message": message,
                "actor": actor,
                "at": utc_iso(),
                "data": data or {},
            }
            events = list(state.get("events", []))
            events.append(event)
            state = {"last_seq": seq, "events": events[-MAX_EVENTS:]}
            write_json(self.path, state)
            return event

    def list(self, limit: int = 50, after_seq: int = 0) -> list[dict[str, Any]]:
        with _LOCK:
            state = self._load()
        events = [event for event in state.get("events", []) if int(event.get("seq", 0)) > after_seq]
        return events[-limit:]

    def latest(self, limit: int = 12) -> list[dict[str, Any]]:
        return list(reversed(self.list(limit=limit)))
