"""Loss-aware Oracle Reports XML to Common Report Definition conversion."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from lxml import etree
from sqlglot import exp
from sqlglot.errors import ParseError

from ora2pbi.crd.formula import (
    FormulaResult,
    ReferenceResolutionError,
    analyse_formula,
    column_references,
    uses_date_arithmetic,
)
from ora2pbi.crd.models import (
    AttachedLibrary,
    ColumnResolution,
    CommonReportDefinition,
    CrdFinding,
    DataGroup,
    DataItem,
    DataLink,
    DataModel,
    DerivedColumn,
    Feature,
    FormulaTranslation,
    Geometry,
    Layout,
    LayoutNode,
    ListOfValues,
    LovItem,
    PageMargins,
    PageSetup,
    Parameter,
    ProgramUnit,
    Query,
    QueryBindReference,
    ReportMetadata,
    ReportSource,
    SourceLocation,
    Trigger,
    UnknownElement,
)
from ora2pbi.discovery.catalog import OfflineCatalogue
from ora2pbi.discovery.config import DiscoveryConfig
from ora2pbi.discovery.sql_parser import (
    is_cte_reference,
    is_system_object,
    mask_sql_literals_and_comments,
    parse_oracle_sql,
    physical_tables,
    scope_sources,
    select_branches,
)
from ora2pbi.discovery.xml_census import (
    BUILDER_ELEMENTS,
    XMLCensus,
    bind_names,
    census_xml,
    formula_plsql,
    program_unit_text,
    program_unit_texts,
    summary_classification,
    summary_reset,
)

_MODELED_ELEMENTS = BUILDER_ELEMENTS | {
    "comment",
    "report",
    "data",
    "dataSource",
    "select",
    "group",
    "dataItem",
    "formula",
    "summary",
    "placeholder",
    "link",
    "parameter",
    "userParameter",
    "systemParameter",
    "listOfValues",
    "selectStatement",
    "programUnits",
    "function",
    "procedure",
    "packageSpec",
    "packageBody",
    "textSource",
    "trigger",
    "section",
    "body",
    "margin",
    "frame",
    "repeatingFrame",
    "field",
    "boilerplate",
    "line",
    "horizontalLine",
    "verticalLine",
    "rectangle",
    "image",
    "anchor",
    "pageHeader",
    "pageFooter",
    "header",
    "footer",
    "geometryInfo",
    "location",
    "font",
    "color",
    "page",
    "paper",
    "paperLayout",
    "formatTrigger",
    "formatTriggerSource",
    "validationTrigger",
    "listItem",
    "item",
    "value",
    "attachedLibraries",
    "attachedLibrary",
    "library",
    "layout",
    "advancedLayout",
    "textSegment",
    "string",
    "text",
    "pageNumber",
    "pageTotal",
}
_LAYOUT_ELEMENTS = {
    "generalLayout",
    "textSettings",
    "visualSettings",
    "section",
    "body",
    "margin",
    "frame",
    "repeatingFrame",
    "field",
    "boilerplate",
    "line",
    "horizontalLine",
    "verticalLine",
    "rectangle",
    "image",
    "anchor",
    "pageHeader",
    "pageFooter",
    "header",
    "footer",
    "pageBreak",
    "newPage",
    "advancedLayout",
    "formatTrigger",
    "formatTriggerSource",
    "location",
    "textSegment",
    "string",
    "text",
    "pageNumber",
    "pageTotal",
    "font",
    "color",
    "geometryInfo",
}
# Only "sum" appears in Oracle's documented XML examples; the other spellings are
# unverified assumptions. Anything else is never defaulted to a sum.
_SUMMARY_FUNCTIONS = {"sum", "count", "avg", "average", "min", "max", "first", "last"}
_AUTO_CAPABLE_CODES = {"ORA_FORMULA_SIMPLE", "ORA_SUMMARY_REGULAR"}
_DERIVED_COLUMN_CODES = {"ORA_FORMULA_COLUMN", "ORA_SUMMARY_COLUMN", "ORA_PLACEHOLDER_COLUMN"}
_STATUS_RANK = {"auto": 0, "manual": 1, "unsupported": 2}
_FORMULA_FINDING_MESSAGES = {
    "FORMULA_REFERENCE_UNRESOLVED": (
        "A formula bind reference does not match a report column or parameter; "
        "the PL/SQL is retained for manual review"
    ),
    "FORMULA_REFERENCE_AMBIGUOUS": (
        "A formula bind reference matches more than one report column or parameter; "
        "the PL/SQL is retained for manual review"
    ),
    "FORMULA_DATE_ARITHMETIC_UNSUPPORTED": (
        "The formula adds to or subtracts from a date. Oracle counts in days, which Power BI "
        "expressions do not, so the PL/SQL is retained for manual translation"
    ),
    "FORMULA_TOO_COMPLEX": (
        "The formula is too long or too deeply nested to translate; the PL/SQL is retained "
        "for manual review"
    ),
}
_DEPENDENCY_MESSAGES = {
    "DEPENDENCY_NOT_AUTO": (
        "Column depends on a formula, summary or placeholder column that is not "
        "automatically translated"
    ),
    "DEPENDENCY_CYCLE": "Column is part of a circular column dependency",
}
_QUERY_BIND_MESSAGES = {
    "QUERY_BIND_COLUMN_REFERENCE": (
        "A query bind names a report column, not a parameter; it is an implicit dependency "
        "on the column's query and must not become a report parameter"
    ),
    "QUERY_BIND_SAME_QUERY_COLUMN": (
        "A query bind names a column of the same query and requires manual review"
    ),
    "QUERY_BIND_UNRESOLVED": (
        "A query bind does not match a report column or parameter and requires manual review"
    ),
    "QUERY_BIND_AMBIGUOUS": (
        "A query bind matches more than one report column or parameter and requires manual review"
    ),
}
_LEXICAL = re.compile(r"(?<!&)&([A-Za-z][A-Za-z0-9_$#]*)")
_UNIT_FACTORS = {
    "in": 1.0,
    "inch": 1.0,
    "inches": 1.0,
    "cm": 1 / 2.54,
    "mm": 1 / 25.4,
    "pt": 1 / 72,
    "point": 1 / 72,
    "points": 1 / 72,
    "centimeter": 1 / 2.54,
    "centimeters": 1 / 2.54,
}
_ALIGNMENTS = {
    "start": "Left",
    "left": "Left",
    "end": "Right",
    "right": "Right",
    "center": "Center",
}
_LAYOUT_VERIFIED = {
    "field",
    "section",
    "formatMask",
    "formatTrigger",
    "textColor",
    "fillColor",
    "lineColor",
    "font",
    "fontSize",
    "fontStyle",
}


def _local_name(element: etree._Element) -> str:
    if isinstance(element, etree._Comment):
        return "comment"
    if isinstance(element, etree._ProcessingInstruction):
        return "processingInstruction"
    return str(etree.QName(element).localname)


@dataclass(frozen=True)
class _Symbol:
    """A report column or parameter that a bind reference can name."""

    kind: Literal["column", "parameter"]
    trace_id: str
    name: str
    location: SourceLocation


def _location(element: etree._Element) -> SourceLocation:
    return SourceLocation(
        element_path=element.getroottree().getpath(element),
        line=element.sourceline,
    )


def _attributes(element: etree._Element) -> dict[str, str]:
    return {
        etree.QName(key).localname: value
        for key, value in sorted(element.attrib.items(), key=lambda item: item[0])
    }


class _TraceIds:
    """The trace ID of every element in a report, worked out in one pass.

    An ID joins the names of an element's ancestors. A name or tag shared by siblings
    gets an ordinal, so finding it for one element at a time would rescan its siblings.
    """

    def __init__(self, report_id: str, root: etree._Element) -> None:
        self._report_id = report_id
        # The dictionary also keeps lxml's element objects alive, so they stay valid keys.
        self._paths: dict[etree._Element, str] = {root: ""}
        for parent in root.iter():
            children = [(child, _local_name(child), child.get("name")) for child in parent]
            named = Counter((tag, name) for _, tag, name in children if name)
            seen: Counter[object] = Counter()
            prefix = self._paths[parent]
            for child, tag, name in children:
                seen[tag] += 1
                if name:
                    seen[tag, name] += 1
                    part = f"{name}[{seen[tag, name]}]" if named[tag, name] > 1 else name
                else:
                    part = f"{tag.upper()}[{seen[tag]}]"
                self._paths[child] = f"{prefix}/{part}" if prefix else part

    def __call__(self, element: etree._Element) -> str:
        return f"{self._report_id}:{self._paths[element] or 'REPORT'}"


def _nearest(element: etree._Element, tag: str) -> etree._Element | None:
    return next(
        (parent for parent in element.iterancestors() if _local_name(parent) == tag),
        None,
    )


def _text(element: etree._Element) -> str:
    return "".join(element.itertext())


# Physical candidate tables at one scope level, and whether that scope also reads a CTE,
# a subquery or an Oracle system object, which can supply columns no table has.
_ScopeLevel = tuple[frozenset[str], bool]
_PSEUDO_COLUMNS = frozenset(
    {"ROWNUM", "ROWID", "LEVEL", "USER", "UID", "SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE"}
)


def _table_ref(table: exp.Table) -> str:
    return ".".join(part.upper() for part in (table.catalog, table.db, table.name) if part)


def _parse_select(sql: str) -> tuple[exp.Expression, list[exp.Select], str]:
    masked = mask_sql_literals_and_comments(sql)
    lexical_marker = "ORA2PBI_LEXICAL_PARAMETER"
    marker_suffix = 1
    while re.search(rf"\b{lexical_marker}\b", sql, re.IGNORECASE):
        lexical_marker = f"ORA2PBI_LEXICAL_{marker_suffix:04d}"
        marker_suffix += 1
    for match in reversed(list(_LEXICAL.finditer(masked))):
        sql = sql[: match.start()] + lexical_marker + sql[match.end() :]
    statements = parse_oracle_sql(sql)
    if len(statements) != 1:
        raise ParseError("Expected one Oracle SELECT statement")
    statement = statements[0]
    branches = select_branches(statement)
    if not branches:
        raise ParseError("Expected one Oracle SELECT statement")
    if len({len(branch.expressions) for branch in branches}) != 1:
        raise ParseError("The branches of a set operation select different numbers of columns")
    return statement, branches, lexical_marker


def _is_physical(source: exp.Expression) -> bool:
    return (
        isinstance(source, exp.Table)
        and not is_cte_reference(source)
        and not is_system_object(source)
    )


def _column_scopes(column: exp.Column) -> list[_ScopeLevel] | None:
    """Return where a column can come from, innermost SELECT first; None if not physical.

    Each SELECT is resolved on its own, so an alias reused in another UNION branch or
    subquery never changes what a column means here.
    """
    name = column.name.upper()
    qualifier = (column.table or "").upper()
    if (not qualifier and name in _PSEUDO_COLUMNS) or name in {"NEXTVAL", "CURRVAL"}:
        return None
    order = column.find_ancestor(exp.Order)
    if not qualifier and order is not None:
        # ORDER BY can name an output column: a SELECT's alias, or any output name of a
        # set operation's first branch.
        owner = order.parent
        if isinstance(owner, exp.Select):
            names = {(item.alias or "").upper() for item in owner.expressions if item.alias}
        elif isinstance(owner, exp.SetOperation) and select_branches(owner):
            names = {
                (item.alias_or_name or "").upper()
                for item in select_branches(owner)[0].expressions
            }
        else:
            names = set()
        if name in names:
            return None
    levels: list[_ScopeLevel] = []
    scope = column.find_ancestor(exp.Select)
    while scope is not None:
        sources = scope_sources(scope)
        if qualifier:
            source = sources.get(qualifier)
            if source is not None:
                return [(frozenset({_table_ref(source)}), False)] if _is_physical(source) else None
        else:
            physical = frozenset(
                _table_ref(source) for source in sources.values() if _is_physical(source)
            )
            levels.append((physical, any(not _is_physical(s) for s in sources.values())))
        scope = scope.find_ancestor(exp.Select)
    return levels


def _select_aliases(
    sql: str,
) -> tuple[list[str], list[str], list[str], dict[str, list[list[_ScopeLevel] | None]]]:
    statement, branches, lexical_marker = _parse_select(sql)
    tables = sorted({_table_ref(table) for table in physical_tables(statement)})
    scopes: dict[str, list[list[_ScopeLevel] | None]] = {}
    for column in statement.find_all(exp.Column):
        if not column.name or column.name.upper() == lexical_marker.upper():
            continue
        key = ".".join(part.upper() for part in (column.table, column.name) if part)
        scopes.setdefault(key, []).append(_column_scopes(column))
    # A set operation's columns take their names from its first branch, as in Oracle.
    selected = [
        (item.alias_or_name or "").upper()
        for item in branches[0].expressions
        if item.alias_or_name
    ]
    return tables, sorted(scopes), selected, scopes


def _select_items(sql: str) -> list[tuple[str | None, str]] | None:
    """Return each output column of the first branch: its own name, if any, and its text."""
    try:
        _, branches, _ = _parse_select(sql)
    except (ParseError, RecursionError, ValueError):
        return None
    items: list[tuple[str | None, str]] = []
    for item in branches[0].expressions:
        if isinstance(item, exp.Alias):
            own = item.alias.upper()
        elif isinstance(item, exp.Column):
            own = item.name.upper()
        else:
            own = None
        items.append((own, re.sub(r"\s+", "", item.sql(dialect="oracle")).upper()))
    return items


def _catalogue_status(
    tables: list[str], catalogue: OfflineCatalogue
) -> Literal["resolved", "partial", "unavailable"]:
    if not catalogue.objects:
        return "unavailable"
    if not tables:
        # A parsed query that reads only DUAL, CTEs or system objects has nothing to check.
        return "resolved"
    states = [catalogue.resolve(table) for table in tables]
    return "resolved" if all(state == "found" for state in states) else "partial"


def _table_columns(reference: str, catalogue: OfflineCatalogue) -> set[str] | None:
    parts = [part.strip('"`').upper() for part in reference.split(".")]
    keys: list[tuple[str, str]] = []
    if len(parts) >= 2:
        key = (parts[-2], parts[-1])
        if key in catalogue.objects:
            keys.append(key)
        elif key in catalogue.synonyms:
            keys.append(catalogue.synonyms[key])
    else:
        keys.extend(key for key in catalogue.objects if key[1] == parts[0])
    if len(keys) != 1:
        return None
    item = catalogue.objects.get(keys[0])
    return set(item.columns) if item is not None else None


def _resolve_columns(
    columns: list[str],
    scopes: dict[str, list[list[_ScopeLevel] | None]],
    catalogue: OfflineCatalogue,
) -> list[ColumnResolution]:
    if not catalogue.objects:
        return [ColumnResolution(name=column, status="unavailable") for column in columns]
    resolutions: list[ColumnResolution] = []
    for column in columns:
        column_name = column.split(".")[-1].strip('"').upper()
        outcomes: list[tuple[str, str | None]] = []
        for levels in scopes.get(column, []):
            outcomes.append(_resolve_occurrence(column_name, levels, catalogue))
        physical = [outcome for outcome in outcomes if outcome[0] != "derived"]
        if not physical:
            resolutions.append(ColumnResolution(name=column, status="derived"))
        elif any(status == "unresolved" for status, _ in physical):
            resolutions.append(ColumnResolution(name=column, status="unresolved"))
        elif all(status == "resolved" for status, _ in physical):
            # The same alias can name different tables in different SELECTs, such as UNION
            # branches, so each table the column resolves to is recorded.
            resolutions.extend(
                ColumnResolution(name=column, table_ref=table, status="resolved")
                for table in sorted({table for _, table in physical if table})
            )
        else:
            resolutions.append(ColumnResolution(name=column, status="ambiguous"))
    return resolutions


def _resolve_occurrence(
    column_name: str, levels: list[_ScopeLevel] | None, catalogue: OfflineCatalogue
) -> tuple[str, str | None]:
    if levels is None:
        return "derived", None
    for physical, other_sources in levels:
        matches = [
            table
            for table in sorted(physical)
            if column_name in (_table_columns(table, catalogue) or set())
        ]
        if len(matches) == 1:
            return "resolved", matches[0]
        if len(matches) > 1:
            return "ambiguous", None
        # A table without catalogue metadata could hold the column, so it stays unresolved
        # rather than being credited to a CTE or subquery.
        if any(_table_columns(table, catalogue) is None for table in physical):
            return "unresolved", None
        if other_sources:
            return "derived", None
    return "unresolved", None


def _query_model(
    element: etree._Element,
    query_id: str,
    name: str,
    sql: str,
    source_type: str,
    sql_element: etree._Element | None,
    census: XMLCensus,
    catalogue: OfflineCatalogue,
    finding: Any,
) -> Query:
    source_location = _location(element)
    reference = next(
        (item for item in census.queries if item.name.casefold() == name.casefold()),
        None,
    )
    # Bind references are resolved once the report's symbol table is complete.
    lexical_parameters = (
        reference.lexical_parameters
        if reference is not None
        else sorted(
            {item.upper() for item in _LEXICAL.findall(mask_sql_literals_and_comments(sql))}
        )
    )
    if not sql.strip():
        return Query(
            id=query_id,
            name=name,
            sql=sql,
            source_type=source_type,
            lexical_params=lexical_parameters,
            parse_status="empty",
            source_location=source_location,
            sql_source_location=_location(sql_element) if sql_element is not None else None,
            source_attributes=_attributes(element),
        )
    try:
        tables, columns, selected, scopes = _select_aliases(sql)
        if reference is not None and reference.table_references:
            tables = reference.table_references
        if lexical_parameters and reference is not None and reference.lexical_parameters:
            lexical_parameters = reference.lexical_parameters
        if lexical_parameters:
            finding(
                "LEXICAL_PARAMETER_REQUIRES_REVIEW",
                "warning",
                query_id,
                source_location,
                "Lexical SQL parameters require manual security and semantics review",
            )
        column_resolutions = _resolve_columns(columns, scopes, catalogue)
        table_status = _catalogue_status(tables, catalogue)
        column_problem = any(
            item.status in {"ambiguous", "unresolved"} for item in column_resolutions
        )
        if table_status == "partial" or column_problem:
            finding(
                "QUERY_CATALOGUE_UNRESOLVED",
                "warning",
                query_id,
                source_location,
                "One or more query references could not be resolved against the offline catalogue",
            )
        return Query(
            id=query_id,
            name=name,
            sql=sql,
            source_type=source_type,
            lexical_params=lexical_parameters,
            tables=tables,
            referenced_columns=columns,
            column_resolutions=column_resolutions,
            selected_columns=selected,
            catalogue_status="partial" if column_problem else table_status,
            parse_status="parsed",
            source_location=source_location,
            sql_source_location=_location(sql_element) if sql_element is not None else None,
            source_attributes=_attributes(element),
        )
    except (ParseError, RecursionError, ValueError):
        finding(
            "QUERY_PARSE_FAILED",
            "warning",
            query_id,
            source_location,
            "Oracle SQL could not be parsed by the local SQL analyser; original SQL is retained",
        )
        return Query(
            id=query_id,
            name=name,
            sql=sql,
            source_type=source_type,
            lexical_params=lexical_parameters,
            catalogue_status="partial" if catalogue.objects else "unavailable",
            parse_status="failed",
            source_location=source_location,
            sql_source_location=_location(sql_element) if sql_element is not None else None,
            source_attributes=_attributes(element),
        )


def _parse_number(element: etree._Element | None, key: str) -> float | None:
    if element is None:
        return None
    raw = element.get(key)
    if raw is None:
        child = next((item for item in element if _local_name(item) == key), None)
        raw = _text(child).strip() if child is not None else None
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None


def _has_source_value(element: etree._Element, key: str) -> bool:
    return element.get(key) is not None or any(
        _local_name(child) == key for child in element
    )


def _normalise_inches(value: float | None, factor: float | None) -> float | None:
    # Rounded to remove binary floating-point noise such as 0.49999999999999994.
    if value is None or factor is None:
        return None
    return round(value * factor, 6)


def _unit_factor(element: etree._Element, root: etree._Element) -> float | None:
    for candidate in (element, *_ancestors(element), root):
        for key in ("units", "unit", "measurementUnit", "unitOfMeasurement"):
            raw = candidate.get(key)
            if raw:
                return _UNIT_FACTORS.get(raw.strip().casefold())
    # Reports Builder writes only non-default properties; the default unit is inches.
    if _local_name(root) == "report" and root.get("DTDVersion"):
        return 1.0
    return None


def _ancestors(element: etree._Element) -> list[etree._Element]:
    return list(element.iterancestors())


def _main_section(root: etree._Element) -> etree._Element | None:
    """Return the main layout section, which Reports 12c sizes with width and height."""
    sections = [
        element
        for element in root.iter()
        if _local_name(element) == "section" and _local_name(element.getparent()) == "layout"
    ]
    main = next((item for item in sections if item.get("name") == "main"), None)
    if main is None and len(sections) == 1:
        main = sections[0]
    if main is None or (main.get("width") is None and main.get("height") is None):
        return None
    return main


def _page_setup(root: etree._Element, finding: Any, trace_id: str) -> PageSetup:
    page = next(
        (
            element
            for element in root.iter()
            if _local_name(element) in {"paperLayout", "page", "paper"}
        ),
        None,
    )
    if page is None:
        page = _main_section(root)
    if page is None:
        return PageSetup()
    factor = _unit_factor(page, root)
    width_key = next(
        (key for key in ("width", "paperWidth", "pageWidth") if page.get(key) is not None),
        "width",
    )
    height_key = next(
        (key for key in ("height", "paperHeight", "pageHeight") if page.get(key) is not None),
        "height",
    )
    width = _parse_number(page, width_key)
    height = _parse_number(page, height_key)
    invalid_values = [
        key
        for key in (width_key, height_key)
        if _has_source_value(page, key)
        and _parse_number(page, key) is None
    ]
    names = {
        "top": ("topMargin", "marginTop"),
        "bottom": ("bottomMargin", "marginBottom"),
        "left": ("leftMargin", "marginLeft"),
        "right": ("rightMargin", "marginRight"),
    }
    margins: dict[str, float | None] = {}
    for side, candidates in names.items():
        raw = next(
            (page.get(candidate) for candidate in (*candidates, side) if page.get(candidate)),
            None,
        )
        if raw is None:
            margin = next(
                (child for child in page.iter() if _local_name(child) == "margin"),
                None,
            )
            raw = next(
                (
                    margin.get(candidate)
                    for candidate in candidates
                    if margin is not None and margin.get(candidate)
                ),
                None,
            )
        try:
            margins[side] = (
                _normalise_inches(float(raw), factor)
                if raw is not None and factor is not None
                else None
            )
        except ValueError:
            margins[side] = None
            invalid_values.append(f"{side}Margin")
    if invalid_values:
        finding(
            "PAGE_VALUE_UNPARSED",
            "warning",
            trace_id,
            _location(page),
            "One or more page dimensions or margins could not be normalised and remain "
            "in source XML",
        )
    if factor is None and (width is not None or height is not None or any(margins.values())):
        finding(
            "PAGE_UNITS_UNVERIFIED",
            "warning",
            trace_id,
            _location(page),
            "Page dimensions are preserved in source attributes because their units are unverified",
        )
    orientation = page.get("orientation", "").casefold()
    if orientation not in {"portrait", "landscape"}:
        if page.get("orientation") is not None:
            finding(
                "PAGE_ORIENTATION_UNSUPPORTED",
                "warning",
                trace_id,
                _location(page),
                "Page orientation is retained in source attributes because its value is "
                "unsupported",
            )
        orientation = "unknown"
    return PageSetup(
        width=_normalise_inches(width, factor),
        height=_normalise_inches(height, factor),
        orientation=orientation,
        margins=PageMargins(**margins),
        source_attributes=_attributes(page),
        source_xml=etree.tostring(page, encoding="unicode", with_tail=False),
    )


def _geometry(
    element: etree._Element,
    root: etree._Element,
    finding: Any,
    trace_id: str,
) -> Geometry | None:
    geometry = next(
        (
            child
            for child in element.iter()
            if child is not element and _local_name(child) in {"geometryInfo", "location"}
        ),
        None,
    )
    if geometry is None:
        return None
    factor = _unit_factor(geometry, root)
    values = {key: _parse_number(geometry, key) for key in ("x", "y", "width", "height")}
    invalid_values = [
        key
        for key in values
        if _has_source_value(geometry, key) and values[key] is None
    ]
    if invalid_values:
        finding(
            "GEOMETRY_VALUE_UNPARSED",
            "warning",
            trace_id,
            _location(geometry),
            "One or more geometry values could not be normalised and remain in source attributes",
        )
    if factor is None and any(value is not None for value in values.values()):
        finding(
            "GEOMETRY_UNITS_UNVERIFIED",
            "warning",
            trace_id,
            _location(geometry),
            "Layout geometry is retained in source attributes because its units are unverified",
        )
    return Geometry(
        x=_normalise_inches(values["x"], factor),
        y=_normalise_inches(values["y"], factor),
        width=_normalise_inches(values["width"], factor),
        height=_normalise_inches(values["height"], factor),
    )


def _element_font(element: etree._Element) -> dict[str, str]:
    """Read Reports 12c <font>, <textSettings> and alignment into the node's font style."""
    style: dict[str, str] = {}
    font = next((child for child in element if _local_name(child) == "font"), None)
    if font is None and _local_name(element) == "text":
        font = next(
            (
                child
                for segment in element
                if _local_name(segment) == "textSegment"
                for child in segment
                if _local_name(child) == "font"
            ),
            None,
        )
    if font is not None:
        if font.get("face"):
            style["font"] = font.get("face", "")
        if font.get("size"):
            style["fontSize"] = font.get("size", "")
        styles = [
            name
            for name in ("bold", "italic", "underline")
            if (font.get(name) or "").casefold() in {"yes", "true"}
        ]
        if styles:
            style["fontStyle"] = " ".join(styles)
        if font.get("textColor"):
            style["textColor"] = font.get("textColor", "")
    alignment = element.get("alignment")
    settings = next((child for child in element if _local_name(child) == "textSettings"), None)
    if settings is not None and settings.get("justify"):
        alignment = settings.get("justify")
    if alignment and alignment.casefold() in _ALIGNMENTS:
        style["textAlign"] = _ALIGNMENTS[alignment.casefold()]
    return style


def _visual_settings(element: etree._Element) -> dict[str, str]:
    """Read Reports 12c <visualSettings> line and fill properties."""
    settings = next((child for child in element if _local_name(child) == "visualSettings"), None)
    if settings is None:
        return {}
    mapping = {
        "lineForegroundColor": "lineColor",
        "linePattern": "linePattern",
        "lineWidth": "lineWidth",
        "fillPattern": "fillPattern",
        "fillForegroundColor": "fillColor",
        "textColor": "textColor",
    }
    return {
        target: settings.get(source, "")
        for source, target in mapping.items()
        if settings.get(source)
    }


def _layout_node(
    element: etree._Element,
    root: etree._Element,
    trace_ids: _TraceIds,
    finding: Any,
) -> LayoutNode:
    name = _local_name(element)
    trace_id = trace_ids(element)
    attributes = _attributes(element)
    text: str | None = None
    if name in {"string", "textSegment", "boilerplate", "text", "formatTriggerSource"}:
        value = _text(element)
        text = value if value else None
    font = {
        key: value
        for key, value in attributes.items()
        if key.casefold()
        in {"font", "fontsize", "fontstyle", "fontweight", "fontwidth", "fontspacing"}
    }
    colour = {
        key: value
        for key, value in attributes.items()
        if key.casefold() in {"textcolor", "fillcolor", "linecolor", "color"}
    }
    font.update(_element_font(element))
    colour.update(_visual_settings(element))
    children = [
        _layout_node(child, root, trace_ids, finding)
        for child in element
        if _local_name(child) in _LAYOUT_ELEMENTS
    ]
    if name == "boilerplate" and text is None:
        pieces = [
            _text(child)
            for child in element.iter()
            if child is not element and _local_name(child) == "string"
        ]
        text = "".join(pieces) or None
    documented = name in {"field", "section"} or any(
        key in _LAYOUT_VERIFIED for key in attributes
    )
    return LayoutNode(
        trace_id=trace_id,
        type=name,
        name=attributes.get("name"),
        source_ref=attributes.get("source"),
        print_direction=attributes.get("printDirection"),
        text=text,
        format_mask=attributes.get("formatMask"),
        geometry=_geometry(element, root, finding, trace_id),
        font=font,
        colour=colour,
        attributes=attributes,
        children=children,
        source_location=_location(element),
        verification="documented" if documented else "unverified",
    )


def _layout(root: etree._Element, trace_ids: _TraceIds, finding: Any) -> Layout:
    layout_root = next(
        (element for element in root.iter() if _local_name(element) == "layout"),
        None,
    )
    if layout_root is None:
        return Layout()
    sections = [
        _layout_node(element, root, trace_ids, finding)
        for element in layout_root
        if _local_name(element) in _LAYOUT_ELEMENTS
    ]
    return Layout(sections=sections, source_attributes=_attributes(layout_root))


def build_crd(
    report_id: str,
    source_relative_path: str,
    source_format: str,
    source_hash: str,
    census: XMLCensus,
    catalogue: OfflineCatalogue,
) -> CommonReportDefinition:
    """Build a validated CRD from a hardened XML census and its parsed tree."""
    root = census.root
    if root is None:
        raise ValueError("XML census did not retain its safely parsed document")
    tree = root.getroottree()
    trace_ids = _TraceIds(report_id, root)
    findings: list[CrdFinding] = []
    unknown_elements: list[UnknownElement] = []
    finding_counter = 0

    def add_finding(
        code: str,
        severity: str,
        trace_id: str | None,
        source_location: SourceLocation | None,
        message: str,
    ) -> str:
        nonlocal finding_counter
        finding_counter += 1
        finding_id = f"CRD-F-{finding_counter:04d}"
        findings.append(
            CrdFinding(
                id=finding_id,
                code=code,
                severity=severity,  # type: ignore[arg-type]
                trace_id=trace_id,
                source_location=source_location,
                message=message,
            )
        )
        return finding_id

    for existing in census.findings:
        if existing.code == "UNKNOWN_XML_ELEMENT":
            continue
        add_finding(
            existing.code,
            existing.severity,
            None,
            SourceLocation(
                element_path=existing.location.element_path,
                line=existing.location.line,
            )
            if existing.location
            else None,
            existing.message,
        )

    def unmodeled(element: etree._Element) -> bool:
        # XML comments are kept verbatim; Oracle's <comment> element is a modelled note.
        if isinstance(element, etree._Comment):
            return True
        return _local_name(element) not in _MODELED_ELEMENTS

    for element in root.iter():
        if unmodeled(element) or (
            _local_name(element) in {"programUnits", "attachedLibraries"}
            and bool(element.attrib)
        ):
            trace_id = trace_ids(element)
            finding_id = add_finding(
                "UNMODELLED_XML_ELEMENT",
                "warning",
                trace_id,
                _location(element),
                "XML element is not modelled; its serialised XML is retained verbatim",
            )
            unknown_elements.append(
                UnknownElement(
                    path=tree.getpath(element),
                    line=element.sourceline,
                    xml=etree.tostring(element, encoding="unicode", with_tail=False),
                    finding_id=finding_id,
                )
            )

    report_trace = trace_ids(root)
    report = ReportMetadata(
        id=report_id,
        name=root.get("name") or Path(source_relative_path).stem,
        source=ReportSource(
            path=source_relative_path,
            format=source_format,
            sha256=source_hash,
            dtd_version=root.get("DTDVersion"),
            attributes=_attributes(root),
        ),
        page=_page_setup(root, add_finding, report_trace),
        source_location=_location(root),
        attributes=_attributes(root),
    )
    program_units: list[ProgramUnit] = []
    unit_text = program_unit_texts(root)
    for element in root.iter():
        if _local_name(element) not in {"function", "procedure", "packageSpec", "packageBody"}:
            continue
        name = element.get("name") or _local_name(element).upper()
        program_units.append(
            ProgramUnit(
                id=trace_ids(element),
                name=name,
                kind=element.get("type") or _local_name(element),
                return_type=element.get("returnType"),
                text=program_unit_text(element),
                source_location=_location(element),
                source_attributes=_attributes(element),
            )
        )

    data_model = DataModel()
    query_by_source: dict[str, str] = {}
    data_source_ids: dict[str, list[str]] = {}
    data_sources = [item for item in root.iter() if _local_name(item) == "dataSource"]
    for index, source in enumerate(data_sources, 1):
        name = source.get("name") or f"QUERY_{index:04d}"
        select = next((child for child in source if _local_name(child) == "select"), None)
        sql = _text(select) if select is not None else ""
        source_type = "select" if select is not None else "unknown"
        sql_element = source
        query_id = trace_ids(source)
        query_by_source[tree.getpath(source)] = query_id
        source_name = (source.get("name") or "").strip()
        if source_name:
            data_source_ids.setdefault(source_name.casefold(), []).append(query_id)
        query = _query_model(
            sql_element,
            query_id,
            name,
            sql,
            source_type,
            select,
            census,
            catalogue,
            add_finding,
        )
        data_model.queries.append(query)
        groups = [child for child in source.iter() if _local_name(child) == "group"]
        for index, group in enumerate(groups, 1):
            group_name = group.get("name") or f"GROUP_{index:02d}"
            parent_group = _nearest(group, "group")
            level = 1 + sum(
                _local_name(ancestor) == "group" for ancestor in group.iterancestors()
            )
            data_group = DataGroup(
                id=trace_ids(group),
                name=group_name,
                query_ref=query_id,
                parent=trace_ids(parent_group) if parent_group is not None else None,
                level=level,
                break_columns=[
                    item.get("name", "")
                    for item in group.iter()
                    if _local_name(item) == "dataItem"
                    and _nearest(item, "group") is group
                    and item.get("name")
                ],
                source_location=_location(group),
                source_attributes=_attributes(group),
            )
            data_model.groups.append(data_group)

    for node in root.iter():
        if _local_name(node) == "selectStatement":
            parameter = _nearest(node, "parameter")
            parameter_name = parameter.get("name") if parameter is not None else "PARAMETER"
            name = f"{parameter_name}_LOV"
            query_id = trace_ids(node)
            data_model.queries.append(
                _query_model(
                    node,
                    query_id,
                    name,
                    _text(node),
                    "listOfValues",
                    node,
                    census,
                    catalogue,
                    add_finding,
                )
            )

    selected_by_query = {
        query.id: query.selected_columns for query in data_model.queries
    }
    select_items = {
        query.id: _select_items(query.sql)
        for query in data_model.queries
        if query.parse_status == "parsed"
    }
    for source in data_sources:
        source_query = query_by_source[tree.getpath(source)]
        for item in source.iter():
            if _local_name(item) != "dataItem":
                continue
            group = _nearest(item, "group")
            group_ref = trace_ids(group) if group is not None else None
            name = item.get("name") or "DATA_ITEM"
            selected = selected_by_query.get(source_query, [])
            matched = next((column for column in selected if column == name.upper()), None)
            if matched is None:
                # Oracle Reports records the column name the database described for the data
                # item, which is the only name an unaliased expression such as :P_X has.
                descriptor = next(
                    (child for child in item if _local_name(child) == "dataDescriptor"), None
                )
                described = (
                    (descriptor.get("descriptiveExpression") or "").strip()
                    if descriptor is not None
                    else ""
                )
                order = (descriptor.get("order") or "") if descriptor is not None else ""
                items = select_items.get(source_query)
                if described and items is not None and order.isdigit():
                    # Trust the descriptor only when the column at its position agrees: it
                    # has that name, or it is an unnamed expression with that text.
                    position = int(order)
                    if 1 <= position <= len(items):
                        own, text = items[position - 1]
                        normalised = re.sub(r"\s+", "", described).upper()
                        if own == described.upper() or (own is None and text == normalised):
                            matched = described.upper()
            data_model.data_items.append(
                DataItem(
                    id=trace_ids(item),
                    name=name,
                    group_ref=group_ref,
                    data_type=item.get("datatype"),
                    expression=item.get("expression"),
                    select_column_ref=matched,
                    source_location=_location(item),
                    source_attributes=_attributes(item),
                )
            )

    derived_elements = [
        element
        for element in root.iter()
        if _local_name(element) in {"formula", "summary", "placeholder"}
    ]
    # Oracle Reports resolves :name against report columns and parameters, whose
    # names are unique across the data model, so lookups are case-insensitive.
    symbols: dict[str, list[_Symbol]] = {}

    def declare(
        kind: Literal["column", "parameter"],
        trace_id: str,
        name: str | None,
        location: SourceLocation,
    ) -> None:
        if name and name.strip():
            symbols.setdefault(name.strip().casefold(), []).append(
                _Symbol(kind, trace_id, name.strip(), location)
            )

    for data_item in data_model.data_items:
        declare(
            "column",
            data_item.id,
            data_item.source_attributes.get("name"),
            data_item.source_location,
        )
    for element in derived_elements:
        declare("column", trace_ids(element), element.get("name"), _location(element))
    for element in root.iter():
        if _local_name(element) in {"parameter", "userParameter", "systemParameter"}:
            declare(
                "parameter",
                trace_ids(element),
                element.get("name"),
                _location(element),
            )
    for entries in symbols.values():
        columns_only = all(entry.kind == "column" for entry in entries)
        for entry in entries[1:]:
            add_finding(
                "DUPLICATE_COLUMN_NAME" if columns_only else "DUPLICATE_PARAMETER_NAME",
                "warning",
                entry.trace_id,
                entry.location,
                "Report column and parameter names must be unique; references to this "
                "name are ambiguous",
            )

    def lookup(name: str | None, kinds: set[str]) -> tuple[_Symbol | None, str]:
        entries = symbols.get((name or "").strip().casefold(), [])
        if len(entries) > 1:
            return None, "AMBIGUOUS"
        if not entries or entries[0].kind not in kinds:
            return None, "UNRESOLVED"
        return entries[0], ""

    def unique(index: dict[str, list[str]], name: str | None) -> tuple[str | None, str]:
        matches = index.get((name or "").strip().casefold(), [])
        if len(matches) == 1:
            return matches[0], ""
        return None, "AMBIGUOUS" if matches else "UNRESOLVED"

    def resolve_bind(name: str) -> dict[str, Any]:
        symbol, problem = lookup(name, {"column", "parameter"})
        if symbol is None:
            raise ReferenceResolutionError(f"FORMULA_REFERENCE_{problem}")
        return {"node": symbol.kind, "ref": symbol.trace_id, "name": symbol.name}

    groups_by_name: dict[str, list[str]] = {}
    for data_group in data_model.groups:
        group_name = data_group.source_attributes.get("name", "").strip()
        if group_name:
            groups_by_name.setdefault(group_name.casefold(), []).append(data_group.id)

    dates = {
        trace_ids(element)
        for element in root.iter()
        if any(
            (element.get(attribute) or "").strip().casefold().startswith(("date", "timestamp"))
            for attribute in ("datatype", "oracleDatatype")
        )
    }
    issues_by_column: dict[str, list[tuple[str, str]]] = {}
    for element in derived_elements:
        kind = _local_name(element)
        trace_id = trace_ids(element)
        group = _nearest(element, "group")
        source = _nearest(element, "dataSource")
        group_ref = trace_ids(group) if group is not None else None
        if group_ref is None and source is not None:
            default_group = source.get("defaultGroupName")
            group_ref = (
                trace_ids(
                    next(
                        (
                            candidate
                            for candidate in source.iter()
                            if _local_name(candidate) == "group"
                            and candidate.get("name") == default_group
                        ),
                        source,
                    ),
                )
                if default_group
                else None
            )
        issues: list[tuple[str, str]] = []
        plsql: str | None = None
        source_ref: str | None = None
        reset_ref: str | None = None
        if kind == "formula":
            plsql = formula_plsql(element, unit_text)
            result = analyse_formula(plsql, resolve_bind)
            if result.status == "auto" and uses_date_arithmetic(result.expression, dates):
                result = FormulaResult(
                    "manual", reason_code="FORMULA_DATE_ARITHMETIC_UNSUPPORTED"
                )
            translation = FormulaTranslation(
                status=result.status,
                expression=result.expression,
                rule_id=result.rule_id,
                reason_code=result.reason_code,
            )
        elif kind == "summary":
            classification = summary_classification(element)
            function_name = (element.get("function") or "").strip().casefold()
            unknown_function = (
                classification != "percent_of_total" and function_name not in _SUMMARY_FUNCTIONS
            )
            if unknown_function:
                issues.append(
                    (
                        "UNKNOWN_SUMMARY_FUNCTION",
                        "Summary function is not recognised and has not been defaulted",
                    )
                )
            elif classification == "percent_of_total":
                issues.append(
                    (
                        "SUMMARY_PERCENT_OF_TOTAL_UNSUPPORTED",
                        "Percent-of-total summary requires manual translation review",
                    )
                )
            if classification == "page_reset":
                issues.append(
                    (
                        "SUMMARY_PAGE_RESET_UNSUPPORTED",
                        "Page-reset summary requires manual translation review",
                    )
                )
            symbol, problem = lookup(element.get("source"), {"column"})
            if symbol is None:
                issues.append(
                    (
                        f"SUMMARY_SOURCE_{problem}",
                        "Summary source does not identify exactly one report column",
                    )
                )
            else:
                source_ref = symbol.trace_id
            reset_name = summary_reset(element) or ""
            if reset_name.casefold() in {"report", "page"}:
                reset_ref = reset_name.casefold()
            else:
                reset_ref, problem = unique(groups_by_name, reset_name)
                if reset_ref is None:
                    issues.append(
                        (
                            f"SUMMARY_RESET_{problem}",
                            "Summary reset does not identify exactly one group, report or page",
                        )
                    )
            summary_status: Literal["auto", "manual", "unsupported"] = (
                "unsupported" if unknown_function else "manual" if issues else "auto"
            )
            translation = FormulaTranslation(
                status=summary_status,
                rule_id="S-SUMMARY" if summary_status == "auto" else None,
                reason_code=issues[0][0] if issues else None,
            )
        else:
            translation = FormulaTranslation(
                status="manual",
                reason_code="PLACEHOLDER_REQUIRES_REDEVELOPMENT",
            )
            issues.append(
                (
                    "PLACEHOLDER_REQUIRES_REDEVELOPMENT",
                    "Placeholder column is preserved and requires an explicit target "
                    "implementation",
                )
            )
        issues_by_column[trace_id] = issues
        data_model.derived_columns.append(
            DerivedColumn(
                id=trace_id,
                name=element.get("name") or kind.upper(),
                kind=kind,  # type: ignore[arg-type]
                group_ref=group_ref,
                data_type=element.get("datatype"),
                plsql=plsql,
                function=element.get("function"),
                source=element.get("source"),
                source_ref=source_ref,
                reset=summary_reset(element) if kind == "summary" else element.get("reset"),
                reset_ref=reset_ref,
                compute=element.get("compute"),
                translation=translation,
                source_location=_location(element),
                source_attributes=_attributes(element),
            )
        )

    derived_by_id = {column.id: column for column in data_model.derived_columns}

    def is_auto(column: DerivedColumn) -> bool:
        return column.translation is not None and column.translation.status == "auto"

    def derived_dependencies(column: DerivedColumn) -> set[str]:
        if column.kind == "formula" and column.translation is not None:
            references = column_references(column.translation.expression)
        else:
            references = {column.source_ref} if column.source_ref else set()
        return references & derived_by_id.keys()

    def downgrade(column: DerivedColumn, suffix: str) -> None:
        code = f"{'FORMULA' if column.kind == 'formula' else 'SUMMARY'}_{suffix}"
        column.translation = FormulaTranslation(status="manual", reason_code=code)
        issues_by_column[column.id].append((code, _DEPENDENCY_MESSAGES[suffix]))

    # Only automatic columns can be downgraded, so only their edges are needed.
    dependencies = {
        column.id: derived_dependencies(column)
        for column in data_model.derived_columns
        if is_auto(column)
    }
    cyclic: set[str] = set()
    for start in sorted(dependencies):
        pending = list(dependencies[start])
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current == start:
                cyclic.add(start)
                break
            if current not in seen:
                seen.add(current)
                pending.extend(dependencies.get(current, ()))
    for column_id in sorted(cyclic):
        downgrade(derived_by_id[column_id], "DEPENDENCY_CYCLE")
    changed = True
    while changed:
        changed = False
        for column_id in sorted(dependencies):
            column = derived_by_id[column_id]
            if is_auto(column) and any(
                not is_auto(derived_by_id[dependency]) for dependency in dependencies[column_id]
            ):
                downgrade(column, "DEPENDENCY_NOT_AUTO")
                changed = True

    for column in data_model.derived_columns:
        column_issues = issues_by_column[column.id]
        if column.kind == "formula" and not is_auto(column) and not column_issues:
            reason = (
                column.translation.reason_code if column.translation is not None else None
            ) or "FORMULA_REQUIRES_REVIEW"
            column_issues.append(
                (
                    reason,
                    _FORMULA_FINDING_MESSAGES.get(
                        reason,
                        "Formula is retained as PL/SQL and requires manual translation review",
                    ),
                )
            )
        for code, message in column_issues:
            add_finding(code, "warning", column.id, column.source_location, message)

    group_query = {data_group.id: data_group.query_ref for data_group in data_model.groups}
    column_query: dict[str, str | None] = {
        item.id: group_query.get(item.group_ref or "") for item in data_model.data_items
    }
    column_query.update(
        (column.id, group_query.get(column.group_ref or ""))
        for column in data_model.derived_columns
    )

    def link_column(name: str, query_id: str | None) -> tuple[str | None, str]:
        symbol, problem = lookup(name, {"column"})
        if symbol is None:
            return None, problem
        if query_id is not None and column_query.get(symbol.trace_id) != query_id:
            return None, "UNRESOLVED"
        return symbol.trace_id, ""

    for link in root.iter():
        if _local_name(link) != "link":
            continue
        link_problems: list[str] = []
        parent_group, problem = unique(groups_by_name, link.get("parentGroup"))
        if parent_group is None:
            link_problems.append(f"DATA_LINK_PARENT_GROUP_{problem}")
        child_query, problem = unique(data_source_ids, link.get("childQuery"))
        if child_query is None:
            link_problems.append(f"DATA_LINK_CHILD_QUERY_{problem}")
        # Group-level links omit the columns; a named column must belong to the
        # parent group's query or to the child query respectively.
        parent_column = child_column = None
        parent_column_name = (link.get("parentColumn") or "").strip()
        if parent_column_name:
            parent_column, problem = link_column(
                parent_column_name, group_query.get(parent_group or "")
            )
            if parent_column is None:
                link_problems.append(f"DATA_LINK_PARENT_COLUMN_{problem}")
        child_column_name = (link.get("childColumn") or "").strip()
        if child_column_name:
            child_column, problem = link_column(child_column_name, child_query)
            if child_column is None:
                link_problems.append(f"DATA_LINK_CHILD_COLUMN_{problem}")
        link_id = trace_ids(link)
        for code in link_problems:
            add_finding(
                code,
                "warning",
                link_id,
                _location(link),
                "Data-link reference does not identify exactly one object of the expected "
                "kind; the source name is retained in source attributes",
            )
        data_model.links.append(
            DataLink(
                id=link_id,
                name=link.get("name") or "DATA_LINK",
                parent_group=parent_group,
                parent_column=parent_column,
                child_query=child_query,
                child_column=child_column,
                condition=link.get("condition"),
                sql_clause=link.get("sqlClause"),
                source_location=_location(link),
                source_attributes=_attributes(link),
            )
        )

    def query_bind(query: Query, name: str) -> QueryBindReference:
        # A bind to another query's column is an implicit master-detail
        # dependency; a generator must never turn it into a report parameter.
        symbol, problem = lookup(name, {"column", "parameter"})
        reference: QueryBindReference
        if symbol is None:
            code = f"QUERY_BIND_{problem}"
            status: Literal["ambiguous", "unresolved"] = (
                "ambiguous" if problem == "AMBIGUOUS" else "unresolved"
            )
            reference = QueryBindReference(name=name, status=status)
        elif symbol.kind == "parameter":
            return QueryBindReference(
                name=name, kind="parameter", ref=symbol.trace_id, status="resolved"
            )
        else:
            owner = column_query.get(symbol.trace_id)
            code = (
                "QUERY_BIND_SAME_QUERY_COLUMN"
                if owner == query.id
                else "QUERY_BIND_COLUMN_REFERENCE"
            )
            reference = QueryBindReference(
                name=name, kind="column", ref=symbol.trace_id, query_ref=owner, status="resolved"
            )
        add_finding(
            code,
            "warning",
            query.id,
            query.sql_source_location or query.source_location,
            _QUERY_BIND_MESSAGES[code],
        )
        return reference

    for query in data_model.queries:
        query.bind_references = [query_bind(query, name) for name in bind_names(query.sql)]

    parameters: list[Parameter] = []
    for element in root.iter():
        kind = _local_name(element)
        if kind not in {"parameter", "userParameter", "systemParameter"}:
            continue
        name = element.get("name") or kind.upper()
        lov_node = next(
            (child for child in element if _local_name(child) == "listOfValues"),
            None,
        )
        lov = None
        if lov_node is not None:
            select_node = next(
                (child for child in lov_node if _local_name(child) == "selectStatement"),
                None,
            )
            query_ref = None
            if select_node is not None:
                query_ref = trace_ids(select_node)
            values = [
                LovItem(
                    trace_id=trace_ids(value_node),
                    value=value_node.get("value") or _text(value_node).strip(),
                    display_value=value_node.get("displayValue")
                    or value_node.get("display")
                    or None,
                    source_location=_location(value_node),
                    source_attributes=_attributes(value_node),
                )
                for value_node in lov_node
                if _local_name(value_node) in {"value", "item", "listItem"}
            ]
            lov = ListOfValues(
                trace_id=trace_ids(lov_node),
                type="sql" if select_node is not None else "static" if values else "unknown",
                query_ref=query_ref,
                sql=_text(select_node) if select_node is not None else None,
                items=values,
                restrict_to_list=(
                    lov_node.get("restrictToList", "").casefold() in {"yes", "true", "1"}
                )
                if lov_node.get("restrictToList") is not None
                else None,
                source_location=_location(lov_node),
                source_attributes=_attributes(lov_node),
            )
            if lov.type == "unknown":
                add_finding(
                    "PARAMETER_LOV_UNRESOLVED",
                    "warning",
                    trace_ids(lov_node),
                    _location(lov_node),
                    "List-of-values structure is retained but its entries could not be classified",
                )
        parameters.append(
            Parameter(
                trace_id=trace_ids(element),
                name=name,
                kind="system" if kind == "systemParameter" else "user",
                data_type=element.get("datatype"),
                default=element.get("initialValue"),
                multi_value=element.get("multiValue", "").casefold() in {"yes", "true", "1"},
                lov=lov,
                validation_trigger=element.get("validationTrigger"),
                source_location=_location(element),
                source_attributes=_attributes(element),
            )
        )

    attached_libraries: list[AttachedLibrary] = []
    for element in root.iter():
        if _local_name(element) not in {"attachedLibrary", "library"}:
            continue
        attached_libraries.append(
            AttachedLibrary(
                id=trace_ids(element),
                name=element.get("name") or element.get("fileName") or "ATTACHED_LIBRARY",
                source_location=_location(element),
                source_attributes=_attributes(element),
            )
        )

    triggers: list[Trigger] = []
    trigger_tags = {
        "beforeReportTrigger": "beforeReport",
        "afterReportTrigger": "afterReport",
        "beforeParameterFormTrigger": "beforeParameterForm",
        "afterParameterFormTrigger": "afterParameterForm",
        "betweenPagesTrigger": "betweenPages",
        "validationTrigger": "validation",
        "formatTrigger": "format",
        "trigger": "trigger",
    }
    for element in root.iter():
        tag = _local_name(element)
        if tag in trigger_tags:
            reference = element.get("source") or element.get("name") or _text(element).strip()
            source_text = (
                unit_text.get(reference.casefold())
                if reference.casefold() in unit_text
                else _text(element)
            )
            triggers.append(
                Trigger(
                    id=trace_ids(element),
                    kind=trigger_tags[tag],
                    object_ref=(
                        element.getparent().get("name")
                        if element.getparent() is not None
                        else None
                    ),
                    program_unit_ref=reference or None,
                    plsql=source_text or None,
                    source_location=_location(element),
                    source_attributes=_attributes(element),
                )
            )
        for attribute, value in element.attrib.items():
            attribute_name = etree.QName(attribute).localname
            if attribute_name in trigger_tags and value:
                triggers.append(
                    Trigger(
                        id=f"{trace_ids(element)}:{attribute_name}",
                        kind=trigger_tags[attribute_name],
                        object_ref=element.get("name"),
                        program_unit_ref=value,
                        plsql=unit_text.get(value.casefold()),
                        source_location=_location(element),
                        source_attributes={attribute_name: value},
                    )
                )

    features: list[Feature] = []
    census_locations = census.locations
    elements_by_path = {tree.getpath(element): element for element in root.iter()}
    for code, count in sorted(census.features.items()):
        paths = [
            location.element_path
            for location in census_locations.get(code, [])
        ]
        if not paths and code == "ORA_LIST_OF_VALUES_QUERY":
            paths = [
                tree.getpath(element)
                for element in root.iter()
                if _local_name(element) == "selectStatement"
            ]
        for index in range(count):
            path = paths[index] if index < len(paths) else None
            located = elements_by_path.get(path) if path is not None else None
            trace_id = trace_ids(located) if located is not None else report_trace
            status: Literal["auto", "manual", "unsupported"] = (
                "unsupported"
                if any(word in code for word in ("UNSUPPORTED", "SRW_DO_SQL"))
                else "manual"
            )
            reason_code = None
            derived = derived_by_id.get(trace_id)
            if derived is not None and derived.translation is not None:
                derived_status = derived.translation.status
                # Column and simple/regular codes take the column's status; any other
                # code may lower it but never raise it, so it is never automatic.
                if code in _AUTO_CAPABLE_CODES or code in _DERIVED_COLUMN_CODES:
                    status = derived_status
                elif _STATUS_RANK[derived_status] > _STATUS_RANK[status]:
                    status = derived_status
                if status != "auto":
                    reason_code = derived.translation.reason_code
            features.append(
                Feature(code=code, trace_id=trace_id, status=status, reason_code=reason_code)
            )

    data_node = next(
        (element for element in root if _local_name(element) == "data"),
        None,
    )
    data_model.source_attributes = _attributes(data_node) if data_node is not None else {}
    return CommonReportDefinition(
        report=report,
        parameters=parameters,
        data_model=data_model,
        program_units=program_units,
        attached_libraries=attached_libraries,
        triggers=triggers,
        layout=_layout(root, trace_ids, add_finding),
        unknown_elements=unknown_elements,
        findings=findings,
        features=features,
    )


def convert_xml_to_crd(
    xml_path: Path,
    report_id: str,
    source_relative_path: str,
    source_format: str,
    source_hash: str,
    config: DiscoveryConfig,
    catalogue: OfflineCatalogue,
) -> CommonReportDefinition:
    """Parse securely, build and schema-validate one CRD in memory."""
    census = census_xml(xml_path, config)
    crd = build_crd(
        report_id=report_id,
        source_relative_path=source_relative_path,
        source_format=source_format,
        source_hash=source_hash,
        census=census,
        catalogue=catalogue,
    )
    return CommonReportDefinition.model_validate(crd.model_dump())


def write_crd(crd: CommonReportDefinition, output_root: Path) -> Path:
    validated = CommonReportDefinition.model_validate_json(crd.canonical_json())
    target = output_root / "ir" / f"{crd.report.id}.crd.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(validated.canonical_json(), encoding="utf-8", newline="\n")
    return target


def load_crd(path: Path) -> CommonReportDefinition:
    """Load a CRD using the same Pydantic schema used to write it."""
    return CommonReportDefinition.model_validate_json(path.read_text(encoding="utf-8"))
