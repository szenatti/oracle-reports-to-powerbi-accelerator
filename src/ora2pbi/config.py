"""Typed configuration loading and validation."""

from __future__ import annotations

import os
import re
import sys
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ora2pbi.assessment.config import AssessmentConfig, TargetOverride
from ora2pbi.discovery.config import DiscoveryConfig


class DatabaseStrategy(StrEnum):
    ORACLE_RETAINED = "oracle-retained"
    AZURE_SQL_MI = "azure-sql-mi"
    AZURE_SQL_DB = "azure-sql-db"
    FABRIC_WAREHOUSE = "fabric-warehouse"
    FABRIC_LAKEHOUSE = "fabric-lakehouse"
    OFFLINE_ASSESSMENT = "offline-assessment"


class ReportTarget(StrEnum):
    PAGINATED = "paginated"
    INTERACTIVE = "interactive"
    BOTH = "both"


def _without(data: Any, key: str) -> Any:
    """Drop a retired setting so configuration written by earlier versions still loads."""
    if isinstance(data, dict) and key in data:
        return {name: value for name, value in data.items() if name != key}
    return data


class DatabaseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy: DatabaseStrategy | None = None

    @model_validator(mode="before")
    @classmethod
    def drop_retired_settings(cls, data: Any) -> Any:
        return _without(data, "online")


class TargetsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The target the user stated for every report; overrides still win.
    all_reports: ReportTarget | None = None
    # Used only when the assessment chooses and its rules are inconclusive.
    default: ReportTarget | None = None
    overrides: list[TargetOverride] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_unique_override_ids(self) -> TargetsConfig:
        ids = [item.report_id for item in self.overrides]
        if len(ids) != len(set(ids)):
            raise ValueError("target overrides must have unique report IDs")
        return self

    @property
    def fallback(self) -> ReportTarget | None:
        """The target when the assessment is inconclusive; None when nothing is decided."""
        return self.default or self.all_reports


class PageSize(StrEnum):
    LETTER = "letter"
    A4 = "a4"


class ProfileOverride(BaseModel):
    """A per-report layout profile decision."""

    model_config = ConfigDict(extra="forbid")

    report_id: str = Field(pattern=r"^RPT-[0-9]{4,8}$")
    profile: Literal["faithful", "data-extract"]
    reason: str = Field(min_length=1)


class ConversionConfig(BaseModel):
    """Customer decisions that shape the generated reports."""

    model_config = ConfigDict(extra="forbid")

    language: str | None = Field(default=None, pattern=r"^[a-z]{2,3}(-[A-Z]{2})?$")
    default_page_size: PageSize | None = None
    profiles: list[ProfileOverride] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_unique_profile_ids(self) -> ConversionConfig:
        ids = [item.report_id for item in self.profiles]
        if len(ids) != len(set(ids)):
            raise ValueError("conversion profiles must have unique report IDs")
        return self


class MigrationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    targets: TargetsConfig = Field(default_factory=TargetsConfig)
    conversion: ConversionConfig = Field(default_factory=ConversionConfig)

    @model_validator(mode="before")
    @classmethod
    def drop_retired_settings(cls, data: Any) -> Any:
        return _without(_without(data, "environments"), "ai")


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as stream:
            document = yaml.safe_load(stream)
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"Unable to read configuration {path.name}: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"Configuration {path.name} must contain a YAML object")
    return document


def load_migration_config(path: Path) -> MigrationConfig:
    return MigrationConfig.model_validate(_read_yaml(path))


def generated_schemas() -> dict[str, dict[str, Any]]:
    """Return JSON Schemas from the same models used by the runtime validators."""
    return {
        "migration.schema.json": MigrationConfig.model_json_schema(by_alias=True),
        "discovery.schema.json": DiscoveryConfig.model_json_schema(),
        "assessment.schema.json": AssessmentConfig.model_json_schema(),
    }


# Documented Step 0 defaults, applied by `ora2pbi configure --defaults` to any decision
# that is not set. The report language comes from the computer when it can be read.
DEFAULT_DECISIONS = {
    "database_strategy": "oracle-retained",
    "default_target": "paginated",
    "language": "en-US",
    "default_page_size": "letter",
}


def normalise_language(value: str | None) -> str | None:
    """Return a language tag such as en-AU from a locale name, or None if it is not one.

    Accepts Windows names (``en-AU``) and POSIX names (``en_AU.UTF-8``); a script
    subtag is dropped (``zh-Hans-CN`` becomes ``zh-CN``).
    """
    if not value:
        return None
    text = value.split(".", 1)[0].split("@", 1)[0].replace("_", "-")
    parts = [part for part in text.split("-") if part]
    if not parts or not re.fullmatch(r"[A-Za-z]{2,3}", parts[0]):
        return None
    region = next(
        (part.upper() for part in reversed(parts[1:]) if re.fullmatch(r"[A-Za-z]{2}", part)),
        None,
    )
    return f"{parts[0].lower()}-{region}" if region else parts[0].lower()


def detect_language() -> str | None:
    """Return the computer's language tag, or None when it cannot be read."""
    candidates: list[str | None] = []
    if sys.platform == "win32":
        import ctypes

        buffer = ctypes.create_unicode_buffer(85)
        if ctypes.windll.kernel32.GetUserDefaultLocaleName(buffer, 85):
            candidates.append(buffer.value)
    candidates.extend(os.environ.get(name) for name in ("LC_ALL", "LC_MESSAGES", "LANG"))
    for candidate in candidates:
        tag = normalise_language(candidate)
        if tag is not None:
            return tag
    return None
