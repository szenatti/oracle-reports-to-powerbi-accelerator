"""Migration register data model and JSON, CSV and Markdown exports."""

from __future__ import annotations

import csv
import io
import json
from datetime import date
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ora2pbi.naming import report_names


class ConversionStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    FAILED = "failed"
    STALE = "stale"


class ValidationStatus(StrEnum):
    NOT_RUN = "not_run"
    PASS = "pass"
    PASS_WITH_WARNINGS = "pass_with_warnings"
    FAIL = "fail"
    NOT_VERIFIABLE = "not_verifiable"


# Fields earlier versions declared but never filled; dropped so their registers still load.
_RETIRED_FIELDS = frozenset(
    {"migration_date", "crd_version", "approvals", "pinned_manual_corrections", "owner"}
)


class MigrationRegisterEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report_id: str
    source_report_name: str
    source_format: str
    source_file_hash: str
    source_relative_path: str | None = None
    source_files: list[str] = Field(default_factory=list)
    discovery_status: str = "not_started"
    feature_codes: list[str] = Field(default_factory=list)
    complexity: str | None = None
    complexity_score: float | None = None
    assessment_status: str | None = None
    recommended_target: str | None = None
    selected_target: str | None = None
    blockers: list[str] = Field(default_factory=list)
    dashboard_requested: bool = False
    database_platform: str | None = None
    query_count: int = 0
    parameter_count: int = 0
    formula_count: int = 0
    group_count: int = 0
    summary_count: int = 0
    placeholder_count: int = 0
    data_link_count: int = 0
    trigger_count: int = 0
    dependencies: list[str] = Field(default_factory=list)
    unsupported_features: list[str] = Field(default_factory=list)
    conversion_status: ConversionStatus = ConversionStatus.PENDING
    validation_status: ValidationStatus = ValidationStatus.NOT_RUN
    validation_levels: dict[str, str] = Field(default_factory=dict)
    manual_actions_required: list[str] = Field(default_factory=list)
    generated_report_location: str | None = None
    last_execution_date: date | None = None
    error_details: str | None = None
    tool_version: str | None = None
    wave: int | None = None
    stale: bool = False

    @model_validator(mode="before")
    @classmethod
    def drop_retired_fields(cls, data: Any) -> Any:
        if isinstance(data, dict) and _RETIRED_FIELDS.intersection(data):
            return {key: value for key, value in data.items() if key not in _RETIRED_FIELDS}
        return data


class MigrationRegister(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    reports: list[MigrationRegisterEntry] = Field(default_factory=list)


def export_json(register: MigrationRegister) -> str:
    return register.model_dump_json(indent=2)


def export_csv(register: MigrationRegister) -> str:
    rows = [entry.model_dump(mode="json") for entry in register.reports]
    columns = list(MigrationRegisterEntry.model_fields)
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {
                key: json.dumps(value, ensure_ascii=False)
                if isinstance(value, (dict, list))
                else value
                for key, value in row.items()
            }
        )
    return stream.getvalue()


def export_markdown(register: MigrationRegister) -> str:
    columns = ("Report", "Source file", "Target", "Conversion", "Validation", "Wave")
    names = report_names((entry.report_id, entry.source_report_name) for entry in register.reports)
    lines = [
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
    ]
    for entry in register.reports:
        cells = (
            names[entry.report_id],
            entry.source_relative_path or "-",
            entry.selected_target or "Not selected",
            entry.conversion_status.value,
            entry.validation_status.value,
            str(entry.wave) if entry.wave is not None else "-",
        )
        lines.append("| " + " | ".join(cell.replace("|", r"\|") for cell in cells) + " |")
    return "\n".join(lines) + "\n"


def register_json_schema() -> dict[str, Any]:
    return MigrationRegister.model_json_schema()
