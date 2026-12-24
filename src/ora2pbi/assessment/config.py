"""Validated local assessment weights, bands and per-report decisions."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

AssessmentFactor = Literal[
    "extra_query",
    "data_link",
    "extra_group_level",
    "simple_formula",
    "complex_formula",
    "regular_summary",
    "page_or_percent_summary",
    "placeholder",
    "lexical_parameter",
    "parameter_validation_trigger",
    "report_trigger",
    "between_pages_trigger",
    "simple_format_trigger",
    "complex_format_trigger",
    "program_unit",
    "attached_library",
    "matrix",
    "across_direction",
    "heavy_anchor",
    "chart",
    "subreport",
    "drillthrough",
    "distribution",
]
BandThreshold = Literal["low_max", "medium_max", "high_max"]

DEFAULT_WEIGHTS: dict[AssessmentFactor, float] = {
    "extra_query": 1,
    "data_link": 2,
    "extra_group_level": 1,
    "simple_formula": 0.5,
    "complex_formula": 3,
    "regular_summary": 0.5,
    "page_or_percent_summary": 2,
    "placeholder": 3,
    "lexical_parameter": 3,
    "parameter_validation_trigger": 2,
    "report_trigger": 2,
    "between_pages_trigger": 4,
    "simple_format_trigger": 1,
    "complex_format_trigger": 3,
    "program_unit": 1,
    "attached_library": 3,
    "matrix": 3,
    "across_direction": 3,
    "heavy_anchor": 3,
    "chart": 3,
    "subreport": 2,
    "drillthrough": 2,
    "distribution": 4,
}


def _default_band_thresholds() -> dict[BandThreshold, float]:
    return {"low_max": 5.0, "medium_max": 15.0, "high_max": 30.0}


class TargetOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report_id: str = Field(pattern=r"^RPT-[0-9]{4,8}$")
    target: Literal["paginated", "interactive", "both"] | None = None
    dashboard_requested: bool = False
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def require_a_decision(self) -> TargetOverride:
        if self.target is None and not self.dashboard_requested:
            raise ValueError("an override must select a target or request a dashboard")
        return self


class TargetRuleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    few_columns_max: int = Field(default=5, ge=0)
    many_columns_min: int = Field(default=8, ge=1)

    @model_validator(mode="after")
    def separate_column_bands(self) -> TargetRuleConfig:
        if self.many_columns_min <= self.few_columns_max:
            raise ValueError("many_columns_min must exceed few_columns_max")
        return self


class AssessmentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    version: Literal[1] = 1
    weights: dict[AssessmentFactor, float] = Field(default_factory=lambda: DEFAULT_WEIGHTS.copy())
    band_thresholds: dict[BandThreshold, float] = Field(default_factory=_default_band_thresholds)
    target_rules: TargetRuleConfig = Field(default_factory=TargetRuleConfig)

    @model_validator(mode="after")
    def validate_rubric(self) -> AssessmentConfig:
        if set(self.weights) != set(DEFAULT_WEIGHTS):
            raise ValueError("assessment weights must define every rubric factor exactly once")
        if set(self.band_thresholds) != {"low_max", "medium_max", "high_max"}:
            raise ValueError("all three assessment band thresholds are required")
        low, medium, high = (
            self.band_thresholds["low_max"],
            self.band_thresholds["medium_max"],
            self.band_thresholds["high_max"],
        )
        if not 0 <= low < medium < high:
            raise ValueError("assessment band thresholds must increase from low to high")
        return self


def load_assessment_config(path: Path) -> AssessmentConfig:
    if not path.exists():
        return AssessmentConfig()
    try:
        with path.open(encoding="utf-8") as stream:
            data = yaml.safe_load(stream)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"Unable to read assessment configuration {path.name}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Assessment configuration {path.name} must contain a YAML object")
    return AssessmentConfig.model_validate(data)
