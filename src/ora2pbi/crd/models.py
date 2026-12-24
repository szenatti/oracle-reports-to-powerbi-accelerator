"""Versioned, target-neutral Common Report Definition models."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


def _camel_case(name: str) -> str:
    first, *rest = name.split("_")
    return first + "".join(part.title() for part in rest)


class CrdModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=_camel_case,
        extra="forbid",
        populate_by_name=True,
    )


class SourceLocation(CrdModel):
    element_path: str
    line: int | None = None


class PageMargins(CrdModel):
    top: float | None = None
    bottom: float | None = None
    left: float | None = None
    right: float | None = None


class PageSetup(CrdModel):
    width: float | None = None
    height: float | None = None
    orientation: Literal["portrait", "landscape", "unknown"] = "unknown"
    margins: PageMargins = Field(default_factory=PageMargins)
    units: Literal["inch"] = "inch"
    source_attributes: dict[str, str] = Field(default_factory=dict)
    source_xml: str | None = None
    verification: Literal["documented", "unverified"] = "unverified"


class ReportSource(CrdModel):
    path: str
    format: str
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    dtd_version: str | None = None
    attributes: dict[str, str] = Field(default_factory=dict)


class ReportMetadata(CrdModel):
    id: str = Field(pattern=r"^RPT-[0-9]{4,8}$")
    name: str
    source: ReportSource
    units: Literal["inch"] = "inch"
    page: PageSetup = Field(default_factory=PageSetup)
    source_location: SourceLocation
    attributes: dict[str, str] = Field(default_factory=dict)


class LovItem(CrdModel):
    trace_id: str
    value: str
    display_value: str | None = None
    source_location: SourceLocation
    source_attributes: dict[str, str] = Field(default_factory=dict)


class ListOfValues(CrdModel):
    trace_id: str
    type: Literal["static", "sql", "unknown"]
    query_ref: str | None = None
    sql: str | None = None
    items: list[LovItem] = Field(default_factory=list)
    restrict_to_list: bool | None = None
    source_location: SourceLocation
    source_attributes: dict[str, str] = Field(default_factory=dict)


class Parameter(CrdModel):
    trace_id: str
    name: str
    kind: Literal["user", "system"]
    data_type: str | None = None
    default: str | None = None
    multi_value: bool = False
    lov: ListOfValues | None = None
    validation_trigger: str | None = None
    source_location: SourceLocation
    source_attributes: dict[str, str] = Field(default_factory=dict)


class ColumnResolution(CrdModel):
    name: str
    table_ref: str | None = None
    status: Literal["resolved", "derived", "ambiguous", "unresolved", "unavailable"]


class QueryBindReference(CrdModel):
    name: str = Field(description="Bind name from the SQL, upper-cased, without the colon.")
    kind: Literal["parameter", "column"] | None = Field(
        default=None, description="What the bind names; null unless resolved."
    )
    ref: str | None = Field(
        default=None, description="Trace ID of the parameter or column; null unless resolved."
    )
    query_ref: str | None = Field(
        default=None,
        description=(
            "For a column, trace ID of the query that owns its group; null for a parameter, "
            "a report-level column, or an unresolved or ambiguous bind."
        ),
    )
    status: Literal["resolved", "ambiguous", "unresolved"]


class Query(CrdModel):
    id: str
    name: str
    sql: str
    source_type: str = "select"
    bind_references: list[QueryBindReference] = Field(
        default_factory=list,
        description="Each distinct :name bind in the SQL, sorted by name, with its resolution.",
    )
    lexical_params: list[str] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    referenced_columns: list[str] = Field(default_factory=list)
    column_resolutions: list[ColumnResolution] = Field(default_factory=list)
    selected_columns: list[str] = Field(default_factory=list)
    catalogue_status: Literal["resolved", "partial", "unavailable"] = "unavailable"
    parse_status: Literal["parsed", "failed", "empty"] = "empty"
    source_location: SourceLocation
    sql_source_location: SourceLocation | None = None
    source_attributes: dict[str, str] = Field(default_factory=dict)


class DataGroup(CrdModel):
    id: str
    name: str
    query_ref: str
    parent: str | None = None
    level: int = 1
    break_columns: list[str] = Field(default_factory=list)
    source_location: SourceLocation
    source_attributes: dict[str, str] = Field(default_factory=dict)


class DataItem(CrdModel):
    id: str
    name: str
    group_ref: str | None = None
    data_type: str | None = None
    expression: str | None = None
    select_column_ref: str | None = None
    source_location: SourceLocation
    source_attributes: dict[str, str] = Field(default_factory=dict)


class FormulaTranslation(CrdModel):
    status: Literal["auto", "manual", "unsupported"]
    expression: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Target-neutral expression tree; present only for auto formulas. "
            "See docs/common-report-definition.md for the node vocabulary."
        ),
    )
    rule_id: str | None = None
    reason_code: str | None = None


class DerivedColumn(CrdModel):
    id: str
    name: str
    kind: Literal["formula", "summary", "placeholder"]
    group_ref: str | None = None
    data_type: str | None = None
    plsql: str | None = None
    function: str | None = None
    source: str | None = None
    source_ref: str | None = Field(
        default=None,
        description="Trace ID of the column a summary aggregates; null when unresolved.",
    )
    reset: str | None = None
    reset_ref: str | None = Field(
        default=None,
        description=(
            "Trace ID of the group a summary resets at, or the keyword report or page; "
            "null when unresolved."
        ),
    )
    compute: str | None = None
    translation: FormulaTranslation | None = None
    source_location: SourceLocation
    source_attributes: dict[str, str] = Field(default_factory=dict)


class DataLink(CrdModel):
    id: str
    name: str
    parent_group: str | None = Field(
        default=None, description="Trace ID of the parent group; null when unresolved."
    )
    parent_column: str | None = Field(
        default=None, description="Trace ID of the parent column; null when unresolved."
    )
    child_query: str | None = Field(
        default=None, description="Trace ID of the child query; null when unresolved."
    )
    child_column: str | None = Field(
        default=None, description="Trace ID of the child column; null when unresolved."
    )
    condition: str | None = None
    sql_clause: str | None = None
    source_location: SourceLocation
    source_attributes: dict[str, str] = Field(default_factory=dict)


class DataModel(CrdModel):
    queries: list[Query] = Field(default_factory=list)
    groups: list[DataGroup] = Field(default_factory=list)
    data_items: list[DataItem] = Field(default_factory=list)
    derived_columns: list[DerivedColumn] = Field(default_factory=list)
    links: list[DataLink] = Field(default_factory=list)
    source_attributes: dict[str, str] = Field(default_factory=dict)


class ProgramUnit(CrdModel):
    id: str
    name: str
    kind: str = "function"
    return_type: str | None = None
    text: str
    dependencies: list[str] = Field(default_factory=list)
    source_location: SourceLocation
    source_attributes: dict[str, str] = Field(default_factory=dict)


class AttachedLibrary(CrdModel):
    id: str
    name: str
    source_location: SourceLocation
    source_attributes: dict[str, str] = Field(default_factory=dict)


class Trigger(CrdModel):
    id: str
    kind: str
    object_ref: str | None = None
    program_unit_ref: str | None = None
    plsql: str | None = None
    status: Literal["auto", "manual", "unsupported"] = "manual"
    source_location: SourceLocation
    source_attributes: dict[str, str] = Field(default_factory=dict)


class Geometry(CrdModel):
    x: float | None = None
    y: float | None = None
    width: float | None = None
    height: float | None = None
    units: Literal["inch"] = "inch"
    verification: Literal["documented", "unverified"] = "unverified"


class LayoutNode(CrdModel):
    trace_id: str
    type: str
    name: str | None = None
    source_ref: str | None = None
    print_direction: str | None = None
    text: str | None = None
    format_mask: str | None = None
    geometry: Geometry | None = None
    font: dict[str, str] = Field(default_factory=dict)
    colour: dict[str, str] = Field(default_factory=dict)
    attributes: dict[str, str] = Field(default_factory=dict)
    children: list[LayoutNode] = Field(default_factory=list)
    source_location: SourceLocation
    verification: Literal["documented", "unverified"] = "unverified"


class Layout(CrdModel):
    sections: list[LayoutNode] = Field(default_factory=list)
    source_attributes: dict[str, str] = Field(default_factory=dict)


class UnknownElement(CrdModel):
    path: str
    line: int | None = None
    xml: str
    finding_id: str


class CrdFinding(CrdModel):
    id: str
    code: str
    severity: Literal["info", "warning", "error"]
    trace_id: str | None = None
    source_location: SourceLocation | None = None
    message: str


class Feature(CrdModel):
    code: str
    trace_id: str
    status: Literal["auto", "manual", "unsupported"]
    reason_code: str | None = Field(
        default=None,
        description=(
            "Reason code of the linked formula, summary or placeholder column when "
            "the feature status is not auto."
        ),
    )


class CommonReportDefinition(CrdModel):
    crd_version: Literal["1.0"] = "1.0"
    report: ReportMetadata
    parameters: list[Parameter] = Field(default_factory=list)
    data_model: DataModel = Field(default_factory=DataModel)
    program_units: list[ProgramUnit] = Field(default_factory=list)
    attached_libraries: list[AttachedLibrary] = Field(default_factory=list)
    triggers: list[Trigger] = Field(default_factory=list)
    layout: Layout = Field(default_factory=Layout)
    unknown_elements: list[UnknownElement] = Field(default_factory=list)
    findings: list[CrdFinding] = Field(default_factory=list)
    features: list[Feature] = Field(default_factory=list)

    def canonical_json(self) -> str:
        """Return deterministic UTF-8-ready JSON with the public CRD aliases."""
        import json

        return json.dumps(
            self.model_dump(mode="json", by_alias=True),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ) + "\n"
