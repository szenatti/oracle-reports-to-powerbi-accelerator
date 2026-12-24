"""Checks that the migration plan is current before conversion."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from ora2pbi.planning.models import MigrationPlan


def _check_sources(plan: MigrationPlan, input_root: Path) -> None:
    """Raise ValueError if any covered source is missing or changed since planning."""
    root = input_root.resolve()
    for item in plan.covered_sources:
        relative = Path(item.source_path)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Plan contains a source path outside the configured input folder")
        try:
            source = (root / relative).resolve(strict=True)
        except OSError as exc:
            raise ValueError("A covered source is missing or unreadable") from exc
        try:
            source.relative_to(root)
        except ValueError as exc:
            raise ValueError(
                "Plan contains a source path outside the configured input folder"
            ) from exc
        if not source.is_file():
            raise ValueError("A covered source is no longer a regular file")
        digest = hashlib.sha256()
        try:
            with source.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError as exc:
            raise ValueError("A covered source is missing or unreadable") from exc
        if not item.sha256 or digest.hexdigest() != item.sha256:
            raise ValueError(
                "A covered source changed since discovery; rerun discover, assess and plan"
            )


def load_plan(output_root: Path) -> MigrationPlan:
    try:
        return MigrationPlan.model_validate_json(
            (output_root / "migration-plan" / "plan.json").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError("Migration plan is missing or invalid; run plan first") from exc


def plan_status(output_root: Path, input_root: Path) -> dict[str, Any]:
    if not (output_root / "migration-plan" / "plan.json").is_file():
        return {"status": "not_ready", "plan_valid": False, "reason_codes": ["PLAN_MISSING"]}
    try:
        plan = load_plan(output_root)
    except ValueError:
        return {"status": "invalid", "plan_valid": False, "reason_codes": ["PLAN_INVALID"]}
    try:
        _check_sources(plan, input_root)
    except (OSError, ValueError):
        return {"status": "invalid", "plan_valid": False, "reason_codes": ["PLAN_SOURCE_CHANGED"]}
    return {"status": "ready", "plan_valid": True, "reason_codes": ["PLAN_CURRENT"]}
