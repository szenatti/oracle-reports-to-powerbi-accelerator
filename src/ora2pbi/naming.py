"""Report names for generated files, documents and summaries.

Reports keep their opaque ``RPT-nnnn`` IDs as internal keys. Everything a person
reads uses the Oracle report's source file name instead, with the ID appended
only when two reports share a name.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

REPORT_ID_PATTERN = re.compile(r"\bRPT-[0-9]{4,8}\b")
_EXTRACT_NAME = re.compile(r"(?<![A-Za-z0-9])(?:csv|extracts?)(?![A-Za-z0-9])", re.IGNORECASE)
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def suggests_data_extract(name: str) -> bool:
    """Return whether a report's name says that its output is a data file, not a page."""
    return _EXTRACT_NAME.search(name) is not None


def report_names(pairs: Iterable[tuple[str, str | None]]) -> dict[str, str]:
    """Return a unique, file-safe name for each report ID from its source report name."""
    raw: dict[str, str] = {}
    for report_id, name in pairs:
        cleaned = _UNSAFE.sub("_", (name or "").strip()).strip(" .")
        raw[report_id] = cleaned or report_id
    counts = Counter(name.casefold() for name in raw.values())
    return {
        report_id: (
            name if counts[name.casefold()] == 1 or name == report_id else f"{name}_{report_id}"
        )
        for report_id, name in raw.items()
    }


def inventory_names(output_root: Path) -> dict[str, str]:
    """Return the report names for every report in the discovery inventory."""
    from ora2pbi.discovery.models import InventoryDocument

    try:
        inventory = InventoryDocument.model_validate_json(
            (output_root / "inventory" / "inventory.json").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, ValueError):
        return {}
    return report_names((item.report_id, item.source_report_name) for item in inventory.reports)


def with_names(text: str, names: dict[str, str]) -> str:
    """Replace report IDs in human-readable text with report names."""
    return REPORT_ID_PATTERN.sub(lambda match: names.get(match.group(0), match.group(0)), text)


def migration_report_path(reports_root: Path, report_id: str, names: dict[str, str]) -> Path:
    """Return a report's consolidated migration report, moving one named by ID if needed."""
    path = reports_root / f"migration-{names.get(report_id, report_id)}.md"
    legacy = reports_root / f"migration-{report_id}.md"
    if path != legacy and not path.exists() and legacy.exists():
        legacy.rename(path)
    return path
