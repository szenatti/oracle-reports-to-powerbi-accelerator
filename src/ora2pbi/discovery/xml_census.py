"""Hardened, loss-aware census of Oracle Reports XML."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Literal

from lxml import etree

from ora2pbi.crd.formula import analyse_formula
from ora2pbi.discovery.config import DiscoveryConfig
from ora2pbi.discovery.models import (
    DiscoveryFinding,
    FeatureCount,
    QueryReference,
    SourceLocation,
)
from ora2pbi.discovery.sql_parser import mask_sql_literals_and_comments

_BIND_PARAMETER = re.compile(r":([A-Za-z][A-Za-z0-9_$#]*)")
_LEXICAL_PARAMETER = re.compile(r"(?<!&)&([A-Za-z][A-Za-z0-9_$#]*)")
# Reports 12c exports always contain these. They hold Builder display data, data
# descriptors, HTML, XML and JSP web output settings, or layout properties that
# are read into their parent's style, so they are recognised rather than unknown.
BUILDER_ELEMENTS = frozenset(
    {
        "dataDescriptor",
        "dataItemPrivate",
        "displayInfo",
        "xmlSettings",
        "generalLayout",
        "textSettings",
        "visualSettings",
        "points",
        "point",
        "reportHtmlEscapes",
        "beforeReportHtmlEscape",
        "afterReportHtmlEscape",
        "beforePageHtmlEscape",
        "afterPageHtmlEscape",
        "beforeFormHtmlEscape",
        "afterFormHtmlEscape",
        "pageNavigationHtmlEscape",
        "webSource",
        "reportPrivate",
        "reportWebSettings",
        "colorPalette",
    }
)
_KNOWN_ELEMENTS = BUILDER_ELEMENTS | {
    "report",
    "data",
    "dataSource",
    "select",
    "group",
    "dataItem",
    "dataDescriptor",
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
    "field",
    "frame",
    "repeatingFrame",
    "boilerplate",
    "chart",
    "image",
    "anchor",
    "section",
    "body",
    "margin",
    "location",
    "geometryInfo",
    "textSegment",
    "string",
    "attachedLibraries",
    "attachedLibrary",
    "library",
    "reportLayout",
    "layout",
    "advancedLayout",
    "displayInfo",
    "comment",
    "filter",
    "dimension",
    "exception",
    "rowDelimiter",
    "xmlSettings",
    "file",
    "source",
    "hyperlink",
    "subreport",
    "subReport",
    "drillLink",
    "drillDown",
    "horizontalLine",
    "verticalLine",
    "rectangle",
    "line",
    "graphic",
    "webSource",
    "paperLayout",
    "page",
    "object",
    "graphicText",
    "font",
    "color",
    "border",
    "fill",
    "pen",
    "brush",
    "text",
    "marginInfo",
    "paper",
    "pageNumber",
    "pageTotal",
    "imageSource",
    "imageFile",
    "validationTrigger",
    "formatTrigger",
    "formatTriggerSource",
    "parameterForm",
    "pageHeader",
    "pageFooter",
    "pageBreak",
    "newPage",
    "header",
    "footer",
    "crossProduct",
    "distribution",
    "bursting",
    "javaImport",
    "javaClass",
    "beforeReportTrigger",
    "afterReportTrigger",
    "beforeParameterFormTrigger",
    "afterParameterFormTrigger",
    "betweenPagesTrigger",
}
_FEATURE_TAGS = {
    "dataSource": "ORA_QUERY",
    "group": "ORA_GROUP",
    "formula": "ORA_FORMULA_COLUMN",
    "summary": "ORA_SUMMARY_COLUMN",
    "placeholder": "ORA_PLACEHOLDER_COLUMN",
    "link": "ORA_DATA_LINK",
    "userParameter": "ORA_USER_PARAMETER",
    "systemParameter": "ORA_SYSTEM_PARAMETER",
    "parameter": "ORA_PARAMETER",
    "listOfValues": "ORA_LIST_OF_VALUES",
    "function": "ORA_PROGRAM_UNIT",
    "procedure": "ORA_PROGRAM_UNIT",
    "packageSpec": "ORA_PROGRAM_UNIT",
    "packageBody": "ORA_PROGRAM_UNIT",
    "attachedLibrary": "ORA_ATTACHED_LIBRARY",
    "library": "ORA_ATTACHED_LIBRARY",
    "trigger": "ORA_REPORT_TRIGGER",
    "validationTrigger": "ORA_VALIDATION_TRIGGER",
    "formatTrigger": "ORA_FORMAT_TRIGGER",
    "beforeReportTrigger": "ORA_REPORT_TRIGGER",
    "afterReportTrigger": "ORA_REPORT_TRIGGER",
    "beforeParameterFormTrigger": "ORA_REPORT_TRIGGER",
    "afterParameterFormTrigger": "ORA_REPORT_TRIGGER",
    "betweenPagesTrigger": "ORA_BETWEEN_PAGES_TRIGGER",
    "frame": "ORA_FRAME",
    "repeatingFrame": "ORA_REPEATING_FRAME",
    "field": "ORA_FIELD",
    "boilerplate": "ORA_BOILERPLATE",
    "chart": "ORA_CHART",
    "image": "ORA_IMAGE",
    "anchor": "ORA_ANCHOR",
    "subreport": "ORA_SUBREPORT",
    "subReport": "ORA_SUBREPORT",
    "drillLink": "ORA_DRILL_LINK",
    "drillDown": "ORA_DRILL_LINK",
    "hyperlink": "ORA_DRILL_LINK",
    "dataItem": "ORA_DATA_ITEM",
    "crossProduct": "ORA_CROSS_PRODUCT",
    "paperLayout": "ORA_PAPER_LAYOUT",
    "webSource": "ORA_WEB_LAYOUT",
    "pageHeader": "ORA_PAGE_HEADER",
    "header": "ORA_PAGE_HEADER",
    "pageFooter": "ORA_PAGE_FOOTER",
    "footer": "ORA_PAGE_FOOTER",
    "pageBreak": "ORA_PAGE_BREAK",
    "newPage": "ORA_PAGE_BREAK",
    "distribution": "ORA_DISTRIBUTION",
    "bursting": "ORA_BURSTING",
    "parameterForm": "ORA_PARAMETER_FORM",
}
_FILE_REFERENCE_ATTRIBUTES = {
    "filename",
    "fileName",
    "path",
    "src",
    "sourceFile",
    "imageFile",
    "libraryFile",
    "attachedLibrary",
}


class XMLCensusError(ValueError):
    """A safe, content-free description of an XML census failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class XMLCensus:
    def __init__(self) -> None:
        self.features: Counter[str] = Counter()
        self.locations: dict[str, list[SourceLocation]] = {}
        self.findings: list[DiscoveryFinding] = []
        self.queries: list[QueryReference] = []
        self.dependencies: list[str] = []
        self.root: etree._Element | None = None


def _local_name(element: etree._Element) -> str:
    if isinstance(element, etree._Comment):
        return "comment"
    if isinstance(element, etree._ProcessingInstruction):
        return "processingInstruction"
    return str(etree.QName(element).localname)


def _location(tree: etree._ElementTree, element: etree._Element) -> SourceLocation:
    return SourceLocation(element_path=tree.getpath(element), line=element.sourceline)


def _add_feature(
    census: XMLCensus, code: str, tree: etree._ElementTree, element: etree._Element
) -> None:
    census.features[code] += 1
    census.locations.setdefault(code, []).append(_location(tree, element))


def _table_references(sql_text: str) -> list[str]:
    from sqlglot.errors import ParseError

    from ora2pbi.discovery.sql_parser import parse_oracle_sql, physical_tables

    tables: set[str] = set()
    try:
        statements = parse_oracle_sql(sql_text)
    except (ParseError, RecursionError):
        sanitized = _LEXICAL_PARAMETER.sub("SYNTHETIC_LEXICAL_TOKEN", sql_text)
        try:
            statements = parse_oracle_sql(sanitized)
        except (ParseError, RecursionError):
            return []
    for statement in statements:
        if statement is None:
            continue
        for table in physical_tables(statement):
            name = table.name
            schema = table.db
            catalog = table.catalog
            if not name:
                continue
            parts = [part for part in (catalog, schema, name) if part]
            tables.add(".".join(part.upper() for part in parts))
    return sorted(tables)


def bind_names(sql_text: str) -> list[str]:
    """Return the distinct upper-cased ``:name`` binds outside literals and comments."""
    masked = mask_sql_literals_and_comments(sql_text)
    return sorted({match.upper() for match in _BIND_PARAMETER.findall(masked)})


def _lexical_names(sql_text: str) -> list[str]:
    masked = mask_sql_literals_and_comments(sql_text)
    return sorted({match.upper() for match in _LEXICAL_PARAMETER.findall(masked)})


_BIND_COLUMN_TAGS = {"formula", "summary", "placeholder"}
_BIND_PARAMETER_TAGS = {"parameter", "userParameter", "systemParameter"}


def _bind_target_kinds(root: etree._Element) -> dict[str, list[str]]:
    """Map case-folded report column and parameter names to their declared kinds.

    Binds name data items, formula, summary and placeholder columns, or user and
    system parameters. The CRD declares the same objects when it resolves binds
    to trace IDs, so both treat a bind as a column reference only when its name
    identifies exactly one report column.
    """
    kinds: dict[str, list[str]] = {}
    for element in root.iter():
        tag = _local_name(element)
        if tag in _BIND_COLUMN_TAGS or (
            tag == "dataItem"
            and any(_local_name(ancestor) == "dataSource" for ancestor in element.iterancestors())
        ):
            kind = "column"
        elif tag in _BIND_PARAMETER_TAGS:
            kind = "parameter"
        else:
            continue
        name = (element.get("name") or "").strip().casefold()
        if name:
            kinds.setdefault(name, []).append(kind)
    return kinds


def _query_reference(
    tree: etree._ElementTree,
    element: etree._Element,
    name: str,
    sql_text: str,
    tables: list[str],
    bind_kinds: dict[str, list[str]],
) -> QueryReference:
    binds = bind_names(sql_text)
    column_binds = [bind for bind in binds if bind_kinds.get(bind.casefold()) == ["column"]]
    return QueryReference(
        name=name,
        element_path=tree.getpath(element),
        line=element.sourceline,
        table_references=tables,
        bind_parameters=[bind for bind in binds if bind not in column_binds],
        bind_column_references=column_binds,
        lexical_parameters=_lexical_names(sql_text),
    )


def _record_parse_uncertainty(
    census: XMLCensus,
    tree: etree._ElementTree,
    element: etree._Element,
    sql_text: str,
    tables: list[str],
) -> None:
    from sqlglot.errors import ParseError

    from ora2pbi.discovery.sql_parser import parse_oracle_sql

    if tables:
        return
    try:
        parsed = parse_oracle_sql(sql_text)
    except (ParseError, RecursionError):
        parsed = []
    if not parsed:
        census.findings.append(
            DiscoveryFinding(
                code="QUERY_PARSE_UNCERTAIN",
                severity="warning",
                message="Query table references could not be parsed locally",
                location=_location(tree, element),
            )
        )


_PROGRAM_UNIT_TAGS = {"function", "procedure", "packageSpec", "packageBody"}
SummaryClass = Literal["regular", "page_reset", "percent_of_total"]
_SUMMARY_CODES: dict[SummaryClass, str] = {
    "regular": "ORA_SUMMARY_REGULAR",
    "page_reset": "ORA_SUMMARY_PAGE_RESET",
    "percent_of_total": "ORA_SUMMARY_PERCENT_TOTAL",
}


def program_unit_text(element: etree._Element) -> str:
    text_source = next(
        (child for child in element.iter() if _local_name(child) == "textSource"),
        None,
    )
    return "".join(text_source.itertext()) if text_source is not None else ""


def program_unit_texts(root: etree._Element) -> dict[str, str]:
    """Map case-folded program-unit names to PL/SQL text, as the CRD resolves them."""
    return {
        (element.get("name") or _local_name(element).upper()).casefold(): program_unit_text(element)
        for element in root.iter()
        if _local_name(element) in _PROGRAM_UNIT_TAGS
    }


def formula_plsql(element: etree._Element, unit_texts: dict[str, str]) -> str:
    """Return inline formula PL/SQL, or the program unit named by ``source``."""
    inline = program_unit_text(element) or (element.text or "")
    if inline.strip():
        return inline
    unit_name = element.get("source") or element.get("name") or ""
    return unit_texts.get(unit_name.casefold(), "")


def summary_reset(element: etree._Element) -> str | None:
    # Oracle documents ``reset``; ``resetAt`` is an unverified alternative spelling.
    value = element.get("reset") or element.get("resetAt")
    return value.strip() if value is not None else None


def summary_classification(element: etree._Element) -> SummaryClass:
    # Only function="sum" is documented; the percent spelling is an assumption.
    if "percent" in (element.get("function") or "").casefold():
        return "percent_of_total"
    if (summary_reset(element) or "").casefold() == "page":
        return "page_reset"
    return "regular"


_DML = re.compile(r"\b(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|CREATE|ALTER|DROP)\b", re.I)
_FORMAT_SIMPLE_MARKER = re.compile(r"\bSRW\.SET_ATTR\b", re.I)
_SQL_OR_SIDE_EFFECT = re.compile(
    r"\b(?:SELECT|INSERT|UPDATE|DELETE|MERGE|COMMIT|ROLLBACK|"
    r"EXECUTE\s+IMMEDIATE|OPEN\s+\w+\s+FOR|LOOP|WHILE|FOR\s+\w+\s+IN)\b",
    re.I,
)


def _is_simple_format_trigger(text: str) -> bool:
    return bool(_FORMAT_SIMPLE_MARKER.search(text)) and not bool(
        _SQL_OR_SIDE_EFFECT.search(text)
        or re.search(r"\b(?:SRW\.DO_SQL|HOST\s*\(|SRW\.USER_EXIT)\b", text, re.I)
    )


def _scan_query(
    census: XMLCensus,
    tree: etree._ElementTree,
    element: etree._Element,
    number: int,
    bind_kinds: dict[str, list[str]],
) -> None:
    select = next(
        (node for node in element.iter() if _local_name(node) == "select"),
        None,
    )
    if select is None:
        return
    sql_text = "".join(select.itertext()).strip()
    if not sql_text:
        return
    tables = _table_references(sql_text)
    _record_parse_uncertainty(census, tree, select, sql_text, tables)
    reference = _query_reference(
        tree, element, element.get("name") or f"QUERY_{number:04d}", sql_text, tables, bind_kinds
    )
    census.queries.append(reference)
    if reference.lexical_parameters:
        census.findings.append(
            DiscoveryFinding(
                code="LEXICAL_PARAMETER_REQUIRES_REVIEW",
                severity="warning",
                message="Lexical SQL parameters require manual security and semantics review",
                location=_location(tree, select),
            )
        )
    for table in tables:
        if table not in census.dependencies:
            census.dependencies.append(table)


def _scan_lov_queries(
    census: XMLCensus, tree: etree._ElementTree, bind_kinds: dict[str, list[str]]
) -> None:
    for node in tree.iter():
        if _local_name(node) != "selectStatement":
            continue
        sql_text = "".join(node.itertext()).strip()
        if not sql_text:
            continue
        tables = _table_references(sql_text)
        _record_parse_uncertainty(census, tree, node, sql_text, tables)
        parameter = next(
            (ancestor for ancestor in node.iterancestors() if _local_name(ancestor) == "parameter"),
            None,
        )
        name = f"{parameter.get('name') if parameter is not None else 'PARAMETER'}_LOV"
        reference = _query_reference(tree, node, name, sql_text, tables, bind_kinds)
        census.queries.append(reference)
        census.features["ORA_LIST_OF_VALUES_QUERY"] += 1
        if reference.lexical_parameters:
            census.findings.append(
                DiscoveryFinding(
                    code="LEXICAL_PARAMETER_REQUIRES_REVIEW",
                    severity="warning",
                    message="Lexical SQL parameters require manual security and semantics review",
                    location=_location(tree, node),
                )
            )
        for table in tables:
            if table not in census.dependencies:
                census.dependencies.append(table)


def census_xml(path: Path, config: DiscoveryConfig) -> XMLCensus:
    """Parse one XML report without DTD loading, entity resolution or network access."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise XMLCensusError("XML_READ_ERROR", "Report XML could not be read") from exc
    if size > config.max_xml_bytes:
        raise XMLCensusError("XML_SIZE_LIMIT", "Report XML exceeds the configured size limit")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise XMLCensusError("XML_READ_ERROR", "Report XML could not be read") from exc
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
        recover=False,
        remove_comments=False,
    )
    try:
        root = etree.fromstring(data, parser=parser)
        tree = root.getroottree()
    except (etree.XMLSyntaxError, ValueError) as exc:
        raise XMLCensusError("XML_PARSE_ERROR", "Report XML is not well formed") from exc
    if tree.docinfo.doctype:
        raise XMLCensusError("XML_DTD_REJECTED", "Report XML DTD declarations are not accepted")
    if _local_name(root).casefold() != "report":
        raise XMLCensusError("XML_ROOT_UNSUPPORTED", "XML document root is not an Oracle report")

    census = XMLCensus()
    census.root = root
    unit_texts = program_unit_texts(root)
    bind_kinds = _bind_target_kinds(root)
    stack: list[tuple[etree._Element, int]] = [(root, 1)]
    while stack:
        element, depth = stack.pop()
        if depth > config.max_xml_depth:
            raise XMLCensusError("XML_DEPTH_LIMIT", "Report XML exceeds the configured depth limit")
        name = _local_name(element)
        if name not in _KNOWN_ELEMENTS:
            census.findings.append(
                DiscoveryFinding(
                    code="UNKNOWN_XML_ELEMENT",
                    severity="warning",
                    message=f"Unrecognised Oracle Reports XML element: {name}",
                    location=_location(tree, element),
                )
            )
        if name in _FEATURE_TAGS:
            _add_feature(census, _FEATURE_TAGS[name], tree, element)
        if name == "formula":
            # The CRD applies the same analyser to the same text and then resolves
            # bind references; the code records only syntactic subset membership.
            formula_code = (
                "ORA_FORMULA_SIMPLE"
                if analyse_formula(formula_plsql(element, unit_texts)).status == "auto"
                else "ORA_FORMULA_COMPLEX"
            )
            _add_feature(census, formula_code, tree, element)
        elif name == "summary":
            _add_feature(census, _SUMMARY_CODES[summary_classification(element)], tree, element)
        elif name == "systemParameter":
            parameter_text = " ".join([element.get("name", ""), *element.itertext()]).upper()
            if re.search(r"\b(?:DESTYPE|DESFORMAT|COPIES|ORIENTATION)\b", parameter_text):
                _add_feature(census, "ORA_PRINT_DESTINATION", tree, element)
        elif name in {"formatTrigger", "formatTriggerSource"}:
            trigger_source = "".join(element.itertext())
            format_code = (
                "ORA_FORMAT_TRIGGER_SIMPLE"
                if _is_simple_format_trigger(trigger_source)
                else "ORA_FORMAT_TRIGGER_COMPLEX"
            )
            _add_feature(census, format_code, tree, element)
        elif name == "repeatingFrame":
            direction = " ".join(
                value for key, value in element.attrib.items() if "direction" in key.casefold()
            )
            if "across" in direction.casefold():
                _add_feature(census, "ORA_ACROSS_PRINT_DIRECTION", tree, element)
        elif name == "select":
            # Queries are counted at their dataSource to avoid counting the
            # nested list-of-values select statement as a report query.
            pass
        if name == "dataSource":
            _scan_query(census, tree, element, len(census.queries) + 1, bind_kinds)
        if name in {"attachedLibrary", "library"}:
            reference = element.get("name") or element.get("fileName")
            if reference and reference not in census.dependencies:
                census.dependencies.append(reference)
        for attribute, value in element.attrib.items():
            attribute_name = etree.QName(attribute).localname
            normalized = attribute_name.casefold()
            if normalized.endswith("trigger") and value:
                if "betweenpages" in normalized:
                    code = "ORA_BETWEEN_PAGES_TRIGGER"
                elif "format" in normalized:
                    code = "ORA_FORMAT_TRIGGER"
                elif "validation" in normalized:
                    code = "ORA_VALIDATION_TRIGGER"
                else:
                    code = "ORA_REPORT_TRIGGER"
                _add_feature(census, code, tree, element)
            if normalized in _FILE_REFERENCE_ATTRIBUTES and value:
                reference = value.strip()
                if reference and reference not in census.dependencies:
                    census.dependencies.append(reference)
        if name == "textSource":
            source = "".join(element.itertext()).upper()
            for marker, code in (
                ("SRW.USER_EXIT", "ORA_SRW_USER_EXIT"),
                ("SRW.DO_SQL", "ORA_SRW_DO_SQL"),
                ("SRW.RUN_REPORT", "ORA_SRW_RUN_REPORT"),
            ):
                if marker in source:
                    _add_feature(census, code, tree, element)
                    if marker == "SRW.DO_SQL" and _DML.search(source):
                        _add_feature(census, "ORA_SRW_DO_SQL_DML", tree, element)
                    census.findings.append(
                        DiscoveryFinding(
                            code=f"{code}_REQUIRES_REDESIGN",
                            severity="warning",
                            message=f"{marker} requires manual redesign",
                            location=_location(tree, element),
                        )
                    )
            if re.search(r"(?:SRW\.)?\bHOST\s*\(", source):
                _add_feature(census, "ORA_HOST_CALL", tree, element)
            if "IMPORT " in source or re.search(r"\bJAVA(?:CLASS|IMPORT)\b", source):
                _add_feature(census, "ORA_JAVA_IMPORT", tree, element)
            for marker in ("SRW.SET_HYPERLINK", "SRW.SET_LINKTAG"):
                if marker in source:
                    _add_feature(census, "ORA_DRILL_LINK", tree, element)
        normalized_name = name.casefold()
        if normalized_name in {"ole", "oleobject", "ole2object", "oleobjectitem"}:
            _add_feature(census, "ORA_OLE_OBJECT", tree, element)
        if normalized_name in {"javaimport", "javaclass"}:
            _add_feature(census, "ORA_JAVA_IMPORT", tree, element)
        if any("java" in etree.QName(key).localname.casefold() for key in element.attrib):
            _add_feature(census, "ORA_JAVA_IMPORT", tree, element)
        stack.extend((child, depth + 1) for child in reversed(element))

    _scan_lov_queries(census, tree, bind_kinds)
    element_names = {_local_name(node).casefold() for node in tree.iter()}
    # Reports 12c exports keep the paper layout as <layout><section> and always
    # include a default <webSource>, so only a report without either paper
    # layout form is web-only.
    has_paper_layout = "paperlayout" in element_names or any(
        _local_name(child) == "section"
        for node in tree.iter()
        if _local_name(node) == "layout"
        for child in node
    )
    if "websource" in element_names and not has_paper_layout:
        _add_feature(census, "ORA_WEB_LAYOUT_ONLY", tree, root)
    for code, binds_by_query in (
        ("ORA_BIND_PARAMETER", [query.bind_parameters for query in census.queries]),
        ("ORA_BIND_COLUMN_REFERENCE", [query.bind_column_references for query in census.queries]),
    ):
        # One location per bind, so each CRD feature traces to the query holding it.
        bind_locations = [
            SourceLocation(element_path=query.element_path, line=query.line)
            for query, binds in zip(census.queries, binds_by_query, strict=True)
            for _ in binds
        ]
        if bind_locations:
            census.features[code] = len(bind_locations)
            census.locations[code] = bind_locations
    lexical_count = sum(len(query.lexical_parameters) for query in census.queries)
    if lexical_count:
        census.features["ORA_LEXICAL_PARAMETER"] = lexical_count
        census.locations["ORA_LEXICAL_PARAMETER"] = [
            SourceLocation(element_path=query.element_path, line=query.line)
            for query in census.queries
            if query.lexical_parameters
        ]

    return census


def features_from_census(census: XMLCensus) -> list[FeatureCount]:
    return [
        FeatureCount(code=code, count=count, locations=census.locations.get(code, []))
        for code, count in sorted(census.features.items())
        if count > 0
    ]
