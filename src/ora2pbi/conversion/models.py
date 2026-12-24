"""Conversion trace and generation-manifest records."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ComponentStatus = Literal["auto", "manual", "unsupported"]
LevelStatus = Literal["pass", "pass_with_warnings", "fail", "not_run"]


class TraceComponent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trace_id: str
    kind: str
    status: ComponentStatus
    placement: Literal["displayed", "dataset", "not_displayed", "not_converted"]
    rdl_elements: list[str] = Field(default_factory=list)
    finding_codes: list[str] = Field(default_factory=list)


class ConversionFindingRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[CP]-[0-9]{3,}$")
    code: str
    severity: Literal["info", "warning", "error"]
    trace_id: str | None = None
    message: str


class StaticCheckRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: Literal["L0", "L0_XSD", "L0_SCHEMA", "L1"]
    code: str
    severity: Literal["info", "warning", "error"]
    message: str


class ConversionTrace(BaseModel):
    """Maps every CRD component to its place in one generated paginated report."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    tool_version: str
    report_id: str = Field(pattern=r"^RPT-[0-9]{4,8}$")
    report_name: str | None = None
    target: Literal["paginated"] = "paginated"
    database_strategy: str
    crd_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    rdl_file: str
    rdl_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    static_checks: dict[str, LevelStatus]
    status_counts: dict[ComponentStatus, int]
    components: list[TraceComponent]
    findings: list[ConversionFindingRecord]
    checks: list[StaticCheckRecord]


class ProjectTrace(BaseModel):
    """Maps every CRD component to its place in one generated Power BI project."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    tool_version: str
    report_id: str = Field(pattern=r"^RPT-[0-9]{4,8}$")
    report_name: str | None = None
    target: Literal["interactive"] = "interactive"
    database_strategy: str
    crd_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    project_file: str = Field(description="The project's .pbip file, relative to output/.")
    project_sha256: str = Field(
        pattern=r"^[a-f0-9]{64}$",
        description="SHA-256 over the sorted relative paths and contents of every file.",
    )
    static_checks: dict[str, LevelStatus]
    status_counts: dict[ComponentStatus, int]
    components: list[TraceComponent]
    findings: list[ConversionFindingRecord]
    checks: list[StaticCheckRecord]


class ManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report_id: str = Field(pattern=r"^RPT-[0-9]{4,8}$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class GenerationManifest(BaseModel):
    """Hashes of generated files, so edits are detected instead of overwritten."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    files: dict[str, ManifestEntry] = Field(default_factory=dict)
