from __future__ import annotations

import csv
import io
import json

from ora2pbi.register import (
    MigrationRegister,
    MigrationRegisterEntry,
    export_csv,
    export_json,
    export_markdown,
)


def test_register_exports_json_csv_and_markdown() -> None:
    register = MigrationRegister(
        reports=[
            MigrationRegisterEntry(
                report_id="RPT-0001",
                source_report_name="Synthetic report",
                source_format="xml",
                source_file_hash="a" * 64,
                selected_target="paginated",
                dependencies=["SYNTHETIC_TABLE"],
            )
        ]
    )

    parsed = json.loads(export_json(register))
    csv_rows = list(csv.DictReader(io.StringIO(export_csv(register))))
    markdown = export_markdown(register)

    assert parsed["reports"][0]["report_id"] == "RPT-0001"
    assert csv_rows[0]["source_report_name"] == "Synthetic report"
    assert "| Synthetic report | - | paginated | pending | not_run | - |" in markdown


def test_registers_with_retired_fields_still_load() -> None:
    entry = {
        "report_id": "RPT-0001",
        "source_report_name": "Synthetic report",
        "source_format": "xml",
        "source_file_hash": "a" * 64,
        "migration_date": "2026-01-01",
        "crd_version": "1.0",
        "approvals": {"G1": {"approved_by": "Synthetic reviewer", "approved_on": "2026-01-01"}},
        "pinned_manual_corrections": [],
        "owner": "Synthetic owner",
    }

    register = MigrationRegister.model_validate_json(json.dumps({"reports": [entry]}))
    columns = next(csv.reader(io.StringIO(export_csv(register))))

    assert register.reports[0].report_id == "RPT-0001"
    assert "owner" not in columns
    assert "migration_date" not in columns
