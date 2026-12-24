"""Versioned migration plan records."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class CoveredSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report_id: str = Field(pattern=r"^RPT-[0-9]{4,8}$")
    source_path: str
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class PlanReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report_id: str = Field(pattern=r"^RPT-[0-9]{4,8}$")
    assessment_status: str
    complexity_band: str
    score: float | None = None
    target: str
    wave: int | None = None
    excluded: bool = False
    risk_codes: list[str] = Field(default_factory=list)
    clarification_codes: list[str] = Field(default_factory=list)
    manual_redevelopment_codes: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    shared_query_reports: list[str] = Field(default_factory=list)
    shared_table_reports: list[str] = Field(default_factory=list)
    testing_levels: list[str] = Field(default_factory=list)


class MigrationWave(BaseModel):
    model_config = ConfigDict(extra="forbid")

    wave: int
    report_ids: list[str]
    rationale_code: str


class PlanDependency(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report_id: str
    depends_on_report_id: str
    reason_code: str


def describe_target(stated: str | None, default: str | None) -> str:
    """Return how report targets were chosen, for a summary's decisions."""
    if stated:
        return f"`{stated}` for every report, as requested"
    return f"chosen per report by the assessment; `{default}` when it is inconclusive"


class MigrationPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    database_strategy: str
    default_target: str
    stated_target: str | None = None
    waves: list[MigrationWave]
    dependencies: list[PlanDependency]
    shared_model_candidates: list[list[str]]
    quick_wins: list[str]
    high_risk_reports: list[str]
    business_clarification_reports: list[str]
    consolidation_candidates: list[str]
    manual_redevelopment_reports: list[str]
    execution_order: list[str]
    testing_requirements: dict[str, list[str]]
    outstanding_decisions: list[str]
    reports: list[PlanReport]
    covered_sources: list[CoveredSource]

    @model_validator(mode="before")
    @classmethod
    def drop_retired_settings(cls, data: Any) -> Any:
        """Plans written before G1 was removed still load."""
        if isinstance(data, dict) and "g1_checkpoint" in data:
            return {key: value for key, value in data.items() if key != "g1_checkpoint"}
        return data
