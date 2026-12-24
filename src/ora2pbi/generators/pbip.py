"""Deterministic Common Report Definition to Power BI project (PBIP) generation.

The interactive target is table-first. Each Oracle query becomes an import table
whose Power Query partition runs the original SQL through ``Oracle.Database``.
User parameters become Power Query parameters whose values are written into the
SQL as typed Oracle literals when the model refreshes. Report-level formulas that
Oracle evaluates run unchanged as ``SELECT <expression> FROM DUAL``. Formulas
that convert safely become DAX calculated columns, and summaries become
measures. The report page shows one table per query, a matrix for each group
that has summaries, cards for report totals and slicers on the outermost break
columns. Identical CRDs produce byte-identical projects.

Formats follow the published Power BI project schemas: PBIR for the report and
TMDL for the semantic model (see docs/powerbi-project-conversion.md).
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ora2pbi.crd.formula import column_references
from ora2pbi.crd.models import CommonReportDefinition, DataGroup, DerivedColumn, Parameter
from ora2pbi.discovery.sql_parser import mask_sql_literals_and_comments
from ora2pbi.generators.dax import AGGREGATES, dax_format, quote_member, quote_table, render_dax
from ora2pbi.generators.expressions import ExpressionError, plain_number
from ora2pbi.generators.rdl import (
    _BIND,
    _ORACLE_VALUE_FIELD,
    _STATUS_RANK,
    _UNCONVERTED_OBJECTS,
    ConversionFinding,
    GenerationOptions,
    Placement,
    Severity,
    Status,
    TraceEntry,
    _Dataset,
    _Generator,
    _has_arithmetic,
    _Names,
    _traceable,
    _unknown_trace_ids,
    _walk,
)

SCHEMA_ROOT = "https://developer.microsoft.com/json-schemas/fabric"
SCHEMAS = {
    "pbip": f"{SCHEMA_ROOT}/pbip/pbipProperties/1.0.0/schema.json",
    "platform": f"{SCHEMA_ROOT}/gitIntegration/platformProperties/2.0.0/schema.json",
    "pbism": f"{SCHEMA_ROOT}/item/semanticModel/definitionProperties/1.0.0/schema.json",
    "pbir": f"{SCHEMA_ROOT}/item/report/definitionProperties/2.0.0/schema.json",
    "version": f"{SCHEMA_ROOT}/item/report/definition/versionMetadata/1.0.0/schema.json",
    "report": f"{SCHEMA_ROOT}/item/report/definition/report/3.1.0/schema.json",
    "pages": f"{SCHEMA_ROOT}/item/report/definition/pagesMetadata/1.0.0/schema.json",
    "page": f"{SCHEMA_ROOT}/item/report/definition/page/2.0.0/schema.json",
    "visual": f"{SCHEMA_ROOT}/item/report/definition/visualContainer/2.0.0/schema.json",
}
SERVER_PARAMETER = "OracleServer"
SERVER_PLACEHOLDER = "SET_ORACLE_NET_SERVICE_NAME"
PARAMETERS_TABLE = "Report parameters"
_ID_NAMESPACE = uuid.UUID("5d0e7c2a-41b9-4f6e-8a37-2c9e1b6f4d80")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PX_PER_INCH = 96
_MARGIN = 20
_DATA_TYPES = {
    "number": "double",
    "numeric": "double",
    "date": "dateTime",
    "character": "string",
    "char": "string",
    "varchar2": "string",
    "vchar2": "string",
}
_SHARED_FINDINGS = {
    "FIELD_NOT_IN_SELECT_LIST",
    "GROUP_HIERARCHY_BRANCHED",
    "FORMULA_CALLS_DATABASE_FUNCTION",
}
_M_TYPES = {"double": "number", "dateTime": "datetime", "string": "text"}
_PARAMETER_TYPES = {"double": "Number", "dateTime": "DateTime", "string": "Text"}
# Writes an M value as an Oracle literal. Numbers are parenthesised so that a
# negative value after a minus sign cannot become an Oracle comment.
_LITERAL_FUNCTION = (
    "(value as any) as text => "
    'if value = null then "NULL" '
    'else if Value.Is(value, type datetime) then "TO_DATE(\'" & DateTime.ToText(value, '
    '[Format = "yyyy-MM-dd HH:mm:ss", Culture = "en-US"]) & "\', \'YYYY-MM-DD HH24:MI:SS\')" '
    'else if Value.Is(value, type date) then "TO_DATE(\'" & Date.ToText(value, '
    '[Format = "yyyy-MM-dd", Culture = "en-US"]) & "\', \'YYYY-MM-DD\')" '
    'else if Value.Is(value, type number) then "(" & Number.ToText(value, "R", "en-US") & ")" '
    'else if Value.Is(value, type logical) then (if value then "1" else "0") '
    'else "\'" & Text.Replace(Text.From(value), "\'", "\'\'") & "\'"'
)


@dataclass
class PbipResult:
    """A generated Power BI project: files relative to the project folder, and its trace."""

    files: dict[str, bytes]
    trace: list[TraceEntry]
    findings: list[ConversionFinding]
    project_file: str

    def status_counts(self) -> dict[Status, int]:
        counts: dict[Status, int] = {"auto": 0, "manual": 0, "unsupported": 0}
        for entry in self.trace:
            counts[entry.status] += 1
        return counts


@dataclass
class _ModelColumn:
    name: str
    data_type: str | None = None
    source_column: str | None = None
    expression: str | None = None
    format_string: str | None = None


@dataclass
class _Measure:
    name: str
    expression: str
    format_string: str | None = None


@dataclass
class _ModelTable:
    name: str
    columns: list[_ModelColumn] = field(default_factory=list)
    measures: list[_Measure] = field(default_factory=list)
    source: str = ""
    steps: list[str] = field(default_factory=list)
    data: str = ""


@dataclass
class _Visual:
    key: str
    visual_type: str
    roles: dict[str, list[tuple[str, str, str]]] = field(default_factory=dict)
    sort: list[tuple[str, str, str]] = field(default_factory=list)
    text: str | None = None
    height: float = 0.0
    width: float = 0.0


def _id(*parts: str) -> str:
    return uuid.uuid5(_ID_NAMESPACE, ":".join(parts)).hex[:20]


def m_string(value: str) -> str:
    """Return a Power Query text literal; line breaks and ``#(`` use M escapes."""
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace('"', '""').replace("#(", "#(#)(")
    text = text.replace("\n", "#(lf)").replace("\t", "#(tab)")
    text = re.sub(r"[\x7f-\x9f\u2028\u2029]", lambda match: f"#({ord(match.group()):04X})", text)
    return f'"{text}"'


def m_identifier(name: str) -> str:
    return name if _IDENTIFIER.match(name) else '#"' + name.replace('"', '""') + '"'


def tmdl_name(name: str) -> str:
    return name if _IDENTIFIER.match(name) else "'" + name.replace("'", "''") + "'"


class _Project:
    def __init__(self, crd: CommonReportDefinition, name: str, options: GenerationOptions) -> None:
        self.crd = crd
        self.name = name
        self.options = options
        self.report_id = crd.report.id
        self.findings: list[ConversionFinding] = []
        self.trace: dict[str, TraceEntry] = {}
        analysis = _Generator(crd, options)
        analysis.build_parameters()
        analysis.build_oracle_values()
        analysis.build_datasets()
        self.analysis = analysis
        self.tables: list[_ModelTable] = []
        self.table_of_query: dict[str, _ModelTable] = {}
        self.column_refs: dict[str, tuple[str, str]] = {}
        self.parameter_refs: dict[str, str] = {}
        self.parameter_values: dict[str, str] = {}
        self.parameter_types: dict[str, str] = {}
        self.measure_names = _Names()
        self.visuals: list[_Visual] = []
        self.displayed: dict[str, float] = {}
        self.assumed: dict[tuple[str, str], str | None] = {}
        # The shared analysis reports data-model findings that apply to every target.
        for item in analysis.findings:
            if item.code in _SHARED_FINDINGS:
                self.finding(item.code, item.severity, item.trace_id, item.message)

    # Bookkeeping ---------------------------------------------------------------

    def finding(self, code: str, severity: Severity, trace_id: str | None, message: str) -> None:
        if any(item.code == code and item.trace_id == trace_id for item in self.findings):
            return
        self.findings.append(ConversionFinding(code, severity, trace_id, message))
        entry = self.trace.get(trace_id or "")
        if entry is not None and code not in entry.finding_codes:
            entry.finding_codes.append(code)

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
        for item in self.findings:
            if item.trace_id == trace_id and item.code not in entry.finding_codes:
                entry.finding_codes.append(item.code)

    # Parameters and Oracle-evaluated values -------------------------------------

    def build_parameters(self) -> list[str]:
        """Return Power Query parameter expressions for the user parameters."""
        expressions: list[str] = []
        for parameter in self.crd.parameters:
            name = self.analysis.report_parameters.get(parameter.trace_id)
            if parameter.kind == "system" or name is None:
                self.record(parameter.trace_id, "parameter", "manual", "not_converted")
                self.finding(
                    "SYSTEM_PARAMETER_NOT_CONVERTED",
                    "info",
                    parameter.trace_id,
                    "Oracle system parameters such as DESTYPE control output and "
                    "distribution; use Power BI export and subscriptions instead",
                )
                continue
            data_type = _DATA_TYPES.get((parameter.data_type or "").casefold(), "string")
            self.parameter_types[name] = data_type
            self.parameter_values[parameter.trace_id] = name
            self.parameter_refs[parameter.trace_id] = (
                f"MAX({quote_table(PARAMETERS_TABLE)}{quote_member(name)})"
            )
            expressions.append(self._parameter_expression(parameter, name, data_type))
            self.record(parameter.trace_id, "parameter", "auto", "dataset", f"Parameter:{name}")
            if parameter.validation_trigger:
                self.record(parameter.trace_id, "parameter", "manual", "dataset")
                self.finding(
                    "VALIDATION_TRIGGER_NOT_CONVERTED",
                    "warning",
                    parameter.trace_id,
                    "Parameter validation triggers have no semantic-model equivalent; move "
                    "the rule into the query or document it",
                )
        return expressions

    def _parameter_expression(self, parameter: Parameter, name: str, data_type: str) -> str:
        value = "null"
        default = parameter.default
        if default is not None:
            if data_type == "double":
                value = plain_number(default) or "null"
            elif data_type == "string":
                value = m_string(default)
            if value == "null":
                self.record(parameter.trace_id, "parameter", "manual", "dataset")
                self.finding(
                    "PARAMETER_DEFAULT_NOT_CONVERTED",
                    "warning",
                    parameter.trace_id,
                    "The parameter's initial value is not converted because its format is not "
                    "certain; set it in the semantic model's parameters",
                )
        meta = [
            "IsParameterQuery = true",
            f'Type = "{_PARAMETER_TYPES[data_type]}"',
            "IsParameterQueryRequired = false",
        ]
        lov = parameter.lov
        if lov is not None:
            items = [
                plain_number(item.value) if data_type == "double" else m_string(item.value)
                for item in lov.items
            ]
            values = [item for item in items if item is not None]
            if lov.type == "static" and values:
                meta.append(f"List = {{{', '.join(values)}}}")
            if lov.type != "static" or not values or len(values) < len(items):
                self.record(parameter.trace_id, "parameter", "manual", "dataset")
                self.finding(
                    "PARAMETER_LOV_NOT_CONVERTED",
                    "warning",
                    parameter.trace_id,
                    "Only static values of the parameter's own type become its suggested values; "
                    "add the others by hand if they are needed",
                )
        return f"expression {tmdl_name(name)} = {value} meta [{', '.join(meta)}]"

    def oracle_steps(self, sql: str, query_binds: dict[str, str | None]) -> tuple[list[str], str]:
        """Return the M steps that evaluate the Oracle values a SQL text needs, and the query.

        ``query_binds`` maps upper-cased bind names to CRD trace IDs.
        """
        steps: list[str] = []
        needed: list[str] = []
        masked = mask_sql_literals_and_comments(sql)
        parts: list[str] = []
        position = 0
        for match in _BIND.finditer(masked):
            ref = query_binds.get(match.group(1).upper())
            value = self._bind_value(ref)
            if value is None:
                continue
            parts.append(m_string(sql[position : match.start()]))
            parts.append(f"Lit({value})")
            position = match.end()
            if ref in self.analysis.oracle_values and ref not in needed:
                needed.append(ref)
        parts.append(m_string(sql[position:]))
        for ref in needed:
            oracle = self.analysis.oracle_values[ref]
            inner_binds = {
                bind.lstrip(":").upper(): next(
                    (key for key, value in self.parameter_values.items() if value == parameter),
                    None,
                )
                for bind, parameter in oracle.binds
            }
            _, inner = self.oracle_steps(oracle.sql, inner_binds)
            steps.append(
                f"{m_identifier('Value_' + oracle.parameter)} = Oracle.Database("
                f"{SERVER_PARAMETER}, [Query = {inner}]){{0}}[{_ORACLE_VALUE_FIELD}]"
            )
        return steps, " & ".join(part for part in parts if part != '""') or '""'

    def _bind_value(self, ref: str | None) -> str | None:
        if ref is None:
            return None
        if ref in self.parameter_values:
            return m_identifier(self.parameter_values[ref])
        if ref in self.analysis.oracle_values:
            return m_identifier("Value_" + self.analysis.oracle_values[ref].parameter)
        return None

    def parameters_table(self) -> _ModelTable | None:
        names = [
            (name, self.parameter_types[name], m_identifier(name))
            for name in self.parameter_values.values()
        ]
        steps: list[str] = []
        for column_id, oracle in self.analysis.oracle_values.items():
            column = self.analysis.derived[column_id]
            data_type = _DATA_TYPES.get((column.data_type or "").casefold(), "string")
            value_steps, _ = self.oracle_steps(f":{column.name}", {column.name.upper(): column_id})
            steps.extend(step for step in value_steps if step not in steps)
            names.append((oracle.parameter, data_type, m_identifier("Value_" + oracle.parameter)))
            self.parameter_refs[column_id] = (
                f"MAX({quote_table(PARAMETERS_TABLE)}{quote_member(oracle.parameter)})"
            )
            self.record(
                column_id,
                "formula",
                "auto",
                "dataset",
                f"Column:{PARAMETERS_TABLE}/{oracle.parameter}",
            )
            self.finding(
                "FORMULA_EVALUATED_IN_ORACLE",
                "info",
                column_id,
                "The formula is evaluated by Oracle with its original expression when the "
                "model refreshes, and its value is kept in the report parameters table",
            )
        if not names:
            return None
        table = _ModelTable(PARAMETERS_TABLE)
        for name, data_type, _ in names:
            table.columns.append(_ModelColumn(name, data_type, source_column=name))
            self.measure_names.take(name, "Measure")
        row_type = ", ".join(
            f"{m_identifier(name)} = nullable {_M_TYPES[data_type]}" for name, data_type, _ in names
        )
        values = ", ".join(value for _, _, value in names)
        table.source = self._let(
            [*steps, f"Source = #table(type table [{row_type}], {{{{{values}}}}})"],
            literal="Lit(" in "\n".join(steps),
        )
        return table

    def finish_sources(self) -> None:
        """Write each query table's Power Query, once its column types are final."""
        for table in self.tables:
            if not table.data:
                continue
            steps = list(table.steps)
            transforms = ", ".join(
                f"{{{m_string(column.source_column or '')}, type {_M_TYPES[column.data_type]}}}"
                for column in table.columns
                if column.data_type in _M_TYPES and column.source_column
            )
            if transforms:
                steps.append(f"Named = {table.data}")
                steps.append(f"Source = Table.TransformColumnTypes(Named, {{{transforms}}})")
            else:
                steps.append(f"Source = {table.data}")
            table.source = self._let(steps, literal="Lit(" in "\n".join(steps))

    @staticmethod
    def _let(steps: list[str], *, literal: bool = True) -> str:
        if literal:
            steps = [f"Lit = {_LITERAL_FUNCTION}", *steps]
        body = ",\n".join(f"    {step}" for step in steps)
        return f"let\n{body}\nin\n    Source"

    # Query tables ---------------------------------------------------------------

    def build_tables(self) -> None:
        for query in self.crd.data_model.queries:
            dataset = self.analysis.datasets[query.id]
            if query.source_type == "listOfValues":
                self.record(query.id, "query", "auto", "not_displayed")
                continue
            table = _ModelTable(dataset.name)
            status: Status = "auto"
            binds = {bind.name: bind.ref for bind in query.bind_references}
            for bind in query.bind_references:
                if self._bind_value(bind.ref) is None:
                    status = "manual"
                    self.finding(
                        "QUERY_BIND_COLUMN_NOT_CONVERTED"
                        if bind.kind == "column"
                        else "QUERY_BIND_NOT_CONVERTED",
                        "warning",
                        query.id,
                        "A bind reference is not a converted parameter, so the query keeps "
                        "it and fails on refresh until it is mapped by hand",
                    )
                elif bind.ref in self.parameter_values:
                    self.finding(
                        "PARAMETER_SET_AT_REFRESH",
                        "info",
                        bind.ref,
                        "The parameter's value is written into the Oracle SQL when the model "
                        "refreshes; change it in the semantic model's parameters, not with a "
                        "slicer",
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
            if query.parse_status != "parsed":
                status = "manual"
                self.finding(
                    "QUERY_NOT_PARSED",
                    "warning",
                    query.id,
                    "The local SQL analyser could not parse the query; it is kept verbatim "
                    "but its columns need review",
                )
            self._data_columns(table, dataset)
            if not table.columns:
                self.record(query.id, "query", "manual", "not_converted")
                self.finding(
                    "QUERY_COLUMNS_UNKNOWN",
                    "warning",
                    query.id,
                    "The query's columns are not known, so no table is generated; add the "
                    "query in Power BI Desktop",
                )
                continue
            steps, sql = self.oracle_steps(query.sql.strip(), binds)
            source = f"Oracle.Database({SERVER_PARAMETER}, [Query = {sql}])"
            named = query.selected_columns
            if "Lit(" in sql and named:
                # Oracle names an expression column after its text, which changes when a
                # bind becomes a literal, so the select list's names are restored by position.
                names = ", ".join(m_string(name) for name in named)
                selected = {name.lstrip(":").upper(): name for name in named}
                for column in table.columns:
                    key = (column.source_column or "").lstrip(":").upper()
                    if key in selected:
                        column.source_column = selected[key]
                steps.append(f"Data = {source}")
                source = (
                    "Table.RenameColumns(Data, List.Zip({List.FirstN(Table.ColumnNames(Data), "
                    f"{len(named)}), {{{names}}}}}))"
                )
            table.steps = steps
            table.data = source
            self.tables.append(table)
            self.table_of_query[query.id] = table
            self.record(query.id, "query", status, "dataset", f"Table:{table.name}")

    def _data_columns(self, table: _ModelTable, dataset: _Dataset) -> None:
        fields = {value: key for key, value in dataset.fields.items()}
        for field_name in dataset.field_names:
            if field_name in dataset.calculated:
                continue
            item_id = fields.get(field_name)
            item = self.analysis.data_items.get(item_id or "")
            # Reports 12c exports often give a number column only an oracleDatatype.
            oracle_type = (
                (item.data_type or item.source_attributes.get("oracleDatatype")) if item else None
            )
            data_type = _DATA_TYPES.get((oracle_type or "").casefold())
            if data_type is None:
                data_type = "string"
                self.assumed[(table.name, field_name)] = item_id
                self.finding(
                    "COLUMN_TYPE_ASSUMED",
                    "info",
                    item_id,
                    "The column's Oracle data type is not known, so it is loaded as text",
                )
            table.columns.append(
                _ModelColumn(field_name, data_type, source_column=dataset.data_fields[field_name])
            )
            self.measure_names.take(field_name, "Measure")
            if item_id:
                self.column_refs[item_id] = (table.name, field_name)
                self.record(
                    item_id, "dataItem", "auto", "dataset", f"Column:{table.name}/{field_name}"
                )

    def build_formulas(self) -> None:
        """Add query-level formulas as DAX calculated columns where they convert safely."""
        formulas = [
            column
            for column in self.crd.data_model.derived_columns
            if column.kind == "formula"
            and column.group_ref is not None
            and self.analysis.group_query.get(column.group_ref) in self.table_of_query
        ]
        pending = {column.id: column for column in formulas}
        progress = True
        while pending and progress:
            progress = False
            for column in list(pending.values()):
                outcome = self._formula(column)
                if outcome == "wait":
                    continue
                del pending[column.id]
                progress = True
        for column in pending.values():
            self._formula_not_converted(column, "FORMULA_USES_UNCONVERTED_FORMULA", "manual")

    def _formula(self, column: DerivedColumn) -> str:
        if column.id in self.analysis.running_totals:
            self._formula_not_converted(column, "RUNNING_TOTAL_NOT_CONVERTED", "manual")
            return "done"
        translation = column.translation
        if translation is None or translation.status != "auto" or translation.expression is None:
            status: Status = (
                "unsupported" if translation and translation.status == "unsupported" else "manual"
            )
            reason = (translation.reason_code if translation else None) or "FORMULA_NOT_CONVERTED"
            self._formula_not_converted(column, reason, status)
            return "done"
        query_id = self.analysis.group_query[column.group_ref or ""]
        table = self.table_of_query[query_id]
        references = column_references(translation.expression)
        for reference in sorted(references):
            target = self.analysis.derived.get(reference)
            if target is not None and target.kind == "summary":
                self._formula_not_converted(column, "FORMULA_REFERENCES_SUMMARY", "manual")
                return "done"
            if target is not None and target.kind == "placeholder":
                self._formula_not_converted(column, "FORMULA_REFERENCES_PLACEHOLDER", "manual")
                return "done"
            if reference in self.column_refs:
                if self.column_refs[reference][0] != table.name:
                    self._formula_not_converted(column, "FORMULA_CROSS_QUERY_REFERENCE", "manual")
                    return "done"
                continue
            if target is not None and target.kind == "formula" and target.id in self.trace:
                # The formula it uses has already been refused.
                self._formula_not_converted(column, "FORMULA_USES_UNCONVERTED_FORMULA", "manual")
                return "done"
            if target is not None and target.kind == "formula":
                return "wait"
            self._formula_not_converted(column, "FORMULA_CROSS_QUERY_REFERENCE", "manual")
            return "done"
        columns = {
            key: f"{quote_table(owner)}{quote_member(name)}"
            for key, (owner, name) in self.column_refs.items()
        }
        try:
            expression = render_dax(translation.expression, columns, self.parameter_refs)
        except ExpressionError as exc:
            self._formula_not_converted(column, exc.reason_code, "manual")
            return "done"
        name = _unique(column.name, {item.name.casefold() for item in table.columns})
        table.columns.append(_ModelColumn(name, expression=expression))
        self.measure_names.take(name, "Measure")
        self.column_refs[column.id] = (table.name, name)
        self.record(column.id, "formula", "auto", "dataset", f"Column:{table.name}/{name}")
        if "NOW()" in expression:
            self.finding(
                "SYSDATE_AS_REFRESH_TIME",
                "info",
                column.id,
                "SYSDATE is the database clock in Oracle; a calculated column takes the time "
                "of the model refresh, which is UTC in the Power BI service",
            )
        if _has_arithmetic(translation.expression):
            self.finding(
                "FORMULA_NULL_SEMANTICS_REVIEW",
                "info",
                column.id,
                "Oracle arithmetic with NULL returns NULL; DAX treats a blank value as zero "
                "in arithmetic, so review columns that can be empty",
            )
        return "done"

    def _formula_not_converted(self, column: DerivedColumn, reason: str, status: Status) -> None:
        self.record(column.id, "formula", status, "not_converted")
        self.finding(
            reason,
            "warning",
            column.id,
            "The formula is not converted to a calculated column; recreate it in Power BI "
            "Desktop if the interactive report needs it",
        )

    def build_measures(self) -> tuple[list[_Measure], dict[str, list[_Measure]]]:
        """Return report-level measures and measures for each reset group."""
        report_level: list[_Measure] = []
        by_group: dict[str, list[_Measure]] = {}
        for column in self.crd.data_model.derived_columns:
            if column.kind != "summary":
                continue
            translation = column.translation
            if translation is None or translation.status != "auto":
                status: Status = (
                    "unsupported"
                    if translation is not None and translation.status == "unsupported"
                    else "manual"
                )
                self.record(column.id, "summary", status, "not_converted")
                self.finding(
                    (translation.reason_code if translation else None) or "SUMMARY_NOT_CONVERTED",
                    "warning",
                    column.id,
                    "The summary is not translated automatically; recreate it as a measure",
                )
                continue
            function = AGGREGATES.get((column.function or "").casefold())
            source = self.column_refs.get(column.source_ref or "")
            if function is None or source is None:
                reason = (
                    "SUMMARY_OF_SUMMARY_NOT_CONVERTED"
                    if column.source_ref in self.analysis.derived
                    and self.analysis.derived[column.source_ref].kind == "summary"
                    else "SUMMARY_NOT_CONVERTED"
                    if function is None
                    else "SUMMARY_SOURCE_NOT_IN_DATASET"
                )
                self.record(column.id, "summary", "manual", "not_converted")
                self.finding(
                    reason,
                    "warning",
                    column.id,
                    "The summary's function or source column has no measure equivalent; "
                    "recreate it as a measure",
                )
                continue
            owner, source_name = source
            table = next(item for item in self.tables if item.name == owner)
            source_column = next(item for item in table.columns if item.name == source_name)
            if function in {"SUM", "AVERAGE"} and source_column.data_type == "string":
                if (owner, source_name) in self.assumed:
                    # Oracle sums only numbers, so a column it sums is numeric.
                    source_column.data_type = "double"
                    item_id = self.assumed.pop((owner, source_name))
                    self.findings = [
                        item
                        for item in self.findings
                        if not (item.code == "COLUMN_TYPE_ASSUMED" and item.trace_id == item_id)
                    ]
                else:
                    self.record(column.id, "summary", "manual", "not_converted")
                    self.finding(
                        "SUMMARY_SOURCE_NOT_NUMERIC",
                        "warning",
                        column.id,
                        "The summary adds or averages a text column; recreate it as a measure",
                    )
                    continue
            reset = column.reset_ref
            query_of_table = next(
                key for key, value in self.table_of_query.items() if value is table
            )
            if reset != "report" and self.analysis.group_query.get(reset or "") != query_of_table:
                self.record(column.id, "summary", "manual", "not_converted")
                self.finding(
                    "SUMMARY_RESET_NOT_IN_TABLE",
                    "warning",
                    column.id,
                    "The summary resets at a group outside its source table; recreate it as "
                    "a measure",
                )
                continue
            name = self.measure_names.take(column.name, "Measure")
            measure = _Measure(
                name,
                f"{function}({quote_table(owner)}{quote_member(source_name)})",
                source_column.format_string if function != "COUNTA" else "#,##0",
            )
            table.measures.append(measure)
            self.record(column.id, "summary", "auto", "displayed", f"Measure:{owner}/{name}")
            if reset == "report":
                report_level.append(measure)
            else:
                by_group.setdefault(reset or "", []).append(measure)
        for column_id, oracle in self.analysis.oracle_values.items():
            if column_id not in self.displayed:
                continue
            name = self.measure_names.take(f"{oracle.parameter} value", "Measure")
            measure = _Measure(
                name, f"MAX({quote_table(PARAMETERS_TABLE)}{quote_member(oracle.parameter)})"
            )
            parameters = next(item for item in self.tables if item.name == PARAMETERS_TABLE)
            parameters.measures.append(measure)
            report_level.append(measure)
            self.record(column_id, "formula", "auto", "displayed", f"Measure:{name}")
        return report_level, by_group

    # Layout ---------------------------------------------------------------------

    def layout_positions(self) -> None:
        """Find the components the Oracle layout displays, and their leftmost position."""
        for node in _walk(self.crd.layout.sections):
            if node.type != "field":
                continue
            kind, component = self.analysis.resolve_source(node)
            if kind != "component" or component is None:
                continue
            x = (
                node.geometry.x
                if node.geometry is not None and node.geometry.x is not None
                else 1e9
            )
            self.displayed[component] = min(self.displayed.get(component, x), x)
            if node.format_mask and component in self.column_refs:
                self._column_format(component, node.format_mask, node.trace_id)

    def _column_format(self, component: str, mask: str, trace_id: str) -> None:
        owner, name = self.column_refs[component]
        table = next(item for item in self.tables if item.name == owner)
        column = next(item for item in table.columns if item.name == name)
        try:
            column.format_string = column.format_string or dax_format(mask)
        except ExpressionError:
            self.finding(
                "FORMAT_MASK_NOT_CONVERTED",
                "info",
                trace_id,
                "The Oracle format mask has no DAX format string; the column uses the default "
                "format",
            )

    def table_columns(self, query_id: str) -> list[tuple[str, str]]:
        """Return the columns a table visual shows, in Oracle group and layout order."""
        table = self.table_of_query[query_id]
        chain = self.analysis.chains.get(query_id, [])
        levels = {group.id: index for index, group in enumerate(chain)}
        components = [
            (key, owner_name)
            for key, owner_name in self.column_refs.items()
            if owner_name[0] == table.name
        ]
        if self.options.profile != "data-extract":
            shown = [item for item in components if item[0] in self.displayed]
            components = shown or components
        order = {key: index for index, (key, _) in enumerate(components)}

        def group_of(component: str) -> str | None:
            if component in self.analysis.data_items:
                return self.analysis.data_items[component].group_ref
            derived = self.analysis.derived.get(component)
            return derived.group_ref if derived else None

        components.sort(
            key=lambda item: (
                levels.get(group_of(item[0]) or "", len(chain)),
                self.displayed.get(item[0], 1e9),
                order[item[0]],
            )
        )
        return [owner_name for _, owner_name in components]

    def break_columns(self, group: DataGroup) -> list[tuple[str, str]]:
        return [
            self.column_refs[item.id]
            for item in self.crd.data_model.data_items
            if item.group_ref == group.id
            and item.name in group.break_columns
            and item.id in self.column_refs
        ]

    def build_visuals(
        self, report_level: list[_Measure], by_group: dict[str, list[_Measure]]
    ) -> None:
        self.visuals.append(_Visual("title", "textbox", text=self.name, height=40))
        for measure in report_level:
            table = next(item for item in self.tables if measure in item.measures)
            self.visuals.append(
                _Visual(
                    f"card:{measure.name}",
                    "card",
                    {"Values": [("Measure", table.name, measure.name)]},
                    height=90,
                    width=220,
                )
            )
        for query_id, table in self.table_of_query.items():
            chain = self.analysis.chains.get(query_id, [])
            if self.options.profile != "data-extract" and len(chain) > 1:
                for column in self.break_columns(chain[0])[:2]:
                    self.visuals.append(
                        _Visual(
                            f"slicer:{table.name}:{column[1]}",
                            "slicer",
                            {"Values": [("Column", column[0], column[1])]},
                            height=120,
                            width=240,
                        )
                    )
        for query_id, table in self.table_of_query.items():
            chain = self.analysis.chains.get(query_id, [])
            for index, group in enumerate(chain):
                measures = by_group.get(group.id, [])
                rows = [
                    column for item in chain[: index + 1] for column in self.break_columns(item)
                ]
                if not measures or not rows:
                    continue
                self.visuals.append(
                    _Visual(
                        f"matrix:{group.id}",
                        "pivotTable",
                        {
                            "Rows": [("Column", owner, name) for owner, name in rows],
                            "Values": [("Measure", table.name, item.name) for item in measures],
                        },
                        height=300,
                    )
                )
                self.record(group.id, "group", "auto", "displayed", f"Visual:matrix:{group.name}")
            columns = self.table_columns(query_id)
            sort = [
                ("Column", owner, name)
                for group in chain
                for owner, name in self.break_columns(group)
            ]
            self.visuals.append(
                _Visual(
                    f"table:{table.name}",
                    "tableEx",
                    {"Values": [("Column", owner, name) for owner, name in columns]},
                    sort=sort,
                    height=600 if self.options.profile == "data-extract" else 400,
                )
            )
            for key, owner_name in self.column_refs.items():
                if owner_name in columns:
                    kind = "dataItem" if key in self.analysis.data_items else "formula"
                    self.record(key, kind, "auto", "displayed", f"Visual:table:{table.name}")

    # Remaining components -------------------------------------------------------

    def record_remaining(self) -> None:
        for group in self.crd.data_model.groups:
            if group.id not in self.trace:
                self.record(group.id, "group", "auto", "not_displayed")
        for item in self.crd.data_model.data_items:
            if item.id not in self.trace:
                self.record(item.id, "dataItem", "auto", "not_displayed")
        for column in self.crd.data_model.derived_columns:
            if column.id in self.trace:
                continue
            if column.kind == "placeholder":
                self.record(column.id, "placeholder", "manual", "not_converted")
                self.finding(
                    "PLACEHOLDER_NOT_CONVERTED",
                    "warning",
                    column.id,
                    "Placeholder columns are set by PL/SQL triggers and need a redesigned "
                    "expression or query column",
                )
            elif column.group_ref is None and column.kind == "formula":
                self.record(column.id, "formula", "manual", "not_converted")
                self.finding(
                    "FORMULA_NOT_CONVERTED",
                    "warning",
                    column.id,
                    "The report-level formula is not converted; recreate it as a measure if "
                    "the interactive report needs it",
                )
            else:
                self.record(column.id, column.kind, "manual", "not_converted")
        for link in self.crd.data_model.links:
            self.record(link.id, "dataLink", "manual", "not_converted")
            self.finding(
                "DATA_LINK_NOT_CONVERTED",
                "warning",
                link.id,
                "Master-detail data links are not converted to relationships; each query "
                "becomes its own table",
            )
        for trigger in self.crd.triggers:
            code = {
                "format": "FORMAT_TRIGGER_NOT_CONVERTED",
                "validation": "VALIDATION_TRIGGER_NOT_CONVERTED",
            }.get(trigger.kind, "REPORT_TRIGGER_NOT_CONVERTED")
            self.record(
                trigger.id,
                "trigger",
                "unsupported" if trigger.kind == "betweenPages" else "manual",
                "not_converted",
            )
            self.finding(
                code,
                "warning",
                trigger.id,
                "PL/SQL triggers are not converted; review the logic and implement it in "
                "the query, a measure or the surrounding process",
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
        layout = False
        for node in _walk(self.crd.layout.sections):
            if not _traceable(node) or node.trace_id in self.trace:
                continue
            layout = True
            if node.type in _UNCONVERTED_OBJECTS:
                self.record(node.trace_id, node.type, "manual", "not_converted")
                self.finding(
                    "LAYOUT_OBJECT_NOT_CONVERTED",
                    "warning",
                    node.trace_id,
                    "This layout object, for example an image or chart, is not converted; "
                    "add it in Power BI Desktop if it is needed",
                )
            else:
                self.record(node.trace_id, node.type, "auto", "not_displayed")
        if layout:
            self.finding(
                "PAPER_LAYOUT_NOT_REPRODUCED",
                "info",
                None,
                "The interactive report is table-first: it shows the data as tables, "
                "matrices, cards and slicers, not the paper layout, which the paginated "
                "report keeps",
            )
        self.finding(
            "DATA_SOURCE_CONNECTION_REQUIRED",
            "info",
            None,
            f"Set the {SERVER_PARAMETER} parameter to the Oracle net service name, then bind "
            "the published semantic model to an on-premises data gateway with a 64-bit "
            "Oracle client and schedule its refresh",
        )

    # Files ----------------------------------------------------------------------

    def files(self, parameters: list[str]) -> dict[str, bytes]:
        model = f"{self.name}.SemanticModel"
        report = f"{self.name}.Report"
        files: dict[str, str] = {
            f"{self.name}.pbip": _json(
                {
                    "$schema": SCHEMAS["pbip"],
                    "version": "1.0",
                    "artifacts": [{"report": {"path": report}}],
                    "settings": {"enableAutoRecovery": True},
                }
            ),
            ".gitignore": "**/.pbi/localSettings.json\n**/.pbi/cache.abf\n",
            f"{model}/.platform": self._platform("SemanticModel"),
            f"{model}/definition.pbism": _json(
                {"$schema": SCHEMAS["pbism"], "version": "4.2", "settings": {}}
            ),
            f"{model}/definition/database.tmdl": "database\n\tcompatibilityLevel: 1600\n",
            f"{model}/definition/model.tmdl": self._model_tmdl(),
            f"{model}/definition/expressions.tmdl": self._expressions_tmdl(parameters),
            f"{report}/.platform": self._platform("Report"),
            f"{report}/definition.pbir": _json(
                {
                    "$schema": SCHEMAS["pbir"],
                    "version": "4.0",
                    "datasetReference": {"byPath": {"path": f"../{model}"}},
                }
            ),
            f"{report}/definition/version.json": _json(
                {"$schema": SCHEMAS["version"], "version": "2.0.0"}
            ),
            f"{report}/definition/report.json": _json(
                {"$schema": SCHEMAS["report"], "themeCollection": {}}
            ),
        }
        for table in self.tables:
            files[f"{model}/definition/tables/{_file_name(table.name)}.tmdl"] = _table_tmdl(table)
        page = _id(self.report_id, "page")
        files[f"{report}/definition/pages/pages.json"] = _json(
            {"$schema": SCHEMAS["pages"], "pageOrder": [page], "activePageName": page}
        )
        width, visuals, height = self._layout()
        files[f"{report}/definition/pages/{page}/page.json"] = _json(
            {
                "$schema": SCHEMAS["page"],
                "name": page,
                "displayName": self.name[:100] or "Page 1",
                "displayOption": "FitToPage" if height <= 720 else "FitToWidth",
                "height": height,
                "width": width,
            }
        )
        for name, content in visuals:
            files[f"{report}/definition/pages/{page}/visuals/{name}/visual.json"] = content
        return {path: text.encode("utf-8") for path, text in sorted(files.items())}

    def _platform(self, kind: str) -> str:
        return _json(
            {
                "$schema": SCHEMAS["platform"],
                "metadata": {"type": kind, "displayName": self.name},
                "config": {
                    "version": "2.0",
                    "logicalId": str(uuid.uuid5(_ID_NAMESPACE, f"{self.report_id}:{kind}")),
                },
            }
        )

    def _model_tmdl(self) -> str:
        culture = self.options.language or "en-US"
        lines = [
            "model Model",
            f"\tculture: {culture}",
            "\tdefaultPowerBIDataSourceVersion: powerBI_V3",
            "\tdiscourageImplicitMeasures",
            f"\tsourceQueryCulture: {culture}",
            "",
        ]
        lines.extend(f"ref table {tmdl_name(table.name)}" for table in self.tables)
        return "\n".join(lines) + "\n"

    def _expressions_tmdl(self, parameters: list[str]) -> str:
        server = (
            f"expression {SERVER_PARAMETER} = {m_string(SERVER_PLACEHOLDER)} meta "
            '[IsParameterQuery = true, Type = "Text", IsParameterQueryRequired = true]'
        )
        return "\n\n".join([server, *parameters]) + "\n"

    def _layout(self) -> tuple[int, list[tuple[str, str]], int]:
        page = self.crd.report.page
        width = max(1280, round((page.width or 0) * _PX_PER_INCH))
        inner = width - 2 * _MARGIN
        y = float(_MARGIN)
        visuals: list[tuple[str, str]] = []
        rows: list[list[_Visual]] = []
        for visual in self.visuals:
            if visual.visual_type in {"card", "slicer"}:
                if rows and rows[-1][0].visual_type == visual.visual_type:
                    used = sum(item.width + _MARGIN for item in rows[-1])
                    if used + visual.width <= inner:
                        rows[-1].append(visual)
                        continue
                rows.append([visual])
            else:
                visual.width = inner
                rows.append([visual])
        z = 0
        for row in rows:
            x = float(_MARGIN)
            for visual in row:
                z += 1
                name = _id(self.report_id, "visual", visual.key)
                visuals.append((name, self._visual_json(name, visual, x, y, z)))
                x += visual.width + _MARGIN
            y += max(item.height for item in row) + _MARGIN
        return width, visuals, max(720, round(y))

    def _visual_json(self, name: str, visual: _Visual, x: float, y: float, z: int) -> str:
        body: dict[str, Any] = {"visualType": visual.visual_type}
        if visual.text is not None:
            body["objects"] = {
                "general": [
                    {
                        "properties": {
                            "paragraphs": [
                                {
                                    "textRuns": [
                                        {
                                            "value": visual.text,
                                            "textStyle": {"fontWeight": "bold", "fontSize": "16pt"},
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                ]
            }
        if visual.roles:
            query: dict[str, Any] = {
                "queryState": {
                    role: {"projections": [_projection(*item) for item in items]}
                    for role, items in visual.roles.items()
                }
            }
            if visual.sort:
                query["sortDefinition"] = {
                    "sort": [
                        {"field": _field(*item), "direction": "Ascending"} for item in visual.sort
                    ]
                }
            body["query"] = query
            body["drillFilterOtherVisuals"] = True
        return _json(
            {
                "$schema": SCHEMAS["visual"],
                "name": name,
                "position": {
                    "x": x,
                    "y": y,
                    "z": z * 1000,
                    "height": visual.height,
                    "width": visual.width,
                    "tabOrder": z * 1000,
                },
                "visual": body,
            }
        )


def _unique(name: str, used: set[str]) -> str:
    candidate = name
    suffix = 2
    while candidate.casefold() in used:
        candidate = f"{name}_{suffix}"
        suffix += 1
    return candidate


def _file_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def _field(kind: str, table: str, name: str) -> dict[str, Any]:
    return {kind: {"Expression": {"SourceRef": {"Entity": table}}, "Property": name}}


def _projection(kind: str, table: str, name: str) -> dict[str, Any]:
    return {
        "field": _field(kind, table, name),
        "queryRef": f"{table}.{name}",
        "nativeQueryRef": name,
    }


def _indent(text: str, tabs: int) -> Iterable[str]:
    prefix = "\t" * tabs
    for line in text.split("\n"):
        yield prefix + line if line else ""


def _single_line(text: str) -> str:
    """Return a TMDL value that has to stay on its line.

    A line break here would start a new line that Power BI reads as another model object,
    so a value that still has one stops the project instead of being written.
    """
    if re.search(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]", text):
        raise ValueError("A name or expression contains a line break")
    return text


def _table_tmdl(table: _ModelTable) -> str:
    lines = [f"table {tmdl_name(table.name)}", ""]
    for measure in table.measures:
        definition = _single_line(f"{tmdl_name(measure.name)} = {measure.expression}")
        lines.append(f"\tmeasure {definition}")
        if measure.format_string:
            lines.append(f"\t\tformatString: {_single_line(measure.format_string)}")
        lines.append("")
    for column in table.columns:
        if column.expression is not None:
            definition = _single_line(f"{tmdl_name(column.name)} = {column.expression}")
            lines.append(f"\tcolumn {definition}")
        else:
            lines.append(f"\tcolumn {_single_line(tmdl_name(column.name))}")
            lines.append(f"\t\tdataType: {column.data_type or 'string'}")
        if column.format_string:
            lines.append(f"\t\tformatString: {_single_line(column.format_string)}")
        lines.append("\t\tsummarizeBy: none")
        if column.source_column is not None:
            lines.append(f"\t\tsourceColumn: {_single_line(column.source_column)}")
        lines.append("")
    lines.append(f"\tpartition {tmdl_name(table.name)} = m")
    lines.append("\t\tmode: import")
    lines.append("\t\tsource =")
    lines.extend(_indent(table.source, 4))
    return "\n".join(lines) + "\n"


def generate_pbip(
    crd: CommonReportDefinition, name: str, options: GenerationOptions | None = None
) -> PbipResult:
    """Generate a Power BI project for a CRD whose Oracle data source is retained."""
    project = _Project(crd, name, options or GenerationOptions())
    parameters = project.build_parameters()
    parameters_table = project.parameters_table()
    if parameters_table is not None:
        project.tables.append(parameters_table)
    project.build_tables()
    project.build_formulas()
    project.layout_positions()
    report_level, by_group = project.build_measures()
    project.build_visuals(report_level, by_group)
    project.finish_sources()
    project.record_remaining()
    if project.options.profile == "data-extract":
        project.finding(
            "DATA_EXTRACT_PROFILE",
            "info",
            None,
            "The data-extract profile shows every column of each query in one table",
        )
    files = project.files(parameters)
    for entry in project.trace.values():
        entry.finding_codes = sorted(
            {item.code for item in project.findings if item.trace_id == entry.trace_id}
        )
    return PbipResult(
        files=files,
        trace=sorted(project.trace.values(), key=lambda item: item.trace_id),
        findings=project.findings,
        project_file=f"{name}.pbip",
    )
