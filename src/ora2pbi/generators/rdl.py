"""Deterministic Common Report Definition to Power BI paginated report (RDL) generation.

The generator reads only the CRD. Oracle SQL is kept verbatim in embedded Oracle
datasets, break groups become tablix row groups, the deterministic formula
subset becomes calculated fields, and every component that cannot be converted
faithfully becomes a visible placeholder and a finding. Identical CRDs produce
byte-identical RDL.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal

from lxml import etree
from sqlglot import exp

from ora2pbi.crd.formula import column_references
from ora2pbi.crd.models import (
    CommonReportDefinition,
    DataGroup,
    DerivedColumn,
    LayoutNode,
    Parameter,
    Query,
)
from ora2pbi.discovery.sql_parser import mask_sql_literals_and_comments, parse_oracle_sql
from ora2pbi.generators.expressions import (
    ExpressionError,
    convert_format_mask,
    plain_number,
    render_expression,
    uses_approximate_mask,
    uses_system_value,
    vb_string,
)
from ora2pbi.naming import suggests_data_extract

RDL_NAMESPACE = "http://schemas.microsoft.com/sqlserver/reporting/2016/01/reportdefinition"
RD_NAMESPACE = "http://schemas.microsoft.com/SQLServer/reporting/reportdesigner"
DATA_SOURCE_NAME = "OracleSource"
CONNECTION_PLACEHOLDER = 'Data Source="SET_ORACLE_NET_SERVICE_NAME"'
ROW_HEIGHT = 0.25
MIN_COLUMN_WIDTH = 0.5
EXTRACT_COLUMN_WIDTH = 1.0
_PAGE_SIZES = {"letter": (8.5, 11.0), "a4": (8.27, 11.69)}
_DEFAULT_MARGIN = 0.5
_TABLE_GAP = 0.25
_ID_NAMESPACE = uuid.UUID("0c3b9f1e-7a52-4d0e-9b8e-5f6a2d41c7a3")
_BIND = re.compile(r":([A-Za-z][A-Za-z0-9_$#]*)")

Status = Literal["auto", "manual", "unsupported"]
Placement = Literal["displayed", "dataset", "not_displayed", "not_converted"]
Severity = Literal["info", "warning", "error"]
_STATUS_RANK = {"auto": 0, "manual": 1, "unsupported": 2}
_AGGREGATES = {
    "sum": "Sum",
    "count": "Count",
    "avg": "Avg",
    "average": "Avg",
    "min": "Min",
    "max": "Max",
    "first": "First",
    "last": "Last",
}
_RUNNING_AGGREGATES = {"Sum", "Count", "Avg", "Min", "Max"}
# Oracle Reports system sources as written in report XML. The spellings are
# assumed until real exports confirm them (see docs/paginated-conversion.md).
_SYSTEM_SOURCES = {
    "PAGENUMBER": "page",
    "PHYSICALPAGENUMBER": "page",
    "LOGICALPAGENUMBER": "page",
    "PAGETOTAL": "total",
    "TOTALPAGES": "total",
    "TOTALPHYSICALPAGES": "total",
    "TOTALLOGICALPAGES": "total",
    "SYSDATE": "now",
    "CURRENTDATE": "now",
}
_PARAMETER_TYPES = {
    "number": "Float",
    "numeric": "Float",
    "character": "String",
    "char": "String",
    "varchar2": "String",
    "date": "DateTime",
}
_FIELD_TYPES = {
    "number": "System.Decimal",
    "character": "System.String",
    "date": "System.DateTime",
}
_COLOURS = {
    name: name.title()
    for name in (
        "black",
        "white",
        "red",
        "green",
        "blue",
        "yellow",
        "cyan",
        "magenta",
        "gray",
        "grey",
        "darkred",
        "darkgreen",
        "darkblue",
        "darkgray",
        "darkgrey",
        "lightgray",
        "lightgrey",
        "orange",
        "purple",
        "brown",
        "navy",
        "maroon",
        "teal",
        "silver",
    )
}
_FORMULA_OUTSIDE_SUBSET = (
    "The formula is outside the deterministic subset; its PL/SQL is kept in the CRD and it is "
    "shown as a placeholder wherever it is displayed"
)
_FORMULA_NOT_CALCULATED = (
    "The translated formula cannot be expressed as a calculated field in this dataset; it is "
    "shown as a placeholder wherever it is displayed"
)
_FORMULA_MESSAGES = {
    "FORMULA_CONDITIONAL_DIVISION": (
        "Report expressions evaluate every branch of a condition, so a division that Oracle "
        "evaluates only on its own branch fails wherever the divisor is zero; rewrite it with a "
        "guarded divisor, for example IIf(b = 0, 0, a / IIf(b = 0, 1, b))"
    ),
    "FORMULA_USES_UNCONVERTED_FORMULA": (
        "The formula uses another formula that is not converted, so it is shown as a "
        "placeholder wherever it is displayed"
    ),
}
_FORMULA_MESSAGES["FORMULA_DATE_ARITHMETIC_UNSUPPORTED"] = (
    "The formula adds to or subtracts from a date. Oracle counts in days, which report "
    "expressions do not; rewrite it with DateAdd or DateDiff"
)
_APPROXIMATE_MASK = (
    "The format mask is approximated; letter case, digit grouping or a trailing decimal point "
    "can differ from Oracle's output"
)
_LAYOUT_OBJECTS = {"field", "boilerplate", "line", "horizontalLine", "verticalLine"}
# Oracle Reports prints a field's value where boilerplate text names it: &<NAME> or &NAME.
_TEXT_REFERENCE = re.compile(r"&(?:<\s*(?P<marked>[A-Za-z][\w$#]*)\s*>|(?P<plain>[A-Za-z][\w$#]*))")
_SYSTEM_EXPRESSIONS = {
    "page": "Globals!PageNumber",
    "total": "Globals!TotalPages",
    "now": "Globals!ExecutionTime",
}
_UNCONVERTED_OBJECTS = {"image", "rectangle", "chart", "anchor", "pageBreak", "newPage"}
TRACEABLE_LAYOUT_TYPES = frozenset(_LAYOUT_OBJECTS | _UNCONVERTED_OBJECTS | {"repeatingFrame"})
_FONT_SUBSTITUTES = {
    "helvetica": "Arial",
    "courier": "Courier New",
    "times": "Times New Roman",
    "times roman": "Times New Roman",
    "times-roman": "Times New Roman",
}
_STRUCTURE = {
    "geometryInfo",
    "location",
    "font",
    "color",
    "margin",
    "advancedLayout",
    "textSegment",
    "string",
    "text",
    "formatTrigger",
    "formatTriggerSource",
    "pageNumber",
    "pageTotal",
}


@dataclass
class ConversionFinding:
    code: str
    severity: Severity
    trace_id: str | None
    message: str


@dataclass
class TraceEntry:
    trace_id: str
    kind: str
    status: Status
    placement: Placement
    rdl_elements: list[str] = field(default_factory=list)
    finding_codes: list[str] = field(default_factory=list)


@dataclass
class RdlResult:
    rdl: bytes
    trace: list[TraceEntry]
    findings: list[ConversionFinding]

    def status_counts(self) -> dict[Status, int]:
        counts: dict[Status, int] = {"auto": 0, "manual": 0, "unsupported": 0}
        for entry in self.trace:
            counts[entry.status] += 1
        return counts


Box = tuple[float, float, float, float]
Border = tuple[str, str]
LineSpan = tuple[str, float, float, str, str]


@dataclass
class _Cell:
    value: str
    trace_ids: list[str] = field(default_factory=list)
    status: Status = "auto"
    style: dict[str, str] = field(default_factory=dict)
    placeholder: bool = False
    box: Box | None = None
    borders: dict[str, Border] = field(default_factory=dict)
    offset: float = 0.0
    grow: bool = True
    shrink: bool = False


@dataclass
class _Row:
    cells: dict[str, _Cell]
    border: str | None = None
    height: float | None = None
    lines: list[LineSpan] = field(default_factory=list)
    repeat: bool = False


@dataclass
class _Member:
    group_name: str | None = None
    group_expressions: list[str] = field(default_factory=list)
    row: _Row | None = None
    children: list[_Member] = field(default_factory=list)
    keep_with_group: str | None = None
    repeat_on_new_page: bool = False
    page_break: bool = False
    keep_together: bool = False


@dataclass
class _Column:
    key: str
    label: str


@dataclass
class _FormulaOutcome:
    expression: str | None
    reason: str
    status: Status
    outside_subset: bool = False


@dataclass
class _FrameContent:
    body: list[LayoutNode] = field(default_factory=list)
    trailing: list[LayoutNode] = field(default_factory=list)
    header: list[LayoutNode] = field(default_factory=list)
    footer: list[LayoutNode] = field(default_factory=list)
    line_colour: str | None = None
    lines: dict[str, list[LayoutNode]] = field(
        default_factory=lambda: {"body": [], "trailing": [], "header": [], "footer": []}
    )


@dataclass
class _Table:
    name: str
    dataset: str
    columns: list[_Column]
    members: list[_Member]
    geometric: bool = False
    top: float | None = None


_RETURN_ONLY = re.compile(
    r"^\s*function\s+[\w$#]+\s+return\s+[\w$#.%]+\s+is\s+begin\s+return\b"
    r"(?P<expression>.+?);\s*end\b(?:\s+[\w$#]+)?\s*;\s*$",
    re.IGNORECASE | re.DOTALL,
)
_RUNNING_TOTAL = re.compile(
    r"^\s*function\s+[\w$#]+\s+return\s+number\s+is\s+begin\s+return\s+"
    r"(?:nvl\s*\(\s*:(?P<self_a>[\w$#]+)\s*,\s*0\s*\)\s*\+\s*:(?P<source_a>[\w$#]+)"
    r"|:(?P<source_b>[\w$#]+)\s*\+\s*nvl\s*\(\s*:(?P<self_b>[\w$#]+)\s*,\s*0\s*\))"
    r"\s*;\s*end\s*[\w$#]*\s*;\s*$",
    re.IGNORECASE | re.DOTALL,
)
_ORACLE_VALUE_FIELD = "ORA2PBI_VALUE"
_ORACLE_PSEUDO_COLUMNS = {"SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE", "USER", "UID"}
_VALUE_TYPES = {"date": "DateTime", "number": "Float"}


@dataclass(frozen=True)
class GenerationOptions:
    """Customer decisions that shape a generated report."""

    language: str | None = None
    default_page_size: str | None = None
    profile: str = "faithful"
    # Whether the user chose the profile, which settles whether the report is an extract.
    profile_chosen: bool = False


@dataclass
class _OracleValue:
    """A report-level formula that Oracle evaluates in its own one-row dataset."""

    column_id: str
    parameter: str
    dataset: str
    sql: str
    data_type: str
    binds: list[tuple[str, str]]


@dataclass
class _Placed:
    """A report item positioned in the body or a page section, in section inches."""

    node: LayoutNode
    cell: _Cell | None
    top: float
    left: float
    height: float
    width: float


@dataclass
class _Dataset:
    name: str
    query: Query
    fields: dict[str, str] = field(default_factory=dict)
    field_names: list[str] = field(default_factory=list)
    data_fields: dict[str, str] = field(default_factory=dict)
    field_types: dict[str, str] = field(default_factory=dict)
    calculated: dict[str, str] = field(default_factory=dict)
    selected_only: list[str] = field(default_factory=list)


class _Names:
    """Allocate unique, CLS-compliant RDL names deterministically."""

    def __init__(self) -> None:
        self._used: set[str] = set()

    def take(self, raw: str | None, fallback: str) -> str:
        base = re.sub(r"[^A-Za-z0-9_]", "_", (raw or "").strip()) or fallback
        if not base[0].isalpha():
            base = f"{fallback}_{base}"
        name = base
        suffix = 2
        while name.casefold() in self._used:
            name = f"{base}_{suffix}"
            suffix += 1
        self._used.add(name.casefold())
        return name


def _inch(value: float) -> str:
    text = f"{round(value, 4):.4f}".rstrip("0").rstrip(".")
    return f"{text or '0'}in"


def _walk(nodes: Iterable[LayoutNode]) -> Iterator[LayoutNode]:
    for node in nodes:
        yield node
        yield from _walk(node.children)


def _boilerplate_text(node: LayoutNode) -> str:
    """Return a text object's text, keeping its explicit line breaks."""
    parts = [child.text for child in _walk(node.children) if child.type == "string" and child.text]
    # Exported XML wraps each string in one newline and indentation; a newline left inside
    # a string, as in a two-line heading split across text segments, is a real line break.
    text = (
        "".join(re.sub(r"\n[ \t]*\Z", "", re.sub(r"\A\n[ \t]*", "", part)) for part in parts)
        if parts
        else (node.text or "").strip()
    )
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _layout_setting(node: LayoutNode, element: str, key: str) -> str | None:
    """Return a property from a layout node's settings child, such as generalLayout."""
    for child in node.children:
        if child.type == element and key in child.attributes:
            return child.attributes[key]
    return None


def _is_boilerplate(node: LayoutNode) -> bool:
    # Reports 12c exports write boilerplate text as a named <text> element.
    return node.type == "boilerplate" or (node.type == "text" and node.name is not None)


def _traceable(node: LayoutNode) -> bool:
    return node.type in TRACEABLE_LAYOUT_TYPES or _is_boilerplate(node)


def _box(node: LayoutNode) -> Box | None:
    geometry = node.geometry
    if geometry is None:
        return None
    values = (geometry.x, geometry.y, geometry.width, geometry.height)
    if any(value is None for value in values):
        return None
    x, y, width, height = (float(value) for value in values if value is not None)
    return x, y, width, height


def _line_visible(node: LayoutNode) -> bool:
    return (node.colour.get("linePattern") or "solid").casefold() != "transparent"


def _line_spec(node: LayoutNode) -> Border:
    colour = _colour(node.colour.get("lineColor") or "black") or "Black"
    raw = node.colour.get("lineWidth")
    width = 1.0
    if raw and re.fullmatch(r"\d+(?:\.\d+)?", raw.strip()):
        width = min(20.0, max(0.25, float(raw)))
    return colour, f"{width:g}pt"


class _Generator:
    def __init__(
        self, crd: CommonReportDefinition, options: GenerationOptions | None = None
    ) -> None:
        self.crd = crd
        self.options = options or GenerationOptions()
        self.report_id = crd.report.id
        self.findings: list[ConversionFinding] = []
        self.trace: dict[str, TraceEntry] = {}
        self.scopes = _Names()
        self.parameter_names = _Names()
        model = crd.data_model
        self.data_items = {item.id: item for item in model.data_items}
        self.derived = {column.id: column for column in model.derived_columns}
        self.groups = {group.id: group for group in model.groups}
        self.queries = {query.id: query for query in model.queries}
        self.parameters = {parameter.trace_id: parameter for parameter in crd.parameters}
        self.group_query = {group.id: group.query_ref for group in model.groups}
        self.datasets: dict[str, _Dataset] = {}
        self.report_parameters: dict[str, str] = {}
        self.group_scopes: dict[str, str] = {}
        self.chains: dict[str, list[DataGroup]] = {}
        self.converted_formulas: set[str] = set()
        self.oracle_values: dict[str, _OracleValue] = {}
        self.running_totals: dict[str, tuple[str, str, str | None]] = {}
        symbols: dict[str, list[str]] = {}
        for item in model.data_items:
            symbols.setdefault(item.name.casefold(), []).append(item.id)
        for column in model.derived_columns:
            symbols.setdefault(column.name.casefold(), []).append(column.id)
        for parameter in crd.parameters:
            symbols.setdefault(parameter.name.casefold(), []).append(parameter.trace_id)
        self.symbols = symbols
        objects = [
            node
            for node in _walk(crd.layout.sections)
            if node.type == "field" or _is_boilerplate(node)
        ]
        # Real Reports 12c exports position every object; the layout follows them exactly.
        self.geometric = (
            self.options.profile != "data-extract"
            and bool(objects)
            and all(_box(node) is not None for node in objects)
        )
        self.layout_fields = {
            node.name.casefold(): node
            for node in _walk(crd.layout.sections)
            if node.type == "field" and node.name
        }
        self.parents: dict[str, LayoutNode] = {}
        for node in _walk(crd.layout.sections):
            for child in node.children:
                self.parents[child.trace_id] = node
        self.consumed: set[str] = set()

    # Bookkeeping -----------------------------------------------------------

    def finding(self, code: str, severity: Severity, trace_id: str | None, message: str) -> None:
        if any(item.code == code and item.trace_id == trace_id for item in self.findings):
            return
        self.findings.append(ConversionFinding(code, severity, trace_id, message))

    def record(
        self,
        trace_id: str,
        kind: str,
        status: Status,
        placement: Placement,
        element: str | None = None,
    ) -> None:
        entry = self.trace.get(trace_id)
        if entry is None:
            entry = TraceEntry(trace_id, kind, status, placement)
            self.trace[trace_id] = entry
        else:
            if _STATUS_RANK[status] > _STATUS_RANK[entry.status]:
                entry.status = status
            if entry.placement != "displayed" and placement == "displayed":
                entry.placement = placement
        if element and element not in entry.rdl_elements:
            entry.rdl_elements.append(element)

    def record_element(self, trace_id: str, element: str) -> None:
        entry = self.trace.get(trace_id)
        if entry is not None and element not in entry.rdl_elements:
            entry.rdl_elements.append(element)

    # Data model -------------------------------------------------------------

    def query_chain(self, query: Query) -> list[DataGroup]:
        """Return the query's groups outermost first.

        Oracle's documented XML lists a query's groups as siblings in break
        order, so document order is the hierarchy; nested groups agree with it.
        """
        chain = [group for group in self.crd.data_model.groups if group.query_ref == query.id]
        for previous, group in zip(chain, chain[1:], strict=False):
            if group.parent is not None and group.parent != previous.id:
                self.finding(
                    "GROUP_HIERARCHY_BRANCHED",
                    "warning",
                    group.id,
                    "The query's groups do not form a single break hierarchy; they are "
                    "nested in document order and need review",
                )
        return chain

    def build_oracle_values(self) -> None:
        """Evaluate report-level formulas that only read parameters in Oracle itself.

        Oracle Reports computes such formulas, for example a default date range, before
        the queries run. The formula's own expression is run as
        ``SELECT <expression> FROM DUAL`` in a hidden parameter's default, so Oracle
        keeps its date masks, NULL handling, database clock and package functions, and
        the report queries keep their SQL unchanged.
        """
        for column in self.crd.data_model.derived_columns:
            if column.kind != "formula" or column.group_ref is not None or not column.plsql:
                continue
            value = self._oracle_value(column)
            if value is None:
                continue
            self.oracle_values[column.id] = value
            self.report_parameters[column.id] = value.parameter
            self.record(
                column.id, "formula", "auto", "dataset", f"ReportParameter:{value.parameter}"
            )
            self.record_element(column.id, f"DataSet:{value.dataset}")
            self.finding(
                "FORMULA_EVALUATED_IN_ORACLE",
                "info",
                column.id,
                "The formula is evaluated by Oracle in a hidden parameter, using its original "
                "expression, before the queries run",
            )

    def _oracle_value(self, column: DerivedColumn) -> _OracleValue | None:
        source = column.plsql or ""
        masked = mask_sql_literals_and_comments(source)
        match = _RETURN_ONLY.fullmatch(masked)
        if match is None:
            return None
        start, end = match.span("expression")
        # The structure is matched on masked text, where literals and comments are blanks,
        # so the expression is cut from the original text between the same boundaries. Any
        # literal or comment outside those boundaries makes the shape uncertain: refuse it.
        if masked[:start] != source[:start] or masked[end:] != source[end:]:
            return None
        expression = source[start:end].strip()
        if not expression:
            return None
        # A line comment at the end of the expression must not hide the rest of the query.
        separator = "\n" if "--" in expression else " "
        sql = f"SELECT {expression}{separator}AS {_ORACLE_VALUE_FIELD} FROM DUAL"
        try:
            statements = parse_oracle_sql(sql)
        except Exception:
            return None
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            return None
        selected = statements[0].expressions
        if len(selected) != 1 or any(
            isinstance(node, (exp.Select, exp.Subquery, exp.Star))
            for node in selected[0].find_all(exp.Expression)
        ):
            return None
        for node in selected[0].find_all(exp.Column):
            if node.name.upper() not in _ORACLE_PSEUDO_COLUMNS or node.table:
                return None
        binds: list[tuple[str, str]] = []
        expression_binds = _BIND.findall(masked[match.start("expression") :])
        for name in sorted({item.upper() for item in expression_binds}):
            matches = self.symbols.get(name.casefold(), [])
            if len(matches) != 1 or matches[0] not in self.parameters:
                return None
            parameter = self.report_parameters.get(matches[0])
            if parameter is None:
                return None
            binds.append((_query_parameter_name(sql, name), parameter))
        if any(isinstance(node, exp.Anonymous) for node in selected[0].find_all(exp.Anonymous)):
            self.finding(
                "FORMULA_CALLS_DATABASE_FUNCTION",
                "info",
                column.id,
                "The formula calls a database function; it runs unchanged in Oracle, so the "
                "report's account needs execute permission on it",
            )
        return _OracleValue(
            column_id=column.id,
            parameter=self.parameter_names.take(column.name, "Parameter"),
            dataset=self.scopes.take(f"{column.name}_Value", "DataSet"),
            sql=sql,
            data_type=_VALUE_TYPES.get((column.data_type or "").casefold(), "String"),
            binds=binds,
        )

    def _running_total(self, dataset: _Dataset, column: DerivedColumn) -> str | None:
        """Return the source field of a formula that adds a column to its own last value."""
        source = column.plsql or ""
        # The pattern has no literals or comments, so any in the source rules it out.
        if mask_sql_literals_and_comments(source) != source:
            return None
        match = _RUNNING_TOTAL.fullmatch(source)
        if match is None:
            return None
        own = match.group("self_a") or match.group("self_b") or ""
        source = (match.group("source_a") or match.group("source_b") or "").casefold()
        if own.casefold() != column.name.casefold():
            return None
        chain = self.chains[dataset.query.id]
        if not chain or chain[-1].id != column.group_ref:
            return None
        matches = [
            item
            for item in self.symbols.get(source, [])
            if item in self.data_items and item in dataset.fields
        ]
        return dataset.fields[matches[0]] if len(matches) == 1 else None

    def build_datasets(self) -> None:
        for query in self.crd.data_model.queries:
            name = self.scopes.take(query.name, "DataSet")
            dataset = _Dataset(name=name, query=query)
            self.datasets[query.id] = dataset
            self.chains[query.id] = self.query_chain(query)
            fields = _Names()
            items = [
                item
                for item in self.crd.data_model.data_items
                if item.group_ref is not None and self.group_query.get(item.group_ref) == query.id
            ]
            for item in items:
                field_name = fields.take(item.name, "Field")
                dataset.fields[item.id] = field_name
                dataset.field_names.append(field_name)
                dataset.data_fields[field_name] = item.select_column_ref or item.name.upper()
                field_type = _FIELD_TYPES.get((item.data_type or "").casefold())
                if field_type:
                    dataset.field_types[field_name] = field_type
                if item.select_column_ref is None and query.parse_status == "parsed":
                    self.finding(
                        "FIELD_NOT_IN_SELECT_LIST",
                        "warning",
                        item.id,
                        "The data item does not match a select-list column by name; the "
                        "field reads the column with the data item's name",
                    )
                self.record(item.id, "dataItem", "auto", "dataset", f"Field:{name}/{field_name}")
            if not items:
                # Oracle creates a default group holding every selected column.
                for selected in query.selected_columns:
                    field_name = fields.take(selected, "Field")
                    dataset.field_names.append(field_name)
                    dataset.data_fields[field_name] = selected
                    dataset.selected_only.append(field_name)
            for group in self.chains[query.id]:
                self.group_scopes[group.id] = self.scopes.take(group.name, "Group")
            formulas = [
                column
                for column in self.crd.data_model.derived_columns
                if column.kind == "formula"
                and column.group_ref is not None
                and self.group_query.get(column.group_ref) == query.id
            ]
            for column in formulas:
                dataset.fields[column.id] = fields.take(column.name, "Field")
            self._formula_fields(dataset, formulas)

    def _formula_fields(self, dataset: _Dataset, formulas: list[DerivedColumn]) -> None:
        """Add a query's formulas as calculated fields, or record why each cannot be one."""
        for column in formulas:
            source_field = self._running_total(dataset, column)
            if source_field is None:
                continue
            self.running_totals[column.id] = (source_field, dataset.name, column.group_ref)
            self.record(column.id, "formula", "auto", "not_displayed")
            self.finding(
                "FORMULA_RUNNING_TOTAL",
                "info",
                column.id,
                "The formula adds a column to its previous value, so it is shown as a running "
                "sum over the dataset in Oracle's group order. Oracle restarts the total after "
                "an empty value, whereas the running sum skips it",
            )
        running = [column for column in formulas if column.id in self.running_totals]
        formulas = [column for column in formulas if column.id not in self.running_totals]
        for column in running:
            dataset.fields.pop(column.id, None)
        outcomes = {column.id: self._translate_formula(dataset, column) for column in formulas}
        outcomes.update(
            {
                column.id: _FormulaOutcome(None, "FORMULA_USES_UNCONVERTED_FORMULA", "manual")
                for column in running
            }
        )
        # A formula that uses a formula left out of the dataset cannot be added either.
        # The CRD has already made circular references manual.
        changed = True
        while changed:
            changed = False
            for column in formulas:
                if outcomes[column.id].expression is None or column.translation is None:
                    continue
                used = column_references(column.translation.expression) & outcomes.keys()
                if any(outcomes[reference].expression is None for reference in used):
                    outcomes[column.id] = _FormulaOutcome(
                        None, "FORMULA_USES_UNCONVERTED_FORMULA", "manual"
                    )
                    changed = True
        for column in formulas:
            outcome = outcomes[column.id]
            if outcome.expression is None or column.translation is None:
                dataset.fields.pop(column.id, None)
                self.record(column.id, "formula", outcome.status, "not_converted")
                self.finding(
                    outcome.reason,
                    "warning",
                    column.id,
                    _FORMULA_MESSAGES.get(outcome.reason)
                    or (
                        _FORMULA_OUTSIDE_SUBSET
                        if outcome.outside_subset
                        else _FORMULA_NOT_CALCULATED
                    ),
                )
                continue
            expression = column.translation.expression
            field_name = dataset.fields[column.id]
            dataset.field_names.append(field_name)
            dataset.calculated[field_name] = outcome.expression
            self.converted_formulas.add(column.id)
            self.record(
                column.id, "formula", "auto", "dataset", f"Field:{dataset.name}/{field_name}"
            )
            if uses_system_value(expression):
                self.finding(
                    "SYSDATE_AS_EXECUTION_TIME",
                    "info",
                    column.id,
                    "SYSDATE is the database clock in Oracle; the report uses the report "
                    "server's execution time, which is UTC in the Power BI service",
                )
            if _has_arithmetic(expression):
                self.finding(
                    "FORMULA_NULL_SEMANTICS_REVIEW",
                    "info",
                    column.id,
                    "Oracle arithmetic with NULL returns NULL; report expressions treat a "
                    "missing value as zero, so review columns that can be empty",
                )
            if uses_approximate_mask(expression):
                self.finding("FORMAT_MASK_APPROXIMATED", "info", column.id, _APPROXIMATE_MASK)

    def _translate_formula(self, dataset: _Dataset, column: DerivedColumn) -> _FormulaOutcome:
        translation = column.translation
        if translation is None or translation.status != "auto" or translation.expression is None:
            status: Status = (
                "unsupported" if translation and translation.status == "unsupported" else "manual"
            )
            reason = (translation.reason_code if translation else None) or "FORMULA_NOT_CONVERTED"
            return _FormulaOutcome(None, reason, status, outside_subset=True)
        for reference in sorted(column_references(translation.expression)):
            target = self.derived.get(reference)
            if target is not None and target.kind == "summary":
                return _FormulaOutcome(None, "FORMULA_REFERENCES_SUMMARY", "manual")
            if target is not None and target.kind == "placeholder":
                return _FormulaOutcome(None, "FORMULA_REFERENCES_PLACEHOLDER", "manual")
            if reference not in dataset.fields:
                return _FormulaOutcome(None, "FORMULA_CROSS_QUERY_REFERENCE", "manual")
        try:
            rendered = render_expression(
                translation.expression, dataset.fields, self.report_parameters
            )
        except ExpressionError as exc:
            return _FormulaOutcome(None, exc.reason_code, "manual")
        return _FormulaOutcome(rendered, "", "auto")

    def build_parameters(self) -> None:
        for parameter in self.crd.parameters:
            if parameter.kind == "system":
                self.record(parameter.trace_id, "parameter", "manual", "not_converted")
                self.finding(
                    "SYSTEM_PARAMETER_NOT_CONVERTED",
                    "info",
                    parameter.trace_id,
                    "Oracle system parameters such as DESTYPE control output and "
                    "distribution; use Power BI export and subscriptions instead",
                )
                continue
            name = self.parameter_names.take(parameter.name, "Parameter")
            self.report_parameters[parameter.trace_id] = name
            self.record(
                parameter.trace_id, "parameter", "auto", "displayed", f"ReportParameter:{name}"
            )
            if parameter.validation_trigger:
                self.record(parameter.trace_id, "parameter", "manual", "displayed")
                self.finding(
                    "VALIDATION_TRIGGER_NOT_CONVERTED",
                    "warning",
                    parameter.trace_id,
                    "Parameter validation triggers have no paginated-report equivalent; "
                    "move the rule into the query or document it",
                )

    # Layout ------------------------------------------------------------------

    def frames(self) -> dict[str, LayoutNode]:
        groups_by_name: dict[str, list[str]] = {}
        for group in self.crd.data_model.groups:
            groups_by_name.setdefault(group.name.casefold(), []).append(group.id)
        frames: dict[str, LayoutNode] = {}
        for node in _walk(self.crd.layout.sections):
            if node.type != "repeatingFrame":
                continue
            matches = groups_by_name.get((node.source_ref or "").casefold(), [])
            if len(matches) != 1:
                self.record(node.trace_id, "repeatingFrame", "manual", "not_converted")
                self.finding(
                    "LAYOUT_FRAME_UNRESOLVED",
                    "warning",
                    node.trace_id,
                    "The repeating frame's source does not identify exactly one group; "
                    "its contents are not placed",
                )
                continue
            if matches[0] in frames:
                self.record(node.trace_id, "repeatingFrame", "manual", "not_converted")
                self.finding(
                    "LAYOUT_FRAME_DUPLICATE",
                    "warning",
                    node.trace_id,
                    "A second repeating frame over the same group is not placed",
                )
                continue
            frames[matches[0]] = node
            if node.print_direction and node.print_direction.casefold() not in {"down", "default"}:
                self.finding(
                    "PRINT_DIRECTION_NOT_CONVERTED",
                    "warning",
                    node.trace_id,
                    "Only the down print direction is converted; the frame repeats down",
                )
        return frames

    def frame_content(self, frame: LayoutNode) -> _FrameContent:
        """Split a frame's objects into rows before and after its nested frames."""
        content = _FrameContent()
        seen_frame = False

        def visit(nodes: list[LayoutNode], target: list[LayoutNode]) -> None:
            nonlocal seen_frame
            for node in nodes:
                if node.type == "repeatingFrame":
                    seen_frame = True
                    continue
                if node.type in {"header", "footer"} and target is content.body:
                    visit(
                        node.children, content.header if node.type == "header" else content.footer
                    )
                    continue
                box = _box(node)
                if (
                    self.geometric
                    and node.type in {"line", "horizontalLine"}
                    and box is not None
                    and box[3] <= 0.01
                ):
                    region = (
                        "trailing"
                        if target is content.body and seen_frame
                        else next(
                            key
                            for key, value in (
                                ("body", content.body),
                                ("header", content.header),
                                ("footer", content.footer),
                            )
                            if value is target
                        )
                    )
                    content.lines[region].append(node)
                    self.consumed.add(node.trace_id)
                    continue
                if self.geometric and node.type == "line":
                    self.record(node.trace_id, node.type, "manual", "not_converted")
                    self.finding(
                        "LAYOUT_OBJECT_NOT_CONVERTED",
                        "warning",
                        node.trace_id,
                        "A vertical line inside a repeating frame is not converted; add it in "
                        "Report Builder if it is needed",
                    )
                    continue
                if node.type in {"line", "horizontalLine"}:
                    colour = node.colour.get("lineColor") or "Black"
                    content.line_colour = _COLOURS.get(colour.casefold(), "Black")
                    self.record(node.trace_id, "line", "auto", "displayed")
                    self.finding(
                        "LINE_AS_BORDER",
                        "info",
                        node.trace_id,
                        "A line inside a repeating frame is drawn as a top border on the "
                        "frame's row",
                    )
                    continue
                if node.type == "field" or _is_boilerplate(node):
                    self.consumed.add(node.trace_id)
                    # Oracle prints objects that follow a nested frame after its records.
                    trailing = target is content.body and seen_frame
                    (content.trailing if trailing else target).append(node)
                    continue
                if node.type in _UNCONVERTED_OBJECTS or node.type == "verticalLine":
                    self.record(node.trace_id, node.type, "manual", "not_converted")
                    self.finding(
                        "LAYOUT_OBJECT_NOT_CONVERTED",
                        "warning",
                        node.trace_id,
                        "This layout object is not converted; recreate it in Report Builder "
                        "if it is needed",
                    )
                    continue
                if node.type in _STRUCTURE:
                    continue
                visit(node.children, target)

        visit(frame.children, content.body)
        return content

    def resolve_source(self, node: LayoutNode) -> tuple[str, str | None]:
        """Classify a field's source as system, component, ambiguous or unresolved."""
        source = (node.source_ref or "").strip()
        normalised = re.sub(r"[\s_&]", "", source).upper()
        if normalised in _SYSTEM_SOURCES:
            return "system:" + _SYSTEM_SOURCES[normalised], None
        matches = self.symbols.get(source.casefold(), []) if source else []
        if len(matches) > 1:
            return "ambiguous", None
        if not matches:
            return "unresolved", None
        return "component", matches[0]

    def placeholder(self, label: str, trace_ids: list[str], status: Status = "manual") -> _Cell:
        text = f"[Manual: {label}]" if status == "manual" else f"[Unsupported: {label}]"
        return _Cell(
            value=text,
            trace_ids=trace_ids,
            status=status,
            style={"Color": "DarkRed", "FontStyle": "Italic"},
            placeholder=True,
        )

    def node_style(self, node: LayoutNode) -> dict[str, str]:
        style: dict[str, str] = {}
        family = node.font.get("font") or node.font.get("fontFamily")
        if family:
            substitute = _FONT_SUBSTITUTES.get(family.strip().casefold())
            if substitute:
                self.finding(
                    "FONT_SUBSTITUTED",
                    "info",
                    node.trace_id,
                    "A PostScript base font is replaced by its Windows equivalent, which the "
                    "Power BI service supports",
                )
            style["FontFamily"] = substitute or _literal_value(family)
        size = node.font.get("fontSize")
        if size and re.fullmatch(r"\d+(?:\.\d+)?", size):
            style["FontSize"] = f"{size}pt"
        weight = (node.font.get("fontStyle") or "").casefold()
        if "bold" in weight:
            style["FontWeight"] = "Bold"
        if "italic" in weight:
            style["FontStyle"] = "Italic"
        if "underline" in weight:
            style["TextDecoration"] = "Underline"
        alignment = node.font.get("textAlign")
        if alignment in {"Left", "Right", "Center"}:
            style["TextAlign"] = alignment
        if (node.colour.get("fillPattern") or "").casefold() == "solid":
            fill = _colour(node.colour.get("fillColor") or "")
            if fill:
                style["BackgroundColor"] = fill
        colour = node.colour.get("textColor") or node.font.get("textColor")
        if colour:
            converted = _colour(colour)
            if converted:
                style["Color"] = converted
            else:
                self.finding(
                    "STYLE_COLOUR_NOT_CONVERTED",
                    "info",
                    node.trace_id,
                    "The text colour is not a recognised colour name; the default is used",
                )
        if node.format_mask:
            mask = convert_format_mask(node.format_mask)
            if mask is None:
                self.finding(
                    "FORMAT_MASK_NOT_CONVERTED",
                    "warning",
                    node.trace_id,
                    "The Oracle format mask is not converted; the value is shown unformatted",
                )
            else:
                style["Format"] = mask.net_format
                if mask.approximate:
                    self.finding(
                        "FORMAT_MASK_APPROXIMATED",
                        "info",
                        node.trace_id,
                        _APPROXIMATE_MASK,
                    )
        return style

    # Cells ---------------------------------------------------------------------

    def level_of(self, chain: list[DataGroup], group_ref: str | None) -> int:
        for index, group in enumerate(chain):
            if group.id == group_ref:
                return index
        return -1

    def component_cell(
        self,
        component_id: str,
        dataset: _Dataset,
        chain: list[DataGroup],
        row_level: int,
        context_trace: list[str],
    ) -> _Cell:
        trace_ids = [*context_trace, component_id]
        if component_id in self.data_items:
            item = self.data_items[component_id]
            field_name = dataset.fields.get(component_id)
            if field_name is None:
                self.record(component_id, "dataItem", "manual", "displayed")
                self.finding(
                    "FIELD_FROM_OTHER_QUERY",
                    "warning",
                    component_id,
                    "The field belongs to another query's data and cannot be shown in this "
                    "table without a lookup or subreport",
                )
                return self.placeholder(item.name, trace_ids)
            item_level = self.level_of(chain, item.group_ref)
            return _Cell(self.field_value(field_name, item_level, row_level), trace_ids)
        if component_id in self.parameters:
            parameter = self.parameters[component_id]
            name = self.report_parameters.get(component_id)
            if name is None:
                return self.placeholder(parameter.name, trace_ids)
            return _Cell(f"=Parameters!{name}.Value", trace_ids)
        if component_id in self.oracle_values:
            parameter_name = self.oracle_values[component_id].parameter
            return _Cell(f"=Parameters!{parameter_name}.Value", trace_ids)
        if component_id in self.running_totals:
            source_field, scope, group_ref = self.running_totals[component_id]
            if self.level_of(chain, group_ref) == row_level:
                self.record(component_id, "formula", "auto", "displayed")
                expression = f'=RunningValue(Fields!{source_field}.Value, Sum, "{scope}")'
                return _Cell(expression, trace_ids)
            self.record(component_id, "formula", "manual", "displayed")
            self.finding(
                "FORMULA_RUNNING_TOTAL_PLACEMENT",
                "warning",
                component_id,
                "The running total is shown outside its own group's rows; it is a placeholder",
            )
            return self.placeholder(self.derived[component_id].name, trace_ids)
        column = self.derived[component_id]
        if column.kind == "formula":
            field_name = dataset.fields.get(component_id)
            if field_name is None or component_id not in self.converted_formulas:
                translation = column.translation
                status: Status = (
                    "unsupported"
                    if translation is not None and translation.status == "unsupported"
                    else "manual"
                )
                if component_id not in self.trace:
                    self.record(component_id, "formula", status, "not_converted")
                return self.placeholder(column.name, trace_ids, status)
            item_level = self.level_of(chain, column.group_ref)
            return _Cell(self.field_value(field_name, item_level, row_level), trace_ids)
        if column.kind == "placeholder":
            self.record(component_id, "placeholder", "manual", "displayed")
            return self.placeholder(column.name, trace_ids)
        return self.summary_cell(column, dataset, chain, row_level, trace_ids)

    def field_value(self, field_name: str, item_level: int, row_level: int) -> str:
        # A value from a deeper group varies inside the row's scope, so show its first value.
        if item_level > row_level:
            return f"=First(Fields!{field_name}.Value)"
        return f"=Fields!{field_name}.Value"

    def summary_cell(
        self,
        column: DerivedColumn,
        dataset: _Dataset,
        chain: list[DataGroup],
        row_level: int,
        trace_ids: list[str],
    ) -> _Cell:
        translation = column.translation
        if translation is None or translation.status != "auto":
            status: Status = (
                "unsupported"
                if translation is not None and translation.status == "unsupported"
                else "manual"
            )
            self.record(column.id, "summary", status, "displayed")
            self.finding(
                (translation.reason_code if translation else None) or "SUMMARY_NOT_CONVERTED",
                "warning",
                column.id,
                "The summary is not translated automatically; it is shown as a placeholder",
            )
            return self.placeholder(column.name, trace_ids, status)
        function = _AGGREGATES.get((column.function or "").casefold())
        source = column.source_ref
        source_field = dataset.fields.get(source or "")
        if function is None or source is None or source_field is None:
            reason = (
                "SUMMARY_OF_SUMMARY_NOT_CONVERTED"
                if source in self.derived and self.derived[source].kind == "summary"
                else "SUMMARY_SOURCE_NOT_IN_DATASET"
            )
            self.record(column.id, "summary", "manual", "displayed")
            self.finding(
                reason,
                "warning",
                column.id,
                "The summary's source is not a field of this table's dataset; it is shown "
                "as a placeholder",
            )
            return self.placeholder(column.name, trace_ids)
        if column.reset_ref == "report":
            reset_level = -1
            reset_scope = dataset.name
        else:
            reset_level = self.level_of(chain, column.reset_ref)
            reset_scope = self.group_scopes.get(column.reset_ref or "", "")
            if reset_level < 0 or not reset_scope:
                self.record(column.id, "summary", "manual", "displayed")
                self.finding(
                    "SUMMARY_RESET_NOT_IN_TABLE",
                    "warning",
                    column.id,
                    "The summary resets at a group outside this table; it is shown as a "
                    "placeholder",
                )
                return self.placeholder(column.name, trace_ids)
        argument = f"Fields!{source_field}.Value"
        if row_level == reset_level:
            value = f'={function}({argument}, "{reset_scope}")'
        elif row_level > reset_level and function in _RUNNING_AGGREGATES:
            # Oracle prints a summary below its reset group as the running value so far.
            value = f'=RunningValue({argument}, {function}, "{reset_scope}")'
            self.finding(
                "SUMMARY_AS_RUNNING_VALUE",
                "info",
                column.id,
                "The summary is displayed below its reset group, so it is shown as a running "
                "value, as Oracle Reports prints it",
            )
        else:
            self.record(column.id, "summary", "manual", "displayed")
            self.finding(
                "SUMMARY_ABOVE_RESET_GROUP",
                "warning",
                column.id,
                "The summary is displayed outside the group it resets at; Oracle prints the "
                "last computed value, which has no direct equivalent",
            )
            return self.placeholder(column.name, trace_ids)
        self.record(column.id, "summary", "auto", "displayed")
        return _Cell(value, trace_ids)

    def layout_cell(
        self,
        node: LayoutNode,
        dataset: _Dataset,
        chain: list[DataGroup],
        row_level: int,
    ) -> _Cell:
        if _is_boilerplate(node):
            text_cell = self.text_cell(node)
            text_cell.box, text_cell.borders = _box(node), self.node_borders(node)
            self.apply_elasticity(text_cell, node)
            return text_cell
        kind, component = self.resolve_source(node)
        label = node.source_ref or node.name or "field"
        cell: _Cell
        if kind == "system:now":
            cell = _Cell("=Globals!ExecutionTime", [node.trace_id])
            self.finding(
                "SYSDATE_AS_EXECUTION_TIME",
                "info",
                node.trace_id,
                "The current date comes from the report server; in the Power BI service it is UTC",
            )
        elif kind.startswith("system:"):
            cell = self.placeholder(label, [node.trace_id])
            self.finding(
                "PAGE_NUMBER_IN_BODY",
                "warning",
                node.trace_id,
                "Page numbers are available only in the page header and footer",
            )
        elif kind == "component" and component is not None:
            cell = self.component_cell(component, dataset, chain, row_level, [node.trace_id])
            if component in self.data_items:
                self.record(component, "dataItem", "auto", "displayed")
            elif component in self.converted_formulas:
                self.record(component, "formula", "auto", "displayed")
        else:
            code = "FIELD_SOURCE_AMBIGUOUS" if kind == "ambiguous" else "FIELD_SOURCE_UNRESOLVED"
            cell = self.placeholder(label, [node.trace_id])
            self.finding(
                code,
                "warning",
                node.trace_id,
                "The field's source does not identify exactly one column or parameter",
            )
        if not cell.placeholder:
            cell.style.update(self.node_style(node))
        elif "TextAlign" in self.node_style(node):
            cell.style["TextAlign"] = self.node_style(node)["TextAlign"]
        cell.box, cell.borders = _box(node), self.node_borders(node)
        self.apply_elasticity(cell, node)
        self.record(node.trace_id, "field", cell.status, "displayed")
        return cell

    def apply_elasticity(self, cell: _Cell, node: LayoutNode) -> None:
        """Map Oracle vertical elasticity to CanGrow and CanShrink in positioned layouts."""
        if not self.geometric:
            return
        elasticity = (_layout_setting(node, "generalLayout", "verticalElasticity") or "fixed")
        elasticity = elasticity.casefold()
        cell.grow = elasticity in {"expand", "variable"}
        cell.shrink = elasticity in {"contract", "variable"}

    def node_borders(self, node: LayoutNode) -> dict[str, Border]:
        """Return a box border for an object whose line pattern Oracle draws."""
        if "linePattern" not in node.colour or not _line_visible(node):
            return {}
        spec = _line_spec(node)
        return {side: spec for side in ("Top", "Bottom", "Left", "Right")}

    # Tables --------------------------------------------------------------------

    def group_member(self, group: DataGroup, dataset: _Dataset, leaf: bool) -> _Member:
        scope = self.group_scopes[group.id]
        member = _Member(group_name=scope)
        if leaf and group is self.chains[dataset.query.id][-1]:
            return member
        expressions = [
            f"=Fields!{dataset.fields[item.id]}.Value"
            for item in self.crd.data_model.data_items
            if item.group_ref == group.id
            and item.name in group.break_columns
            and item.id in dataset.fields
        ]
        if not expressions:
            self.finding(
                "GROUP_WITHOUT_BREAK_COLUMNS",
                "warning",
                group.id,
                "The group has no break columns, so its rows are not grouped",
            )
            member.group_name = None
        member.group_expressions = expressions
        return member

    def layout_table(self, dataset: _Dataset, frames: dict[str, LayoutNode]) -> _Table | None:
        chain = self.chains[dataset.query.id]
        framed = [index for index, group in enumerate(chain) if group.id in frames]
        if not framed:
            return None
        deepest = max(framed)
        columns: dict[str, _Column] = {}

        def cells(nodes: list[LayoutNode], level: int) -> dict[str, _Cell]:
            row: dict[str, _Cell] = {}
            for node in nodes:
                row[node.trace_id] = self.layout_cell(node, dataset, chain, level)
                if node.trace_id not in columns:
                    label = "" if _is_boilerplate(node) else (node.source_ref or "")
                    columns[node.trace_id] = _Column(node.trace_id, label)
            return row

        def edges(level: int) -> tuple[list[_Member], list[_Member]]:
            following = next((index for index in framed if index > level), None)
            if following is None:
                return [], []
            content = self.frame_content(frames[chain[following].id])
            before = [_Member(row=_Row(cells(content.header, level)), keep_with_group="After")]
            after = [_Member(row=_Row(cells(content.footer, level)), keep_with_group="Before")]
            return (before if content.header else []), (after if content.footer else [])

        def build(level: int) -> _Member:
            group = chain[level]
            member = self.group_member(group, dataset, leaf=level == deepest)
            scope = self.group_scopes[group.id]
            self.record(group.id, "group", "auto", "displayed", f"Group:{scope}")
            frame = frames.get(group.id)
            content = _FrameContent()
            if frame is not None:
                content = self.frame_content(frame)
                self.record(frame.trace_id, "repeatingFrame", "auto", "displayed", f"Group:{scope}")
            if level == deepest:
                row_nodes = content.body + content.trailing
                member.row = _Row(cells(row_nodes, level), border=content.line_colour)
                return member
            if content.body:
                member.children.append(
                    _Member(
                        row=_Row(cells(content.body, level), border=content.line_colour),
                        keep_with_group="After",
                    )
                )
            before, after = edges(level) if frame is not None else ([], [])
            member.children.extend(before)
            member.children.append(build(level + 1))
            member.children.extend(after)
            if content.trailing:
                member.children.append(
                    _Member(row=_Row(cells(content.trailing, level)), keep_with_group="Before")
                )
            return member

        before, after = edges(-1)
        top = build(0)
        for group in chain[deepest + 1 :]:
            self.record(group.id, "group", "auto", "not_displayed")
        return self._table(dataset, list(columns.values()), [*before, top, *after])

    def data_table(self, dataset: _Dataset) -> _Table | None:
        """Lay out every column of a query when the report has no usable layout."""
        chain = self.chains[dataset.query.id]
        columns: list[_Column] = []
        if not chain:
            if not dataset.selected_only:
                return None
            row = {name: _Cell(f"=Fields!{name}.Value") for name in dataset.selected_only}
            columns = [_Column(name, name) for name in dataset.selected_only]
            member = _Member(group_name=self.scopes.take(f"{dataset.name}_Details", "Details"))
            member.row = _Row(row)
            return self._table(dataset, columns, [member])
        level_items: list[list[str]] = []
        level_summaries: list[list[str]] = [[] for _ in chain]
        report_summaries: list[str] = []
        for group in chain:
            ids = [item.id for item in self.crd.data_model.data_items if item.group_ref == group.id]
            ids += [
                column.id
                for column in self.crd.data_model.derived_columns
                if column.group_ref == group.id and column.kind != "summary"
            ]
            level_items.append(ids)
        for column in self.crd.data_model.derived_columns:
            if column.kind != "summary":
                continue
            source_query = self._component_query(column.source_ref)
            if source_query != dataset.query.id:
                continue
            reset_level = (
                -1 if column.reset_ref == "report" else self.level_of(chain, column.reset_ref)
            )
            if reset_level < 0:
                report_summaries.append(column.id)
            else:
                level_summaries[reset_level].append(column.id)
        for ids in (*level_items, *level_summaries, report_summaries):
            for component in ids:
                columns.append(_Column(component, self._component_name(component)))

        def cells(ids: list[str], level: int) -> dict[str, _Cell]:
            return {
                component: self.component_cell(component, dataset, chain, level, [])
                for component in ids
            }

        def build(level: int) -> _Member:
            group = chain[level]
            lowest = level == len(chain) - 1
            member = self.group_member(group, dataset, leaf=lowest)
            scope = self.group_scopes[group.id]
            self.record(group.id, "group", "auto", "displayed", f"Group:{scope}")
            if lowest:
                member.row = _Row(cells(level_items[level] + level_summaries[level], level))
                return member
            member.children.append(
                _Member(row=_Row(cells(level_items[level], level)), keep_with_group="After")
            )
            member.children.append(build(level + 1))
            if level_summaries[level]:
                member.children.append(
                    _Member(
                        row=_Row(cells(level_summaries[level], level)), keep_with_group="Before"
                    )
                )
            return member

        members = [build(0)]
        if report_summaries:
            members.append(_Member(row=_Row(cells(report_summaries, -1)), keep_with_group="Before"))
        displayed = [
            component
            for ids in (*level_items, *level_summaries, report_summaries)
            for component in ids
        ]
        for component in displayed:
            if component in self.data_items:
                self.record(component, "dataItem", "auto", "displayed")
            elif component in self.converted_formulas:
                self.record(component, "formula", "auto", "displayed")
        return self._table(dataset, columns, members)

    def _component_query(self, component_id: str | None) -> str | None:
        if component_id in self.data_items:
            return self.group_query.get(self.data_items[component_id].group_ref or "")
        if component_id in self.derived:
            return self.group_query.get(self.derived[component_id].group_ref or "")
        return None

    def _component_name(self, component_id: str) -> str:
        if component_id in self.data_items:
            return self.data_items[component_id].name
        return self.derived[component_id].name

    def _table(self, dataset: _Dataset, columns: list[_Column], members: list[_Member]) -> _Table:
        header = _Row(
            {
                column.key: _Cell(_literal_value(column.label), style={"FontWeight": "Bold"})
                for column in columns
            }
        )
        name = self.scopes.take(f"{dataset.name}_Table", "Table")
        heading = _Member(row=header, keep_with_group="After", repeat_on_new_page=True)
        return _Table(
            name=name,
            dataset=dataset.name,
            columns=columns,
            members=self.repeated_together([heading, *members]),
        )

    def repeated_together(self, members: list[_Member]) -> list[_Member]:
        """Give the rows above each group one repeat setting, which the RDL format requires.

        When one of them repeats on every page, the others do too, so no heading is lost.
        """
        above: list[_Member] = []
        for member in members:
            self.repeated_together(member.children)
            if member.group_name is None:
                above.append(member)
                continue
            kept = [item for item in above if item.keep_with_group == "After"]
            if len({item.repeat_on_new_page for item in kept}) > 1:
                for item in kept:
                    if item.repeat_on_new_page:
                        continue
                    item.repeat_on_new_page = True
                    for cell in item.row.cells.values() if item.row is not None else []:
                        self.finding(
                            "HEADING_ROWS_REPEATED_TOGETHER",
                            "info",
                            cell.trace_ids[0] if cell.trace_ids else None,
                            "The heading repeats on each page because another heading above the "
                            "same group does, and the RDL format does not let them differ",
                        )
            above = []
        return members

    # Geometric layout --------------------------------------------------------------

    def layout_rows(
        self,
        nodes: list[LayoutNode],
        lines: list[LayoutNode],
        dataset: _Dataset,
        chain: list[DataGroup],
        level: int,
    ) -> list[_Row]:
        """Split positioned objects into rows by their vertical position, as Oracle prints them."""
        placed = sorted(
            (node for node in nodes if _box(node) is not None),
            key=lambda node: (_box(node) or (0, 0, 0, 0))[1::-1],
        )
        bands: list[list[LayoutNode]] = []
        tops: list[float] = []
        bottoms: list[float] = []
        for node in placed:
            x, y, width, height = _box(node) or (0.0, 0.0, 0.0, 0.0)
            if bands and y < bottoms[-1] - 0.02:
                bands[-1].append(node)
                bottoms[-1] = max(bottoms[-1], y + height)
            else:
                bands.append([node])
                tops.append(y)
                bottoms.append(y + height)
        rows: list[_Row] = []
        for index, band in enumerate(bands):
            cells = {node.trace_id: self.layout_cell(node, dataset, chain, level) for node in band}
            # Oracle places each object at its own y; the offset within the row is kept as
            # top padding, so the vertical spacing matches the paper layout.
            for node in band:
                offset = ((_box(node) or (0.0, 0.0, 0.0, 0.0))[1]) - tops[index]
                cells[node.trace_id].offset = max(0.0, round(offset, 4))
            repeat = any(
                (_layout_setting(node, "advancedLayout", "printObjectOnPage") or "").casefold()
                == "allpage"
                for node in band
            )
            height = bottoms[index] - tops[index]
            if index + 1 < len(bands):
                height = max(height, tops[index + 1] - tops[index])
            rows.append(_Row(cells, height=max(round(height, 4), 0.05), repeat=repeat))
        for line in lines:
            box = _box(line)
            if box is None:
                continue
            x, y, width, _ = box
            if not _line_visible(line):
                self.record(line.trace_id, "line", "auto", "not_displayed")
                continue
            self.record(line.trace_id, "line", "auto", "displayed")
            if not rows:
                rows.append(_Row({}, height=0.05))
                tops.append(y)
                bottoms.append(y)
            above = [index for index in range(len(rows)) if (tops[index] + bottoms[index]) / 2 <= y]
            colour, line_width = _line_spec(line)
            if above:
                rows[above[-1]].lines.append(("Bottom", x, x + width, colour, line_width))
            else:
                rows[0].lines.append(("Top", x, x + width, colour, line_width))
        return rows

    def owner_query(self, node: LayoutNode) -> str | None:
        """Return the query whose data a field shows, or None for text and report values."""
        if node.type != "field":
            return None
        kind, component = self.resolve_source(node)
        if kind != "component" or component is None:
            return None
        if component in self.data_items:
            return self.group_query.get(self.data_items[component].group_ref or "")
        column = self.derived.get(component)
        if column is None:
            return None
        if column.kind == "summary":
            return self._component_query(column.source_ref)
        return self.group_query.get(column.group_ref or "")

    def extract_hint(self, tables: list[_Table]) -> None:
        """Flag a report whose name or paper layout suggests that it is a data extract.

        Reports run with DESFORMAT=DELIMITEDDATA export the data model, not the layout, so
        a layout that shows almost none of its query's columns usually means the users
        receive a data extract. Nothing is flagged once the user has chosen a profile.
        """
        if self.options.profile_chosen:
            return
        if suggests_data_extract(PurePosixPath(self.crd.report.source.path).stem):
            self.finding(
                "NAME_LOOKS_LIKE_DATA_EXTRACT",
                "warning",
                None,
                "The report's name suggests a CSV or data extract. If its users open the output "
                "as data, choose the data-extract profile for it",
            )
        shown = {
            entry.trace_id
            for entry in self.trace.values()
            if entry.kind == "dataItem" and entry.placement == "displayed"
        }
        for table in tables:
            dataset = next(
                (item for item in self.datasets.values() if item.name == table.dataset), None
            )
            if dataset is None:
                continue
            items = [item for item in dataset.fields if item in self.data_items]
            visible = [item for item in items if item in shown]
            if len(items) >= 3 and len(visible) <= 1:
                self.finding(
                    "LAYOUT_LOOKS_LIKE_DATA_EXTRACT",
                    "warning",
                    None,
                    f"The paper layout shows {len(visible)} of the {len(items)} columns of a "
                    "query. If Oracle runs this report as a CSV or delimited-data extract, "
                    "choose the data-extract profile for it",
                )
                return

    def paginate(self, member: _Member, frame: LayoutNode) -> None:
        """Translate a repeating frame's pagination properties to its table group."""
        records = frame.attributes.get("maxRecordsPerPage")
        if records == "1":
            if member.group_name is None:
                self.finding(
                    "PAGE_BREAK_NOT_CONVERTED",
                    "warning",
                    frame.trace_id,
                    "Oracle prints one record of this frame per page, but its group has no "
                    "break columns, so no page break is added",
                )
            else:
                member.page_break = True
                self.finding(
                    "PAGE_BREAK_PER_RECORD",
                    "info",
                    frame.trace_id,
                    "Oracle prints one record of this frame per page; the group starts a new "
                    "page between instances",
                )
        elif records:
            self.finding(
                "PAGE_RECORDS_LIMIT_NOT_CONVERTED",
                "warning",
                frame.trace_id,
                "Oracle limits the records of this frame on each page; only one record per "
                "page has a paginated-report equivalent",
            )
        if (_layout_setting(frame, "generalLayout", "pageProtect") or "").casefold() == "yes":
            member.keep_together = True

    def container_of(self, frame: LayoutNode) -> LayoutNode | None:
        """Return the outermost plain frame that encloses a repeating frame, if any."""
        container: LayoutNode | None = None
        parent = self.parents.get(frame.trace_id)
        while parent is not None and parent.type in {"frame", "repeatingFrame"}:
            if parent.type == "frame":
                container = parent
            parent = self.parents.get(parent.trace_id)
        return container

    def container_objects(self, container: LayoutNode) -> tuple[list[LayoutNode], list[LayoutNode]]:
        objects: list[LayoutNode] = []
        lines: list[LayoutNode] = []

        def visit(nodes: list[LayoutNode]) -> None:
            for node in nodes:
                if node.type == "repeatingFrame":
                    continue
                if node.type == "field" or _is_boilerplate(node):
                    objects.append(node)
                    continue
                box = _box(node)
                if node.type in {"line", "horizontalLine"} and box is not None and box[3] <= 0.01:
                    lines.append(node)
                    continue
                if node.type in _STRUCTURE:
                    continue
                visit(node.children)

        visit(container.children)
        return objects, lines

    def geometric_table(self, dataset: _Dataset, frames: dict[str, LayoutNode]) -> _Table | None:
        chain = self.chains[dataset.query.id]
        framed = [index for index, group in enumerate(chain) if group.id in frames]
        if not framed:
            return None
        deepest = max(framed)

        def rows(content: _FrameContent, keys: tuple[str, ...], level: int) -> list[_Row]:
            nodes = [node for key in keys for node in getattr(content, key)]
            lines = [node for key in keys for node in content.lines[key]]
            return self.layout_rows(nodes, lines, dataset, chain, level)

        def edges(level: int) -> tuple[list[_Member], list[_Member]]:
            following = next((index for index in framed if index > level), None)
            if following is None:
                return [], []
            content = self.frame_content(frames[chain[following].id])
            before = [
                _Member(row=row, keep_with_group="After")
                for row in rows(content, ("header",), level)
            ]
            after = [
                _Member(row=row, keep_with_group="Before")
                for row in rows(content, ("footer",), level)
            ]
            return before, after

        def build(level: int) -> _Member:
            group = chain[level]
            member = self.group_member(group, dataset, leaf=level == deepest)
            scope = self.group_scopes[group.id]
            self.record(group.id, "group", "auto", "displayed", f"Group:{scope}")
            frame = frames.get(group.id)
            content = _FrameContent()
            if frame is not None:
                content = self.frame_content(frame)
                self.record(frame.trace_id, "repeatingFrame", "auto", "displayed", f"Group:{scope}")
                self.paginate(member, frame)
            if level == deepest:
                detail = rows(content, ("body", "trailing"), level) or [_Row({}, height=0.05)]
                if len(detail) == 1:
                    member.row = detail[0]
                else:
                    member.children = [_Member(row=row) for row in detail]
                return member
            member.children.extend(
                _Member(row=row, keep_with_group="After", repeat_on_new_page=row.repeat)
                for row in rows(content, ("body",), level)
            )
            before, after = edges(level) if frame is not None else ([], [])
            member.children.extend(before)
            member.children.append(build(level + 1))
            member.children.extend(after)
            member.children.extend(
                _Member(row=row, keep_with_group="Before")
                for row in rows(content, ("trailing",), level)
            )
            return member

        top_frame = frames[chain[framed[0]].id]
        top_box = _box(top_frame)
        heading: list[_Member] = []
        closing: list[_Member] = []
        table_top = top_box[1] if top_box is not None else None
        container = self.container_of(top_frame)
        if container is not None and top_box is not None:
            objects, lines = self.container_objects(container)
            # A frame shared by several queries' tables gives each field to its own query's
            # table only, and each object to one table only.
            objects = [
                node
                for node in objects
                if node.trace_id not in self.consumed
                and self.owner_query(node) in {None, dataset.query.id}
            ]
            lines = [node for node in lines if node.trace_id not in self.consumed]
            self.consumed.update(node.trace_id for node in [*objects, *lines])
            above = [node for node in objects if (_box(node) or top_box)[1] < top_box[1]]
            below = [node for node in objects if node not in above]
            lines_above = [node for node in lines if (_box(node) or top_box)[1] <= top_box[1]]
            lines_below = [node for node in lines if node not in lines_above]
            heading = [
                _Member(row=row, keep_with_group="After", repeat_on_new_page=True)
                for row in self.layout_rows(above, lines_above, dataset, chain, -1)
            ]
            closing = [
                _Member(row=row, keep_with_group="Before")
                for row in self.layout_rows(below, lines_below, dataset, chain, -1)
            ]
            container_box = _box(container)
            if heading and container_box is not None:
                table_top = container_box[1]
            elif heading:
                table_top = min((_box(node) or top_box)[1] for node in above)
        before, after = edges(-1)
        top = build(0)
        for group in chain[deepest + 1 :]:
            self.record(group.id, "group", "auto", "not_displayed")
        name = self.scopes.take(f"{dataset.name}_Table", "Table")
        return _Table(
            name=name,
            dataset=dataset.name,
            columns=[],
            members=self.repeated_together([*heading, *before, top, *after, *closing]),
            geometric=True,
            top=table_top,
        )

    def main_section(self) -> LayoutNode | None:
        sections = [node for node in self.crd.layout.sections if node.type == "section"]
        return next((node for node in sections if node.name == "main"), None) or (
            sections[0] if len(sections) == 1 else None
        )

    def section_part(self, kind: str) -> LayoutNode | None:
        section = self.main_section()
        if section is None:
            return None
        return next((child for child in section.children if child.type == kind), None)

    def free_objects(self, root: LayoutNode | None) -> tuple[list[LayoutNode], list[LayoutNode]]:
        """Return positioned objects outside repeating frames and table containers."""
        if root is None:
            return [], []
        objects: list[LayoutNode] = []
        lines: list[LayoutNode] = []

        def visit(nodes: list[LayoutNode]) -> None:
            for node in nodes:
                if node.type == "repeatingFrame" or node.trace_id in self.consumed:
                    continue
                box = _box(node)
                if node.type == "field" or _is_boilerplate(node):
                    if box is not None:
                        objects.append(node)
                    continue
                if node.type in {"line", "horizontalLine", "verticalLine"} and box is not None:
                    lines.append(node)
                    continue
                if node.type in _STRUCTURE:
                    continue
                visit(node.children)

        visit(root.children)
        return objects, lines

    def body_cell(self, node: LayoutNode) -> _Cell:
        """Convert a field placed in the body outside any repeating frame."""
        if _is_boilerplate(node):
            cell = self.text_cell(node)
            cell.borders = self.node_borders(node)
            return cell
        kind, component = self.resolve_source(node)
        label = node.source_ref or node.name or "field"
        column = self.derived.get(component or "")
        if kind == "system:now":
            cell = _Cell("=Globals!ExecutionTime", [node.trace_id])
        elif kind.startswith("system:"):
            cell = self.placeholder(label, [node.trace_id])
            self.finding(
                "PAGE_NUMBER_IN_BODY",
                "warning",
                node.trace_id,
                "Page numbers are available only in the page header and footer",
            )
        elif kind == "component" and component in self.report_parameters:
            cell = _Cell(f"=Parameters!{self.report_parameters[component]}.Value", [node.trace_id])
        elif (
            column is not None
            and column.kind == "summary"
            and column.reset_ref == "report"
            and self._component_query(column.source_ref) in self.datasets
        ):
            query = self._component_query(column.source_ref) or ""
            dataset = self.datasets[query]
            cell = self.summary_cell(column, dataset, self.chains[query], -1, [node.trace_id])
        else:
            cell = self.placeholder(label, [node.trace_id])
            self.finding(
                "BODY_FIELD_NOT_CONVERTED",
                "warning",
                node.trace_id,
                "A field outside every repeating frame prints a single value; add an expression "
                "with an explicit dataset scope in Report Builder",
            )
        if not cell.placeholder:
            cell.style.update(self.node_style(node))
        cell.borders = self.node_borders(node)
        self.record(node.trace_id, "field", cell.status, "displayed")
        return cell

    def text_cell(self, node: LayoutNode, *, page_section: bool = False) -> _Cell:
        """Convert boilerplate text and the fields it names, such as ``&<PageNumber>``.

        Parameters and page numbers become expressions where the report allows them. Any
        other field it names is shown as a placeholder, never as literal text.
        """
        text = _boilerplate_text(node)
        pieces: list[tuple[bool, str]] = []
        status: Status = "auto"
        position = 0
        for match in _TEXT_REFERENCE.finditer(text):
            name = match.group("marked") or match.group("plain")
            system = _SYSTEM_SOURCES.get(name.upper()) if match.group("marked") else None
            component = self._named_in_text(name)
            if system is None and component is None:
                continue
            expression: str | None = None
            if system is not None and (page_section or system == "now"):
                expression = _SYSTEM_EXPRESSIONS[system]
            elif system is None and component in self.report_parameters:
                expression = f"Parameters!{self.report_parameters[component]}.Value"
            pieces.append((False, text[position : match.start()]))
            position = match.end()
            if expression is not None:
                pieces.append((True, expression))
                continue
            status = "manual"
            pieces.append((False, f"[Manual: {name}]"))
            if system is not None:
                self.finding(
                    "PAGE_NUMBER_IN_BODY",
                    "warning",
                    node.trace_id,
                    "Page numbers are available only in the page header and footer",
                )
            else:
                self.finding(
                    "TEXT_REFERENCE_NOT_CONVERTED",
                    "warning",
                    node.trace_id,
                    "The text prints a field's value; replace its placeholder with an "
                    "expression in Report Builder",
                )
        pieces.append((False, text[position:]))
        pieces = [piece for piece in pieces if piece[1]]
        if any(dynamic for dynamic, _ in pieces):
            value = "=" + " & ".join(
                part if dynamic else vb_string(part) for dynamic, part in pieces
            )
        else:
            value = _literal_value("".join(part for _, part in pieces))
        self.record(node.trace_id, "boilerplate", status, "displayed")
        cell = _Cell(value, [node.trace_id], status=status, style=self.node_style(node))
        if status == "manual":
            cell.style["Color"] = "DarkRed"
        cell.borders = self.node_borders(node)
        return cell

    def _named_in_text(self, name: str) -> str | None:
        """Return the component or field that boilerplate text names, if there is one."""
        matches = self.symbols.get(name.casefold())
        if matches:
            return matches[0] if len(matches) == 1 else name
        field = self.layout_fields.get(name.casefold())
        if field is None:
            return None
        return self.resolve_source(field)[1] or name

    def body_frame(self, page_width: float, page_height: float) -> Box | None:
        """Return the body's left, top, width and height on the page, from the main section."""
        body = self.section_part("body")
        if body is None or not self.geometric:
            return None

        def number(node: LayoutNode | None, key: str) -> float | None:
            raw = node.attributes.get(key) if node is not None else None
            try:
                return float(raw) if raw is not None else None
            except ValueError:
                return None

        location = next((child for child in body.children if child.type == "location"), None)
        width, height = number(body, "width"), number(body, "height")
        left, top = number(location, "x"), number(location, "y")
        if left is None:
            left = (page_width - width) / 2 if width else 0.5
        if top is None:
            top = (page_height - height) / 2 if height else 0.5
        width = width or page_width - 2 * left
        height = height or page_height - 2 * top
        left, top = max(0.0, left), max(0.0, top)
        width = max(1.0, min(width, page_width - left))
        height = max(1.0, min(height, page_height - top))
        return left, top, width, height

    def margin_items(self, frame: Box) -> tuple[list[_Placed], list[_Placed]]:
        """Split the main section's margin objects into page header and footer items."""
        objects, lines = self.free_objects(self.section_part("margin"))
        left, top, _, height = frame
        bottom = top + height
        header: list[_Placed] = []
        footer: list[_Placed] = []
        for node in [*objects, *lines]:
            box = _box(node)
            if box is None:
                continue
            x, y, width, item_height = box
            if node.type == "field":
                cell: _Cell | None = self.page_cell(node)
                if cell is not None:
                    cell.borders = self.node_borders(node)
            elif _is_boilerplate(node):
                cell = self.text_cell(node, page_section=True)
            else:
                if not _line_visible(node):
                    self.record(node.trace_id, "line", "auto", "not_displayed")
                    continue
                self.record(node.trace_id, "line", "auto", "displayed")
                cell = None
            target = header if y + item_height / 2 < (top + bottom) / 2 else footer
            target.append(_Placed(node, cell, y, x - left, item_height, width))
        return header, footer

    # Page sections -------------------------------------------------------------

    def page_items(self, kind: str) -> list[tuple[LayoutNode, _Cell]]:
        containers = {"pageHeader", "header"} if kind == "header" else {"pageFooter", "footer"}
        frames = {
            descendant.trace_id
            for node in _walk(self.crd.layout.sections)
            if node.type == "repeatingFrame"
            for descendant in _walk(node.children)
        }
        items: list[tuple[LayoutNode, _Cell]] = []
        for node in _walk(self.crd.layout.sections):
            if node.type not in containers or node.trace_id in frames:
                continue
            for child in _walk(node.children):
                if _is_boilerplate(child):
                    items.append((child, self.text_cell(child, page_section=True)))
                elif child.type == "field":
                    items.append((child, self.page_cell(child)))
        return items

    def page_cell(self, node: LayoutNode) -> _Cell:
        kind, component = self.resolve_source(node)
        label = node.source_ref or node.name or "field"
        if kind == "system:page":
            cell = _Cell("=Globals!PageNumber", [node.trace_id])
        elif kind == "system:total":
            cell = _Cell("=Globals!TotalPages", [node.trace_id])
        elif kind == "system:now":
            cell = _Cell("=Globals!ExecutionTime", [node.trace_id])
            self.finding(
                "SYSDATE_AS_EXECUTION_TIME",
                "info",
                node.trace_id,
                "The current date comes from the report server; in the Power BI service it is UTC",
            )
        elif kind == "component" and component in self.report_parameters:
            cell = _Cell(f"=Parameters!{self.report_parameters[component]}.Value", [node.trace_id])
        else:
            cell = self.placeholder(label, [node.trace_id])
            self.finding(
                "PAGE_SECTION_FIELD_NOT_CONVERTED",
                "warning",
                node.trace_id,
                "Page headers and footers cannot show report data directly; add an "
                "expression in Report Builder if the value is needed",
            )
        if not cell.placeholder:
            cell.style.update(self.node_style(node))
        self.record(node.trace_id, "field", cell.status, "displayed")
        return cell

    def page_lines(self, kind: str) -> list[LayoutNode]:
        containers = {"pageHeader"} if kind == "header" else {"pageFooter"}
        lines = [
            child
            for node in _walk(self.crd.layout.sections)
            if node.type in containers
            for child in _walk(node.children)
            if child.type in {"line", "horizontalLine"}
        ]
        for node in lines:
            self.record(node.trace_id, "line", "auto", "displayed")
        return lines

    # Remaining components ---------------------------------------------------------

    def record_remaining(self, frames: dict[str, LayoutNode], tables: set[str]) -> None:
        for query in self.crd.data_model.queries:
            dataset = self.datasets[query.id]
            status: Status = "auto"
            if query.parse_status != "parsed":
                status = "manual"
                self.finding(
                    "QUERY_NOT_PARSED",
                    "warning",
                    query.id,
                    "The local SQL analyser could not parse the query; it is kept verbatim "
                    "but its fields need review",
                )
            if query.lexical_params:
                status = "manual"
                self.finding(
                    "LEXICAL_PARAMETER_NOT_CONVERTED",
                    "warning",
                    query.id,
                    "Lexical parameters substitute SQL text; the query is kept verbatim and "
                    "will not run until the lexical reference is redesigned",
                )
            for bind in query.bind_references:
                if bind.ref in self.report_parameters:
                    continue
                status = "manual"
                self.finding(
                    "QUERY_BIND_COLUMN_NOT_CONVERTED"
                    if bind.kind == "column"
                    else "QUERY_BIND_NOT_CONVERTED",
                    "warning",
                    query.id,
                    "A bind reference is not a converted report parameter; it receives no "
                    "value until it is mapped in Report Builder",
                )
            placement: Placement = "displayed" if dataset.name in tables else "dataset"
            self.record(query.id, "query", status, placement, f"DataSet:{dataset.name}")
            if query.source_type != "listOfValues" and placement == "dataset" and frames:
                self.finding(
                    "QUERY_NOT_IN_LAYOUT",
                    "info",
                    query.id,
                    "The source layout does not display this query; its dataset is "
                    "generated without a table",
                )
        for group in self.crd.data_model.groups:
            if group.id not in self.trace:
                self.record(group.id, "group", "auto", "not_displayed")
        for item in self.crd.data_model.data_items:
            if item.id not in self.trace:
                self.record(item.id, "dataItem", "auto", "dataset")
        for column in self.crd.data_model.derived_columns:
            if column.id in self.trace:
                continue
            if column.kind == "summary":
                translation = column.translation
                status = "auto"
                if translation is None or translation.status != "auto":
                    status = (
                        "unsupported"
                        if translation is not None and translation.status == "unsupported"
                        else "manual"
                    )
                    self.finding(
                        (translation.reason_code if translation else None)
                        or "SUMMARY_NOT_CONVERTED",
                        "warning",
                        column.id,
                        "The summary is not translated automatically",
                    )
                self.record(column.id, "summary", status, "not_displayed")
            elif column.kind == "placeholder":
                self.record(column.id, "placeholder", "manual", "not_converted")
                self.finding(
                    "PLACEHOLDER_NOT_CONVERTED",
                    "warning",
                    column.id,
                    "Placeholder columns are set by PL/SQL triggers and need a redesigned "
                    "expression or query column",
                )
            else:
                self.record(column.id, "formula", "manual", "not_converted")
        for link in self.crd.data_model.links:
            self.record(link.id, "dataLink", "manual", "not_converted")
            self.finding(
                "DATA_LINK_NOT_CONVERTED",
                "warning",
                link.id,
                "Master-detail data links are not converted yet; each query becomes its own "
                "dataset",
            )
        for trigger in self.crd.triggers:
            code = {
                "format": "FORMAT_TRIGGER_NOT_CONVERTED",
                "validation": "VALIDATION_TRIGGER_NOT_CONVERTED",
            }.get(trigger.kind, "REPORT_TRIGGER_NOT_CONVERTED")
            unsupported = trigger.kind == "betweenPages"
            self.record(
                trigger.id, "trigger", "unsupported" if unsupported else "manual", "not_converted"
            )
            self.finding(
                code,
                "warning",
                trigger.id,
                "PL/SQL triggers are not converted; review the logic and implement it in "
                "the query, an expression or the surrounding process",
            )
        for trace_id in _unknown_trace_ids(self.crd):
            self.record(trace_id, "unknownElement", "manual", "not_converted")
            self.finding(
                "UNMODELLED_XML_NOT_CONVERTED",
                "warning",
                trace_id,
                "An XML element outside the CRD model is not converted; review it in the "
                "source report",
            )
        if self.options.profile == "data-extract":
            for node in _walk(self.crd.layout.sections):
                if _traceable(node) and node.trace_id not in self.trace:
                    self.record(node.trace_id, node.type, "auto", "not_displayed")
            self.finding(
                "DATA_EXTRACT_PROFILE",
                "info",
                None,
                "The data-extract profile lays out every data-model column, as Oracle's "
                "delimited-data output does; the paper layout is not reproduced",
            )
        for node in _walk(self.crd.layout.sections):
            if _traceable(node) and node.trace_id not in self.trace:
                self.record(node.trace_id, node.type, "manual", "not_converted")
                self.finding(
                    "LAYOUT_OBJECT_NOT_PLACED",
                    "warning",
                    node.trace_id,
                    "This layout object is outside the converted frames and page sections "
                    "and is not placed",
                )


def _unknown_trace_ids(crd: CommonReportDefinition) -> list[str]:
    finding_traces = {item.id: item.trace_id for item in crd.findings}
    return [
        finding_traces.get(element.finding_id) or f"{crd.report.id}:{element.path}"
        for element in crd.unknown_elements
    ]


def component_trace_ids(crd: CommonReportDefinition) -> set[str]:
    """Return the trace IDs that every conversion of this CRD must account for."""
    model = crd.data_model
    ids = {query.id for query in model.queries}
    ids |= {group.id for group in model.groups}
    ids |= {item.id for item in model.data_items}
    ids |= {column.id for column in model.derived_columns}
    ids |= {link.id for link in model.links}
    ids |= {parameter.trace_id for parameter in crd.parameters}
    ids |= {trigger.id for trigger in crd.triggers}
    ids |= set(_unknown_trace_ids(crd))
    ids |= {node.trace_id for node in _walk(crd.layout.sections) if _traceable(node)}
    return ids


def _has_arithmetic(node: object) -> bool:
    if isinstance(node, dict):
        if node.get("node") == "binary" and node.get("operator") in {
            "add",
            "subtract",
            "multiply",
            "divide",
            "modulo",
        }:
            return True
        return any(_has_arithmetic(value) for value in node.values())
    if isinstance(node, list):
        return any(_has_arithmetic(value) for value in node)
    return False


def _colour(value: str) -> str | None:
    text = value.strip()
    if re.fullmatch(r"#[0-9A-Fa-f]{6}", text):
        return text.upper()
    return _COLOURS.get(text.casefold())


def _literal_value(text: str) -> str:
    # The report engine reads text as an expression when "=" is its first visible character.
    return f"={vb_string(text)}" if text.lstrip().startswith("=") else text


def _e(parent: etree._Element, tag: str, text: str | None = None) -> etree._Element:
    element = etree.SubElement(parent, f"{{{RDL_NAMESPACE}}}{tag}")
    if text is not None:
        element.text = text
    return element


def _rd(parent: etree._Element, tag: str, text: str) -> etree._Element:
    element = etree.SubElement(parent, f"{{{RD_NAMESPACE}}}{tag}")
    element.text = text
    return element


def _leaf_rows(members: list[_Member]) -> Iterator[_Row]:
    for member in members:
        if member.children:
            yield from _leaf_rows(member.children)
        elif member.row is not None:
            yield member.row


class _Writer:
    def __init__(self, generator: _Generator, body_width: float) -> None:
        self.generator = generator
        self.body_width = body_width
        self.items = generator.scopes

    def textbox(
        self,
        parent: etree._Element,
        name: str,
        cell: _Cell | None,
        position: tuple[float, float, float, float] | None = None,
        border: str | None = None,
        borders: dict[str, Border] | None = None,
        padding: str = "2pt",
    ) -> None:
        textbox = _e(parent, "Textbox")
        textbox.set("Name", name)
        _e(textbox, "CanGrow", "true" if cell is None or cell.grow else "false")
        if cell is not None and cell.shrink:
            _e(textbox, "CanShrink", "true")
        _e(textbox, "KeepTogether", "true")
        paragraphs = _e(textbox, "Paragraphs")
        value = cell.value if cell is not None else ""
        styles = cell.style if cell is not None else {}
        # A literal with line breaks, such as a two-line heading, keeps one paragraph per line.
        lines = value.split("\n") if not value.startswith("=") else [value]
        for line in lines:
            paragraph = _e(paragraphs, "Paragraph")
            run = _e(_e(paragraph, "TextRuns"), "TextRun")
            _e(run, "Value", line if len(lines) == 1 else _literal_value(line))
            run_style = _e(run, "Style")
            for key, style_value in sorted(styles.items()):
                if key not in {"TextAlign", "BackgroundColor"}:
                    _e(run_style, key, style_value)
            paragraph_style = _e(paragraph, "Style")
            if "TextAlign" in styles:
                _e(paragraph_style, "TextAlign", styles["TextAlign"])
        _rd(textbox, "DefaultName", name)
        if position is not None:
            top, left, height, width = position
            _e(textbox, "Top", _inch(top))
            _e(textbox, "Left", _inch(left))
            _e(textbox, "Height", _inch(height))
            _e(textbox, "Width", _inch(width))
        style = _e(textbox, "Style")
        border_element = _e(style, "Border")
        _e(border_element, "Style", "None")
        if border is not None:
            top_border = _e(style, "TopBorder")
            _e(top_border, "Color", border)
            _e(top_border, "Style", "Solid")
        for side in ("Top", "Bottom", "Left", "Right"):
            spec = (borders or {}).get(side)
            if spec is not None:
                side_border = _e(style, f"{side}Border")
                _e(side_border, "Color", spec[0])
                _e(side_border, "Style", "Solid")
                _e(side_border, "Width", spec[1])
        if "BackgroundColor" in styles:
            _e(style, "BackgroundColor", styles["BackgroundColor"])
        for side in ("PaddingLeft", "PaddingRight", "PaddingTop", "PaddingBottom"):
            if side == "PaddingTop" and cell is not None and cell.offset > 0:
                _e(style, side, f"{round(cell.offset * 72, 2):g}pt")
            else:
                _e(style, side, padding)
        if cell is not None:
            for trace_id in cell.trace_ids:
                self.generator.record_element(trace_id, f"Textbox:{name}")

    def tablix(self, parent: etree._Element, table: _Table, top: float) -> float:
        tablix = _e(parent, "Tablix")
        tablix.set("Name", table.name)
        column_count = max(1, len(table.columns))
        width = max(MIN_COLUMN_WIDTH, self.body_width / column_count)
        width = round(width - 0.00005, 4) if width * column_count > self.body_width else width
        if MIN_COLUMN_WIDTH * column_count > self.body_width + 1e-9:
            self.generator.finding(
                "TABLE_WIDER_THAN_PAGE",
                "warning",
                None,
                "The table has more columns than fit the page width; PDF output adds pages "
                "until columns are removed or narrowed",
            )
        body = _e(tablix, "TablixBody")
        columns = _e(body, "TablixColumns")
        for _ in range(column_count):
            column = _e(columns, "TablixColumn")
            _e(column, "Width", _inch(width))
        rows = _e(body, "TablixRows")
        leaf_rows = list(_leaf_rows(table.members))
        for row_index, row in enumerate(leaf_rows, 1):
            tablix_row = _e(rows, "TablixRow")
            _e(tablix_row, "Height", _inch(ROW_HEIGHT))
            cells = _e(tablix_row, "TablixCells")
            keys = [column.key for column in table.columns] or [""]
            for column_index, key in enumerate(keys, 1):
                tablix_cell = _e(cells, "TablixCell")
                contents = _e(tablix_cell, "CellContents")
                name = self.items.take(f"{table.name}_R{row_index}C{column_index}", "Textbox")
                self.textbox(contents, name, row.cells.get(key), border=row.border)
                if self.generator.options.profile == "data-extract":
                    # CSV and XML exports take column names from DataElementName; the
                    # heading row is not data.
                    textbox = contents[-1]
                    if row_index == 1:
                        _e(textbox, "DataElementOutput", "NoOutput")
                    elif row.cells.get(key) is not None:
                        label = table.columns[column_index - 1].label if table.columns else key
                        element_name = re.sub(r"[^A-Za-z0-9_]", "_", label) or name
                        if not element_name[0].isalpha():
                            element_name = f"C_{element_name}"
                        _e(textbox, "DataElementName", element_name)
        column_hierarchy = _e(_e(tablix, "TablixColumnHierarchy"), "TablixMembers")
        for _ in range(column_count):
            _e(column_hierarchy, "TablixMember")
        row_hierarchy = _e(_e(tablix, "TablixRowHierarchy"), "TablixMembers")
        for member in table.members:
            self.member(row_hierarchy, member)
        _e(tablix, "DataSetName", table.dataset)
        _e(tablix, "Top", _inch(top))
        _e(tablix, "Left", "0in")
        height = ROW_HEIGHT * len(leaf_rows)
        _e(tablix, "Height", _inch(height))
        _e(tablix, "Width", _inch(width * column_count))
        style = _e(tablix, "Style")
        border = _e(style, "Border")
        _e(border, "Style", "None")
        return height

    def geometric_tablix(self, parent: etree._Element, table: _Table, top: float) -> float:
        """Write a table whose columns follow the Oracle objects' x-positions and widths."""
        leaf_rows = list(_leaf_rows(table.members))
        edges: set[float] = set()
        for row in leaf_rows:
            for cell in row.cells.values():
                if cell.box is not None:
                    edges.update((round(cell.box[0], 4), round(cell.box[0] + cell.box[2], 4)))
            for _, start, end, _, _ in row.lines:
                edges.update((round(start, 4), round(end, 4)))
        bounds: list[float] = []
        for value in sorted(edges):
            if not bounds or value - bounds[-1] >= 0.01:
                bounds.append(value)
        if len(bounds) < 2:
            bounds = [bounds[0] if bounds else 0.0, (bounds[0] if bounds else 0.0) + 1.0]
        column_count = len(bounds) - 1

        def index(value: float) -> int:
            return min(range(len(bounds)), key=lambda item: abs(bounds[item] - value))

        tablix = _e(parent, "Tablix")
        tablix.set("Name", table.name)
        body = _e(tablix, "TablixBody")
        columns = _e(body, "TablixColumns")
        for start, end in zip(bounds, bounds[1:], strict=False):
            _e(_e(columns, "TablixColumn"), "Width", _inch(end - start))
        rows = _e(body, "TablixRows")
        total_height = 0.0
        for row_index, row in enumerate(leaf_rows, 1):
            height = row.height or ROW_HEIGHT
            total_height += height
            tablix_row = _e(rows, "TablixRow")
            _e(tablix_row, "Height", _inch(height))
            cells = _e(tablix_row, "TablixCells")
            slots: list[tuple[int, int, _Cell | None]] = []
            cursor = 0
            placed = sorted(
                (cell for cell in row.cells.values() if cell.box is not None),
                key=lambda cell: (cell.box or (0.0, 0.0, 0.0, 0.0))[0],
            )
            for cell in placed:
                box = cell.box or (0.0, 0.0, 0.0, 0.0)
                start = max(index(box[0]), cursor)
                if start >= column_count:
                    for trace_id in cell.trace_ids:
                        self.generator.finding(
                            "LAYOUT_OBJECT_OVERLAP",
                            "warning",
                            trace_id,
                            "The object overlaps another object in the same row and is not "
                            "placed; position it in Report Builder",
                        )
                        entry = self.generator.trace.get(trace_id)
                        if entry is not None and entry.status == "auto":
                            entry.status = "manual"
                    continue
                if start > index(box[0]):
                    for trace_id in cell.trace_ids:
                        self.generator.finding(
                            "LAYOUT_OBJECT_SHIFTED",
                            "warning",
                            trace_id,
                            "The object overlaps the one before it in the same row, so it "
                            "starts further right than in Oracle; check its position",
                        )
                end = min(max(index(box[0] + box[2]), start + 1), column_count)
                slots.extend((column, column + 1, None) for column in range(cursor, start))
                slots.append((start, end, cell))
                cursor = end
            slots.extend((column, column + 1, None) for column in range(cursor, column_count))
            for start, end, slot_cell in slots:
                tablix_cell = _e(cells, "TablixCell")
                contents = _e(tablix_cell, "CellContents")
                name = self.items.take(f"{table.name}_R{row_index}C{start + 1}", "Textbox")
                borders = dict(slot_cell.borders) if slot_cell is not None else {}
                left_edge, right_edge = bounds[start], bounds[end]
                for side, line_start, line_end, colour, width in row.lines:
                    if line_start < right_edge - 0.005 and line_end > left_edge + 0.005:
                        borders[side] = (colour, width)
                self.textbox(contents, name, slot_cell, borders=borders, padding="1pt")
                if end - start > 1:
                    _e(contents, "ColSpan", str(end - start))
                    for _ in range(end - start - 1):
                        _e(cells, "TablixCell")
        column_hierarchy = _e(_e(tablix, "TablixColumnHierarchy"), "TablixMembers")
        for _ in range(column_count):
            _e(column_hierarchy, "TablixMember")
        row_hierarchy = _e(_e(tablix, "TablixRowHierarchy"), "TablixMembers")
        for member in table.members:
            self.member(row_hierarchy, member)
        _e(tablix, "DataSetName", table.dataset)
        _e(tablix, "Top", _inch(top))
        _e(tablix, "Left", _inch(bounds[0]))
        _e(tablix, "Height", _inch(total_height))
        _e(tablix, "Width", _inch(bounds[-1] - bounds[0]))
        _e(_e(_e(tablix, "Style"), "Border"), "Style", "None")
        return total_height

    def placed(self, parent: etree._Element, item: _Placed, prefix: str) -> None:
        """Write a positioned textbox or line."""
        name_base = f"{prefix}_{item.node.name or 'Item'}"
        if item.cell is not None:
            name = self.items.take(name_base, "Textbox")
            self.textbox(
                parent,
                name,
                item.cell,
                position=(item.top, max(0.0, item.left), item.height, item.width),
                borders=item.cell.borders,
                padding="1pt",
            )
            return
        name = self.items.take(name_base, "Line")
        line = _e(parent, "Line")
        line.set("Name", name)
        _e(line, "Top", _inch(item.top))
        _e(line, "Left", _inch(max(0.0, item.left)))
        _e(line, "Height", _inch(item.height))
        _e(line, "Width", _inch(item.width))
        colour, width = _line_spec(item.node)
        border = _e(_e(line, "Style"), "Border")
        _e(border, "Color", colour)
        _e(border, "Style", "Solid")
        _e(border, "Width", width)
        self.generator.record_element(item.node.trace_id, f"Line:{name}")

    def member(self, parent: etree._Element, member: _Member) -> None:
        element = _e(parent, "TablixMember")
        if member.group_name is not None:
            group = _e(element, "Group")
            group.set("Name", member.group_name)
            if member.group_expressions:
                expressions = _e(group, "GroupExpressions")
                for expression in member.group_expressions:
                    _e(expressions, "GroupExpression", expression)
                if member.page_break:
                    _e(_e(group, "PageBreak"), "BreakLocation", "Between")
                # Oracle Reports sorts break groups ascending by default.
                sorts = _e(element, "SortExpressions")
                for expression in member.group_expressions:
                    sort = _e(sorts, "SortExpression")
                    _e(sort, "Value", expression)
        if member.children:
            children = _e(element, "TablixMembers")
            for child in member.children:
                self.member(children, child)
        if member.keep_with_group is not None:
            _e(element, "KeepWithGroup", member.keep_with_group)
        if member.repeat_on_new_page:
            _e(element, "RepeatOnNewPage", "true")
        if member.keep_together:
            _e(element, "KeepTogether", "true")


def generate_rdl(
    crd: CommonReportDefinition, options: GenerationOptions | None = None
) -> RdlResult:
    """Generate a Power BI paginated report for a CRD whose Oracle data source is retained."""
    generator = _Generator(crd, options)
    generator.build_parameters()
    generator.build_oracle_values()
    generator.build_datasets()
    frames = generator.frames()
    tables: list[_Table] = []
    for query in crd.data_model.queries:
        if query.source_type == "listOfValues":
            continue
        dataset = generator.datasets[query.id]
        if generator.options.profile == "data-extract":
            table = generator.data_table(dataset)
        elif frames and generator.geometric:
            table = generator.geometric_table(dataset, frames)
        elif frames:
            table = generator.layout_table(dataset, frames)
        else:
            table = generator.data_table(dataset)
        if table is not None:
            tables.append(table)
    if generator.options.profile != "data-extract":
        generator.extract_hint(tables)
    page_width, page_height, margins = _page(generator)
    body_frame = generator.body_frame(page_width, page_height)
    header_placed: list[_Placed] = []
    footer_placed: list[_Placed] = []
    body_placed: list[_Placed] = []
    section_heights: dict[str, float] = {}
    if body_frame is not None:
        generator.findings = [
            item
            for item in generator.findings
            if item.code not in {"PAGE_MARGINS_DEFAULTED", "PAGE_MARGINS_TOO_WIDE"}
        ]
        left, top_edge, body_width, body_height = body_frame
        header_placed, footer_placed = generator.margin_items(body_frame)
        objects, lines = generator.free_objects(generator.section_part("body"))
        for node in [*objects, *lines]:
            box = _box(node)
            if box is None:
                continue
            if node.type in {"line", "horizontalLine", "verticalLine"}:
                if not _line_visible(node):
                    generator.record(node.trace_id, "line", "auto", "not_displayed")
                    continue
                generator.record(node.trace_id, "line", "auto", "displayed")
                body_placed.append(_Placed(node, None, box[1], box[0], box[3], box[2]))
            else:
                cell = generator.body_cell(node)
                body_placed.append(_Placed(node, cell, box[1], box[0], box[3], box[2]))
        top_margin = min((item.top for item in header_placed), default=top_edge)
        body_bottom = top_edge + body_height
        footer_top = min([body_bottom, *(item.top for item in footer_placed)])
        footer_bottom = max((item.top + item.height for item in footer_placed), default=body_bottom)
        for item in header_placed:
            item.top -= top_margin
        for item in footer_placed:
            item.top -= footer_top
        section_heights["header"] = max(
            [top_edge - top_margin, *(item.top + item.height for item in header_placed)]
        )
        section_heights["footer"] = max(
            [footer_bottom - footer_top, *(item.top + item.height for item in footer_placed)]
        )
        margins = (
            max(0.0, top_margin),
            left,
            max(0.0, page_height - footer_bottom),
            max(0.0, page_width - left - body_width),
        )
        header_items: list[tuple[LayoutNode, _Cell]] = []
        footer_items: list[tuple[LayoutNode, _Cell]] = []
        page_lines: dict[str, list[LayoutNode]] = {"header": [], "footer": []}
    else:
        body_width = page_width - margins[1] - margins[3]
        header_items = generator.page_items("header")
        footer_items = generator.page_items("footer")
        page_lines = {kind: generator.page_lines(kind) for kind in ("header", "footer")}
    generator.record_remaining(frames, {table.dataset for table in tables})
    if generator.options.profile == "data-extract":
        # An extract is read as data, not printed, so the page grows to fit every column.
        needed = max((len(table.columns) for table in tables), default=0) * EXTRACT_COLUMN_WIDTH
        if needed > body_width + 1e-9:
            page_width = round(page_width + needed - body_width, 4)
            body_width = needed
            generator.finding(
                "EXTRACT_PAGE_WIDENED",
                "info",
                None,
                f"The page is widened to {_inch(page_width)} so that every column of the "
                "extract fits on one page",
            )

    writer = _Writer(generator, body_width)
    root = etree.Element(
        f"{{{RDL_NAMESPACE}}}Report", nsmap={None: RDL_NAMESPACE, "rd": RD_NAMESPACE}
    )
    _e(root, "Description", f"Generated by ora2pbi from Oracle report {crd.report.name}")
    _e(root, "AutoRefresh", "0")
    sources = _e(root, "DataSources")
    source = _e(sources, "DataSource")
    source.set("Name", DATA_SOURCE_NAME)
    connection = _e(source, "ConnectionProperties")
    _e(connection, "DataProvider", "ORACLE")
    _e(connection, "ConnectString", CONNECTION_PLACEHOLDER)
    _rd(source, "SecurityType", "None")
    _rd(source, "DataSourceID", str(uuid.uuid5(_ID_NAMESPACE, f"{crd.report.id}:source")))
    generator.finding(
        "DATA_SOURCE_CONNECTION_REQUIRED",
        "info",
        None,
        "Set the Oracle net service name in the data source connection, then bind the "
        "published report to an on-premises data gateway with a 64-bit Oracle client",
    )
    datasets_element = _e(root, "DataSets")
    for query in crd.data_model.queries:
        dataset = generator.datasets[query.id]
        _dataset_xml(datasets_element, dataset, generator)
    for oracle_value in generator.oracle_values.values():
        _oracle_value_dataset_xml(datasets_element, oracle_value)
    section = _e(_e(root, "ReportSections"), "ReportSection")
    body = _e(section, "Body")
    items = _e(body, "ReportItems")
    top = 0.0
    bottom = 0.0
    for table in tables:
        if table.geometric:
            table_top = max(table.top if table.top is not None else top, 0.0)
            bottom = max(bottom, table_top + writer.geometric_tablix(items, table, table_top))
            top = bottom + _TABLE_GAP
        else:
            top += writer.tablix(items, table, top) + _TABLE_GAP
            bottom = top - _TABLE_GAP
    for item in body_placed:
        writer.placed(items, item, "Body")
        bottom = max(bottom, item.top + item.height)
    if body_placed or any(table.geometric for table in tables):
        top = bottom + _TABLE_GAP
    if not tables and not body_placed:
        generator.finding(
            "NO_DATA_REGION",
            "warning",
            None,
            "No query could be laid out as a table; the report body needs to be designed",
        )
        name = generator.scopes.take("NoDataRegion", "Textbox")
        writer.textbox(
            items,
            name,
            _Cell("[Manual: report body]", style={"Color": "DarkRed", "FontStyle": "Italic"}),
            position=(0.0, 0.0, ROW_HEIGHT, min(body_width, 3.0)),
        )
        top = ROW_HEIGHT + _TABLE_GAP
    _e(body, "Height", _inch(max(top - _TABLE_GAP, ROW_HEIGHT)))
    _e(body, "Style")
    _e(section, "Width", _inch(body_width))
    page = _e(section, "Page")
    for kind, placed_items in (("header", header_placed), ("footer", footer_placed)):
        if placed_items:
            _placed_section(page, kind, placed_items, section_heights[kind], writer)
    for kind, page_items in (("header", header_items), ("footer", footer_items)):
        lines = page_lines[kind]
        if not page_items and not lines:
            continue
        _page_section(page, kind, page_items, lines, writer, body_width)
    _e(page, "PageHeight", _inch(page_height))
    _e(page, "PageWidth", _inch(page_width))
    for tag, value in zip(
        ("TopMargin", "LeftMargin", "BottomMargin", "RightMargin"), margins, strict=True
    ):
        _e(page, tag, _inch(value))
    _e(page, "Style")
    if generator.report_parameters:
        _parameters_xml(root, generator)
    language = generator.options.language
    if language is None:
        language = "en-US"
        generator.finding(
            "REPORT_LANGUAGE_DEFAULTED",
            "info",
            None,
            "No report language is configured, so en-US formats numbers, currency and dates; "
            "set it with ora2pbi configure --language",
        )
    _e(root, "Language", language)
    _e(root, "ConsumeContainerWhitespace", "true")
    _rd(root, "ReportUnitType", "Inch")
    _rd(root, "ReportID", str(uuid.uuid5(_ID_NAMESPACE, f"{crd.report.id}:report")))
    for entry in generator.trace.values():
        entry.finding_codes = sorted(
            {item.code for item in generator.findings if item.trace_id == entry.trace_id}
        )
    rdl = etree.tostring(root, xml_declaration=True, encoding="utf-8", pretty_print=True)
    return RdlResult(
        rdl=rdl,
        trace=sorted(generator.trace.values(), key=lambda item: item.trace_id),
        findings=generator.findings,
    )


def _page(generator: _Generator) -> tuple[float, float, tuple[float, float, float, float]]:
    page = generator.crd.report.page
    width, height = page.width, page.height
    if width is None or height is None or width <= 0 or height <= 0:
        size = generator.options.default_page_size or "letter"
        width, height = _PAGE_SIZES.get(size, _PAGE_SIZES["letter"])
        # The XML export omits properties left at their default, and Oracle Reports'
        # default section is 8.5 by 11 inches.
        generator.finding(
            "PAGE_SIZE_DEFAULTED",
            "info",
            None,
            "The Oracle report keeps its default page size, 8.5 by 11 inches, which US Letter "
            "reproduces"
            if size == "letter"
            else "The Oracle report keeps its default page size, 8.5 by 11 inches; the "
            "configured A4 page is used instead",
        )
    if page.orientation == "landscape" and width < height:
        width, height = height, width
    elif page.orientation == "portrait" and width > height:
        width, height = height, width
    raw = page.margins
    margins = (
        raw.top if raw.top is not None else _DEFAULT_MARGIN,
        raw.left if raw.left is not None else _DEFAULT_MARGIN,
        raw.bottom if raw.bottom is not None else _DEFAULT_MARGIN,
        raw.right if raw.right is not None else _DEFAULT_MARGIN,
    )
    if None in (raw.top, raw.left, raw.bottom, raw.right):
        generator.finding(
            "PAGE_MARGINS_DEFAULTED",
            "info",
            None,
            "One or more page margins were not available in inches; 0.5 inch is used",
        )
    if width - margins[1] - margins[3] < 1.0:
        generator.finding(
            "PAGE_MARGINS_TOO_WIDE",
            "warning",
            None,
            "The page margins leave less than one inch for the body; 0.5 inch is used",
        )
        margins = (_DEFAULT_MARGIN,) * 4
    return width, height, margins


def _dataset_xml(parent: etree._Element, dataset: _Dataset, generator: _Generator) -> None:
    element = _e(parent, "DataSet")
    element.set("Name", dataset.name)
    query = _e(element, "Query")
    _e(query, "DataSourceName", DATA_SOURCE_NAME)
    binds = dataset.query.bind_references
    if binds:
        parameters = _e(query, "QueryParameters")
        for bind in binds:
            parameter = _e(parameters, "QueryParameter")
            parameter.set("Name", _query_parameter_name(dataset.query.sql, bind.name))
            # A bind to a formula that Oracle evaluates reads its hidden parameter.
            name = generator.report_parameters.get(bind.ref or "")
            _e(parameter, "Value", f"=Parameters!{name}.Value" if name else "=Nothing")
    _e(query, "CommandText", _literal_value(dataset.query.sql.strip()))
    if dataset.field_names:
        fields = _e(element, "Fields")
        for field_name in dataset.field_names:
            field_element = _e(fields, "Field")
            field_element.set("Name", field_name)
            if field_name in dataset.calculated:
                _e(field_element, "Value", dataset.calculated[field_name])
            else:
                _e(field_element, "DataField", dataset.data_fields[field_name])
                field_type = dataset.field_types.get(field_name)
                if field_type:
                    _rd(field_element, "TypeName", field_type)


def _oracle_value_dataset_xml(parent: etree._Element, value: _OracleValue) -> None:
    element = _e(parent, "DataSet")
    element.set("Name", value.dataset)
    query = _e(element, "Query")
    _e(query, "DataSourceName", DATA_SOURCE_NAME)
    if value.binds:
        parameters = _e(query, "QueryParameters")
        for bind, parameter_name in value.binds:
            parameter = _e(parameters, "QueryParameter")
            parameter.set("Name", bind)
            _e(parameter, "Value", f"=Parameters!{parameter_name}.Value")
    _e(query, "CommandText", value.sql)
    field_element = _e(_e(element, "Fields"), "Field")
    field_element.set("Name", _ORACLE_VALUE_FIELD)
    _e(field_element, "DataField", _ORACLE_VALUE_FIELD)


def _query_parameter_name(sql: str, name: str) -> str:
    """Return the bind as first written in the query text.

    Report Builder names Oracle query parameters exactly as they appear in the
    query, including the colon.
    """
    masked = mask_sql_literals_and_comments(sql)
    for match in _BIND.finditer(masked):
        if match.group(1).upper() == name:
            return ":" + sql[match.start(1) : match.end(1)]
    return f":{name}"


def _parameters_xml(root: etree._Element, generator: _Generator) -> None:
    parameters = _e(root, "ReportParameters")
    names: list[str] = []
    for parameter in generator.crd.parameters:
        name = generator.report_parameters.get(parameter.trace_id)
        if name is None:
            continue
        names.append(name)
        _parameter_xml(parameters, parameter, name, generator)
    for value in generator.oracle_values.values():
        names.append(value.parameter)
        element = _e(parameters, "ReportParameter")
        element.set("Name", value.parameter)
        _e(element, "DataType", value.data_type)
        _e(element, "Nullable", "true")
        reference = _e(_e(element, "DefaultValue"), "DataSetReference")
        _e(reference, "DataSetName", value.dataset)
        _e(reference, "ValueField", _ORACLE_VALUE_FIELD)
        if value.data_type == "String":
            _e(element, "AllowBlank", "true")
        _e(element, "Prompt", value.parameter)
        _e(element, "Hidden", "true")
    layout = _e(_e(root, "ReportParametersLayout"), "GridLayoutDefinition")
    columns = 4
    _e(layout, "NumberOfColumns", str(columns))
    _e(layout, "NumberOfRows", str((len(names) + columns - 1) // columns))
    cells = _e(layout, "CellDefinitions")
    for index, name in enumerate(names):
        cell = _e(cells, "CellDefinition")
        _e(cell, "ColumnIndex", str(index % columns))
        _e(cell, "RowIndex", str(index // columns))
        _e(cell, "ParameterName", name)


def _parameter_xml(
    parent: etree._Element, parameter: Parameter, name: str, generator: _Generator
) -> None:
    element = _e(parent, "ReportParameter")
    element.set("Name", name)
    data_type = _PARAMETER_TYPES.get((parameter.data_type or "").casefold(), "String")
    _e(element, "DataType", data_type)
    default = parameter.default
    if default is not None and data_type == "Float":
        default = plain_number(default)
    if default is not None and data_type == "DateTime":
        default = None
    if parameter.default is not None and default is None:
        generator.finding(
            "PARAMETER_DEFAULT_NOT_CONVERTED",
            "warning",
            parameter.trace_id,
            "The parameter's initial value is not converted because its format is not "
            "certain; set the default in Report Builder",
        )
        generator.record(parameter.trace_id, "parameter", "manual", "displayed")
    if default is None:
        _e(element, "Nullable", "true")
    else:
        values = _e(_e(element, "DefaultValue"), "Values")
        _e(values, "Value", _literal_value(default))
    if data_type == "String":
        _e(element, "AllowBlank", "true")
    _e(element, "Prompt", _literal_value(parameter.name))
    lov = parameter.lov
    if lov is not None:
        if lov.type == "static" and lov.items:
            items = [
                (plain_number(item.value) if data_type == "Float" else item.value, item)
                for item in lov.items
            ]
            valid = [(value, item) for value, item in items if value is not None]
            if len(valid) < len(items):
                generator.record(parameter.trace_id, "parameter", "manual", "displayed")
                generator.finding(
                    "PARAMETER_LOV_NOT_CONVERTED",
                    "warning",
                    parameter.trace_id,
                    "Some values in the parameter's list are not numbers, although the parameter "
                    "is, so they are left out",
                )
            values_element = _e(_e(element, "ValidValues"), "ParameterValues") if valid else None
            for text, item in valid:
                value = _e(values_element, "ParameterValue")
                _e(value, "Value", _literal_value(text))
                _e(value, "Label", _literal_value(item.display_value or item.value))
        elif lov.type == "sql" and lov.query_ref in generator.datasets:
            dataset = generator.datasets[lov.query_ref]
            if dataset.field_names:
                reference = _e(_e(element, "ValidValues"), "DataSetReference")
                label_field = dataset.field_names[min(1, len(dataset.field_names) - 1)]
                _e(reference, "DataSetName", dataset.name)
                _e(reference, "ValueField", dataset.field_names[0])
                _e(reference, "LabelField", label_field)
            else:
                generator.finding(
                    "PARAMETER_LOV_NOT_CONVERTED",
                    "warning",
                    parameter.trace_id,
                    "The list-of-values query has no parsed columns, so the parameter has no list",
                )
                generator.record(parameter.trace_id, "parameter", "manual", "displayed")
        else:
            generator.finding(
                "PARAMETER_LOV_NOT_CONVERTED",
                "warning",
                parameter.trace_id,
                "The list of values could not be classified, so the parameter has no list",
            )
            generator.record(parameter.trace_id, "parameter", "manual", "displayed")
        if lov.restrict_to_list is False:
            generator.finding(
                "PARAMETER_LOV_RESTRICTED",
                "info",
                parameter.trace_id,
                "Oracle allowed values outside the list; Power BI restricts the parameter "
                "to its available values",
            )
    if parameter.multi_value:
        _e(element, "MultiValue", "true")


def _placed_section(
    page: etree._Element,
    kind: str,
    items: list[_Placed],
    height: float,
    writer: _Writer,
) -> None:
    section = _e(page, "PageHeader" if kind == "header" else "PageFooter")
    _e(section, "Height", _inch(max(height, 0.05)))
    _e(section, "PrintOnFirstPage", "true")
    _e(section, "PrintOnLastPage", "true")
    report_items = _e(section, "ReportItems")
    for item in items:
        writer.placed(report_items, item, f"Page{kind.title()}")
    _e(section, "Style")


def _page_section(
    page: etree._Element,
    kind: str,
    items: list[tuple[LayoutNode, _Cell]],
    lines: list[LayoutNode],
    writer: _Writer,
    body_width: float,
) -> None:
    section = _e(page, "PageHeader" if kind == "header" else "PageFooter")
    height = ROW_HEIGHT + (0.05 if lines else 0)
    _e(section, "Height", _inch(height))
    _e(section, "PrintOnFirstPage", "true")
    _e(section, "PrintOnLastPage", "true")
    report_items = _e(section, "ReportItems")
    width = min(2.5, body_width / max(1, len(items)))
    for index, (node, cell) in enumerate(items):
        name = writer.items.take(f"Page{kind.title()}_{node.name or index + 1}", "Textbox")
        writer.textbox(report_items, name, cell, position=(0.0, index * width, ROW_HEIGHT, width))
    for node in lines:
        name = writer.items.take(f"Page{kind.title()}_{node.name or 'Line'}", "Line")
        line = _e(report_items, "Line")
        line.set("Name", name)
        _e(line, "Top", _inch(ROW_HEIGHT if kind == "header" else 0.0))
        _e(line, "Left", "0in")
        _e(line, "Height", "0in")
        _e(line, "Width", _inch(body_width))
        style = _e(line, "Style")
        border = _e(style, "Border")
        colour = (node.colour.get("lineColor") or "black").casefold()
        _e(border, "Color", _COLOURS.get(colour, "Black"))
        _e(border, "Style", "Solid")
        writer.generator.record_element(node.trace_id, f"Line:{name}")
    _e(section, "Style")
