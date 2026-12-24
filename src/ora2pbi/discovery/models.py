"""Versioned inventory models for the discovery engine."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SourceLocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    element_path: str
    line: int | None = None


class DiscoveryFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    severity: Literal["info", "warning", "error"]
    message: str
    location: SourceLocation | None = None


class FeatureCount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    count: int = Field(ge=0)
    locations: list[SourceLocation] = Field(default_factory=list)


class QueryReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    element_path: str
    line: int | None = None
    table_references: list[str] = Field(default_factory=list)
    bind_parameters: list[str] = Field(
        default_factory=list,
        description=(
            "Distinct upper-cased :name binds that do not name exactly one report column: "
            "parameters, and unresolved or ambiguous names."
        ),
    )
    bind_column_references: list[str] = Field(
        default_factory=list,
        description="Distinct upper-cased :name binds that name exactly one report column.",
    )
    lexical_parameters: list[str] = Field(default_factory=list)
    unresolved_tables: list[str] = Field(default_factory=list)


class InventoryReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report_id: str = Field(pattern=r"^RPT-[0-9]{4,8}$")
    source_report_name: str
    source_relative_path: str
    source_format: str
    source_file_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_files: list[str] = Field(default_factory=list)
    status: Literal["discovered", "needs_extraction", "inventory_only", "invalid_xml", "stale"]
    stale: bool = False
    excluded: bool = False
    exclusion_rule_id: str | None = None
    exclusion_reason: str | None = None
    flag_rule_ids: list[str] = Field(default_factory=list)
    flag_reasons: list[str] = Field(default_factory=list)
    duplicate_of: str | None = None
    near_duplicate_of: list[str] = Field(default_factory=list)
    features: list[FeatureCount] = Field(default_factory=list)
    queries: list[QueryReference] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    findings: list[DiscoveryFinding] = Field(default_factory=list)


class CatalogueSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    object_count: int = 0
    table_count: int = 0
    view_count: int = 0
    column_count: int = 0
    synonym_count: int = 0
    package_specification_count: int = 0
    dependency_count: int = 0


class FileInventory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    relative_path: str
    size_bytes: int = Field(ge=0)
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    file_type: str
    status: str
    report_id: str | None = None
    paired_with: str | None = None


class InventoryDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    reports: list[InventoryReport] = Field(default_factory=list)
    files: list[FileInventory] = Field(default_factory=list)
    catalogue: CatalogueSummary = Field(default_factory=CatalogueSummary)
    file_counts: dict[str, int] = Field(default_factory=dict)
    findings: list[DiscoveryFinding] = Field(default_factory=list)
