"""Per-report, per-phase work-item state stored in a local JSON file."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, TypedDict


class StateFile(TypedDict):
    version: int
    items: dict[str, dict[str, Any]]


class WorkStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    FAILED = "failed"


class InvalidTransition(ValueError):
    """Raised when a work item is moved through an unsupported state transition."""


class WorkItemStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> StateFile:
        if not self.path.exists():
            return {"version": 1, "items": {}}
        try:
            content = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Unable to read work-item state: {exc}") from exc
        if not isinstance(content, dict) or content.get("version") != 1:
            raise ValueError("Unsupported or invalid work-item state file")
        raw_items: object = content.get("items")
        if not isinstance(raw_items, dict):
            raise ValueError("Work-item state file is missing its items object")
        items: dict[str, dict[str, Any]] = {}
        for key, raw_item in raw_items.items():
            if not isinstance(key, str) or not isinstance(raw_item, dict):
                raise ValueError("Work-item state contains an invalid item")
            item: dict[str, Any] = {}
            for item_key, item_value in raw_item.items():
                if not isinstance(item_key, str):
                    raise ValueError("Work-item state contains an invalid item field")
                item[item_key] = item_value
            items[key] = item
        return {"version": 1, "items": items}

    def _write(self, state: StateFile) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(prefix=".ora2pbi-state-", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(state, stream, indent=2, sort_keys=True)
                stream.write("\n")
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    @staticmethod
    def _key(report_id: str, phase: str) -> str:
        if not report_id.strip() or not phase.strip():
            raise ValueError("report_id and phase must be non-empty")
        return f"{report_id}:{phase}"

    def list_items(self) -> dict[str, dict[str, Any]]:
        return self._read()["items"]

    def invalidate_report(self, report_id: str, keep_phase: str = "discover") -> None:
        """Return downstream work for a changed report to pending."""
        state = self._read()
        changed = False
        prefix = f"{report_id}:"
        for key, item in state["items"].items():
            if not key.startswith(prefix) or item.get("phase") == keep_phase:
                continue
            if item.get("status") != WorkStatus.PENDING:
                item.update(status=WorkStatus.PENDING, stale=True, updated_at=self._now())
                changed = True
        if changed:
            self._write(state)

    def claim(self, report_id: str, phase: str) -> dict[str, Any]:
        return self._transition(report_id, phase, WorkStatus.IN_PROGRESS)

    def complete(self, report_id: str, phase: str) -> dict[str, Any]:
        return self._transition(report_id, phase, WorkStatus.DONE)

    def fail(self, report_id: str, phase: str, error: str) -> dict[str, Any]:
        item = self._transition(report_id, phase, WorkStatus.FAILED)
        state = self._read()
        state["items"][self._key(report_id, phase)]["error"] = error
        self._write(state)
        return {**item, "error": error}

    def reset(self, report_id: str, phase: str) -> dict[str, Any]:
        key = self._key(report_id, phase)
        state = self._read()
        item = state["items"].get(key, {"report_id": report_id, "phase": phase})
        if item.get("status") not in (WorkStatus.FAILED, WorkStatus.DONE):
            status = item.get("status", "pending")
            raise InvalidTransition(f"Cannot reset work item in state {status}")
        item.update(status=WorkStatus.PENDING, updated_at=self._now())
        item.pop("error", None)
        state["items"][key] = item
        self._write(state)
        return item

    def _transition(self, report_id: str, phase: str, target: WorkStatus) -> dict[str, Any]:
        key = self._key(report_id, phase)
        state = self._read()
        current = state["items"].get(key)
        if target == WorkStatus.IN_PROGRESS:
            if current and current.get("status") != WorkStatus.PENDING:
                raise InvalidTransition(f"Cannot claim work item in state {current['status']}")
            item = current or {"report_id": report_id, "phase": phase}
        elif target in (WorkStatus.DONE, WorkStatus.FAILED):
            if not current or current.get("status") != WorkStatus.IN_PROGRESS:
                raise InvalidTransition(f"Cannot set {target} unless work item is in_progress")
            item = current
        else:
            raise InvalidTransition(f"Unsupported transition to {target}")
        item.update(status=target, updated_at=self._now())
        item.pop("error", None)
        item.pop("stale", None)
        state["items"][key] = item
        self._write(state)
        return item

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()
