"""Static L0 and L1 checks for generated Power BI paginated reports.

L0 proves the RDL is well formed, uses the 2016/01 namespace, and that every
name reference resolves. Microsoft's XSD is applied as a separate L0 check when
a local copy is available. L1 checks the Power BI service rules that can be
verified without publishing, and trace completeness. Neither level runs a
query or renders the report, so neither validates behaviour.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from lxml import etree

from ora2pbi.crd.models import CommonReportDefinition
from ora2pbi.generators.rdl import RDL_NAMESPACE, TraceEntry, component_trace_ids

DEFAULT_SCHEMA_PATH = Path(".ora2pbi") / "rdl" / "ReportDefinition-2016-01.xsd"
MAX_RDL_BYTES = 20 * 1024 * 1024
MAX_DATA_SOURCES = 250

Level = Literal["L0", "L0_XSD", "L1"]
Severity = Literal["error", "warning", "info"]
LevelStatus = Literal["pass", "pass_with_warnings", "fail", "not_run"]

# Fonts in the Introduction list of the Windows 11 font list. The Power BI
# service supports only these when it exports a paginated report to PDF.
SERVICE_PDF_FONTS = frozenset(
    name.casefold()
    for name in (
        "Arial",
        "Arial Black",
        "Bahnschrift",
        "Calibri",
        "Cambria",
        "Cambria Math",
        "Candara",
        "Cascadia Code",
        "Cascadia Mono",
        "Comic Sans MS",
        "Consolas",
        "Constantia",
        "Corbel",
        "Courier New",
        "Ebrima",
        "Franklin Gothic Medium",
        "Gabriola",
        "Gadugi",
        "Georgia",
        "HoloLens MDL2 Assets",
        "Impact",
        "Ink Free",
        "Javanese Text",
        "Leelawadee UI",
        "Lucida Console",
        "Lucida Sans Unicode",
        "MS Gothic",
        "MV Boli",
        "Malgun Gothic",
        "Marlett",
        "Microsoft Himalaya",
        "Microsoft JhengHei",
        "Microsoft New Tai Lue",
        "Microsoft PhagsPa",
        "Microsoft Sans Serif",
        "Microsoft Tai Le",
        "Microsoft YaHei",
        "Microsoft Yi Baiti",
        "MingLiU-ExtB",
        "Mongolian Baiti",
        "Myanmar Text",
        "Nirmala UI",
        "Palatino Linotype",
        "Segoe Fluent Icons",
        "Segoe MDL2 Assets",
        "Segoe Print",
        "Segoe Script",
        "Segoe UI",
        "Segoe UI Emoji",
        "Segoe UI Historic",
        "Segoe UI Symbol",
        "Segoe UI Variable",
        "SimSun",
        "Sitka",
        "Sylfaen",
        "Symbol",
        "Tahoma",
        "Times New Roman",
        "Trebuchet MS",
        "Verdana",
        "Webdings",
        "Wingdings",
        "Yu Gothic",
    )
)
_GLOBALS = frozenset(
    {
        "ExecutionTime",
        "PageName",
        "PageNumber",
        "OverallPageNumber",
        "OverallTotalPages",
        "RenderFormat",
        "ReportFolder",
        "ReportName",
        "ReportServerUrl",
        "TotalPages",
    }
)
_AGGREGATES = frozenset(
    {
        "aggregate",
        "avg",
        "count",
        "countdistinct",
        "countrows",
        "first",
        "last",
        "max",
        "min",
        "previous",
        "rownumber",
        "runningvalue",
        "stdev",
        "stdevp",
        "sum",
        "union",
        "var",
        "varp",
    }
)
_REPORT_ITEMS = frozenset(
    {
        "Chart",
        "CustomReportItem",
        "GaugePanel",
        "Image",
        "Line",
        "Map",
        "Rectangle",
        "Subreport",
        "Tablix",
        "Textbox",
    }
)
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_CALL = re.compile(r"\b([A-Za-z]+)\s*\(")
_REFERENCE = re.compile(r"\b(Fields|Parameters|Globals|ReportItems)!([A-Za-z_][A-Za-z0-9_]*)")
_SIZE = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*(in|cm|mm|pt|pc)\s*$")
_SIZE_FACTORS = {"in": 1.0, "cm": 1 / 2.54, "mm": 1 / 25.4, "pt": 1 / 72, "pc": 1 / 6}


@dataclass(frozen=True)
class RdlCheck:
    level: Level
    code: str
    severity: Severity
    message: str


@dataclass
class RdlCheckResult:
    checks: list[RdlCheck] = field(default_factory=list)
    levels: dict[str, LevelStatus] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(status != "fail" for status in self.levels.values())


@dataclass
class _Call:
    start: int
    end: int
    scope: str | None


def resolve_schema_path(repository_root: Path) -> Path | None:
    """Return the RDL XSD cached in the repository's tool folder, if it is present."""
    candidate = repository_root / DEFAULT_SCHEMA_PATH
    return candidate if candidate.is_file() else None


def load_schema(path: Path) -> etree.XMLSchema:
    """Compile a local RDL XSD without network access; raise ValueError if it is unusable."""
    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
    )
    try:
        return etree.XMLSchema(etree.parse(str(path), parser=parser))
    except (OSError, etree.XMLSyntaxError, etree.XMLSchemaParseError) as exc:
        raise ValueError("The RDL schema could not be read or compiled") from exc


def _local(element: etree._Element) -> str:
    return etree.QName(element).localname if isinstance(element.tag, str) else ""


def _children(element: etree._Element, name: str) -> list[etree._Element]:
    return [child for child in element if _local(child) == name]


def _child(element: etree._Element, name: str) -> etree._Element | None:
    return next(iter(_children(element, name)), None)


def _grandchildren(element: etree._Element, middle: str, name: str) -> list[etree._Element]:
    container = _child(element, middle)
    return _children(container, name) if container is not None else []


def _descendants(element: etree._Element, name: str) -> list[etree._Element]:
    return [item for item in element.iter(f"{{{RDL_NAMESPACE}}}{name}")]


def _text(element: etree._Element | None) -> str:
    return (element.text or "").strip() if element is not None else ""


def _inches(value: str) -> float | None:
    match = _SIZE.match(value)
    return float(match.group(1)) * _SIZE_FACTORS[match.group(2)] if match else None


# Visual Basic treats curly and full-width quotation marks as string delimiters too.
_VB_QUOTES = '"\u201c\u201d\uff02'


def _mask_strings(expression: str) -> tuple[str, list[tuple[int, int, str]]]:
    """Blank VB string literals, returning their spans and decoded contents."""
    masked: list[str] = []
    literals: list[tuple[int, int, str]] = []
    index = 0
    while index < len(expression):
        if expression[index] not in _VB_QUOTES:
            masked.append(expression[index])
            index += 1
            continue
        end = index + 1
        content: list[str] = []
        while end < len(expression):
            if expression[end] in _VB_QUOTES:
                if end + 1 < len(expression) and expression[end + 1] in _VB_QUOTES:
                    content.append('"')
                    end += 2
                    continue
                break
            content.append(expression[end])
            end += 1
        end = min(end + 1, len(expression))
        literals.append((index, end, "".join(content)))
        masked.append(" " * (end - index))
        index = end
    return "".join(masked), literals


def _aggregate_calls(masked: str, literals: list[tuple[int, int, str]]) -> list[_Call] | None:
    """Return aggregate calls and their literal scopes; None when parentheses do not balance."""
    if masked.count("(") != masked.count(")"):
        return None
    calls: list[_Call] = []
    for match in _CALL.finditer(masked):
        if match.group(1).casefold() not in _AGGREGATES:
            continue
        if match.start() > 0 and masked[match.start() - 1] in ".!":
            continue
        opening = match.end() - 1
        depth = 0
        commas: list[int] = []
        closing: int | None = None
        for position in range(opening, len(masked)):
            character = masked[position]
            if character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
                if depth == 0:
                    closing = position
                    break
            elif character == "," and depth == 1:
                commas.append(position)
        if closing is None:
            return None
        start = commas[-1] + 1 if commas else opening + 1
        scope: str | None = None
        for literal_start, literal_end, content in literals:
            if (
                literal_start >= start
                and literal_end <= closing
                and not masked[start:literal_start].strip()
                and not masked[literal_end:closing].strip()
            ):
                scope = content
        if not commas and match.group(1).casefold() not in {"countrows", "rownumber"}:
            scope = None
        calls.append(_Call(match.start(), closing + 1, scope))
    return calls


class _Checker:
    def __init__(self, root: etree._Element) -> None:
        self.root = root
        self.checks: list[RdlCheck] = []
        self.sources = [item.get("Name", "") for item in _descendants(root, "DataSource")]
        self.datasets: dict[str, set[str]] = {}
        for dataset in _descendants(root, "DataSet"):
            fields = {item.get("Name", "") for item in _descendants(dataset, "Field")}
            self.datasets[dataset.get("Name", "")] = fields
        self.parameters = {item.get("Name", "") for item in _descendants(root, "ReportParameter")}
        self.textboxes = {item.get("Name", "") for item in _descendants(root, "Textbox")}
        self.regions = {
            item.get("Name", "")
            for item in root.iter()
            if _local(item) in {"Tablix", "Chart", "GaugePanel", "Map", "CustomReportItem"}
        }
        self.cell_scopes: dict[etree._Element, set[str]] = {}
        self.member_scopes: dict[etree._Element, set[str]] = {}

    def add(self, level: Level, code: str, severity: Severity, message: str) -> None:
        check = RdlCheck(level, code, severity, message)
        if check not in self.checks:
            self.checks.append(check)

    def names(self) -> None:
        groups = [item.get("Name", "") for item in _descendants(self.root, "Group")]
        items = [item.get("Name", "") for item in self.root.iter() if _local(item) in _REPORT_ITEMS]
        datasets = list(self.datasets)
        collections: list[tuple[str, list[str]]] = [
            ("data source", self.sources),
            ("dataset, report item and group", datasets + items + groups),
            (
                "report parameter",
                [item.get("Name", "") for item in _descendants(self.root, "ReportParameter")],
            ),
        ]
        for dataset in _descendants(self.root, "DataSet"):
            collections.append(
                ("field", [item.get("Name", "") for item in _descendants(dataset, "Field")])
            )
        for label, names in collections:
            seen: set[str] = set()
            for name in names:
                if not _NAME.fullmatch(name):
                    self.add(
                        "L0",
                        "RDL_INVALID_NAME",
                        "error",
                        f"A {label} name is not a valid identifier",
                    )
                if name.casefold() in seen:
                    self.add("L0", "RDL_DUPLICATE_NAME", "error", f"A {label} name is not unique")
                seen.add(name.casefold())

    def references(self) -> None:
        for name in _descendants(self.root, "DataSourceName"):
            if _text(name) not in self.sources:
                self.add(
                    "L0",
                    "RDL_UNKNOWN_DATA_SOURCE",
                    "error",
                    "A dataset query names a data source that does not exist",
                )
        for name in _descendants(self.root, "DataSetName"):
            if _text(name) not in self.datasets:
                self.add(
                    "L0",
                    "RDL_UNKNOWN_DATASET",
                    "error",
                    "A reference names a dataset that does not exist",
                )
        for reference in _descendants(self.root, "DataSetReference"):
            fields = self.datasets.get(_text(_child(reference, "DataSetName")), set())
            for key in ("ValueField", "LabelField"):
                element = _child(reference, key)
                if element is not None and _text(element) not in fields:
                    self.add(
                        "L0",
                        "RDL_UNKNOWN_FIELD",
                        "error",
                        "A parameter's available values name a field that is not in its dataset",
                    )

    def tablix(self) -> None:
        for tablix in _descendants(self.root, "Tablix"):
            body = _child(tablix, "TablixBody")
            column_hierarchy = _child(tablix, "TablixColumnHierarchy")
            row_hierarchy = _child(tablix, "TablixRowHierarchy")
            if body is None or column_hierarchy is None or row_hierarchy is None:
                self.add(
                    "L0", "RDL_TABLIX_INCOMPLETE", "error", "A table lacks its body or hierarchies"
                )
                continue
            columns = _grandchildren(body, "TablixColumns", "TablixColumn")
            rows = _grandchildren(body, "TablixRows", "TablixRow")
            column_paths = self._leaf_paths(column_hierarchy)
            row_paths = self._leaf_paths(row_hierarchy)
            if len(column_paths) != len(columns):
                self.add(
                    "L0",
                    "RDL_TABLIX_COLUMN_MISMATCH",
                    "error",
                    "A table's column hierarchy and column definitions differ in number",
                )
            if len(row_paths) != len(rows):
                self.add(
                    "L0",
                    "RDL_TABLIX_ROW_MISMATCH",
                    "error",
                    "A table's row hierarchy and rows differ in number",
                )
            for members in _descendants(row_hierarchy, "TablixMembers"):
                self._repeats(members)
            for row_index, row in enumerate(rows):
                cells = _grandchildren(row, "TablixCells", "TablixCell")
                position = 0
                for cell in cells:
                    span_text = _text(_child(cell, "ColSpan")) or "1"
                    span = int(span_text) if span_text.isdigit() else 1
                    scopes: set[str] = set()
                    if row_index < len(row_paths):
                        scopes.update(row_paths[row_index])
                    for column in range(position, position + span):
                        if column < len(column_paths):
                            scopes.update(column_paths[column])
                    self.cell_scopes[cell] = scopes
                    position += span
                if position != len(columns):
                    self.add(
                        "L0",
                        "RDL_TABLIX_CELL_MISMATCH",
                        "error",
                        "A table row does not have one cell per column",
                    )

    def _repeats(self, members: etree._Element) -> None:
        """Rows kept with the group below them must all repeat on new pages, or none."""
        above: set[bool] = set()
        for member in _children(members, "TablixMember"):
            if _child(member, "Group") is None:
                if _text(_child(member, "KeepWithGroup")) == "After":
                    above.add(_text(_child(member, "RepeatOnNewPage")).casefold() == "true")
                continue
            if len(above) > 1:
                self.add(
                    "L0",
                    "RDL_REPEAT_ON_NEW_PAGE_MISMATCH",
                    "error",
                    "Heading rows above one group have different RepeatOnNewPage values",
                )
            above = set()

    def _leaf_paths(self, hierarchy: etree._Element) -> list[list[str]]:
        paths: list[list[str]] = []

        def walk(members: etree._Element | None, path: list[str]) -> None:
            if members is None:
                return
            for member in _children(members, "TablixMember"):
                group = _child(member, "Group")
                current = [*path, group.get("Name", "")] if group is not None else path
                self.member_scopes[member] = set(current)
                children = _child(member, "TablixMembers")
                if children is not None:
                    walk(children, current)
                else:
                    paths.append(current)

        walk(_child(hierarchy, "TablixMembers"), [])
        return paths

    def expressions(self) -> None:
        for element in self.root.iter():
            text = element.text if isinstance(element.tag, str) else None
            if not text or not text.lstrip().startswith("="):
                continue
            self.expression(element, text)

    def _context(self, element: etree._Element) -> tuple[str | None, set[str]]:
        """Return the dataset that Fields! resolves to and the valid aggregate scopes."""
        scopes = set(self.datasets)
        cell: etree._Element | None = None
        member: etree._Element | None = None
        for ancestor in element.iterancestors():
            name = _local(ancestor)
            if name == "TablixCell" and cell is None:
                cell = ancestor
            elif name == "TablixMember" and member is None and cell is None:
                member = ancestor
            elif name in self.regions_tags():
                region = ancestor.get("Name", "")
                dataset = _text(_child(ancestor, "DataSetName")) or None
                scopes.add(region)
                if cell is not None:
                    scopes |= self.cell_scopes.get(cell, set())
                elif member is not None:
                    scopes |= self.member_scopes.get(member, set())
                return dataset, scopes
            elif name == "DataSet":
                return ancestor.get("Name", ""), scopes
            elif name == "Query":
                return None, scopes
        return None, scopes

    @staticmethod
    def regions_tags() -> set[str]:
        return {"Tablix", "Chart", "GaugePanel", "Map", "CustomReportItem"}

    def expression(self, element: etree._Element, text: str) -> None:
        masked, literals = _mask_strings(text)
        calls = _aggregate_calls(masked, literals)
        if calls is None:
            self.add(
                "L0",
                "RDL_EXPRESSION_UNBALANCED",
                "error",
                "An expression's parentheses do not balance",
            )
            return
        dataset, scopes = self._context(element)
        for call in calls:
            if call.scope is not None and call.scope not in scopes:
                self.add(
                    "L0",
                    "RDL_AGGREGATE_SCOPE_INVALID",
                    "error",
                    "An aggregate names a scope that is not a containing group, a containing "
                    "data region or a dataset",
                )
        for match in _REFERENCE.finditer(masked):
            collection, name = match.group(1), match.group(2)
            if collection == "Parameters" and name not in self.parameters:
                self.add(
                    "L0",
                    "RDL_UNKNOWN_PARAMETER",
                    "error",
                    "An expression names an unknown parameter",
                )
            elif collection == "Globals" and name not in _GLOBALS:
                self.add(
                    "L0",
                    "RDL_UNKNOWN_GLOBAL",
                    "error",
                    "An expression names an unknown global value",
                )
            elif collection == "ReportItems" and name not in self.textboxes:
                self.add(
                    "L0",
                    "RDL_UNKNOWN_REPORT_ITEM",
                    "error",
                    "An expression names an unknown text box",
                )
            elif collection == "Fields":
                enclosing = [
                    call
                    for call in calls
                    if call.start <= match.start() < call.end and call.scope is not None
                ]
                target = dataset
                if enclosing:
                    innermost = max(enclosing, key=lambda call: call.start)
                    if innermost.scope in self.datasets:
                        target = innermost.scope
                if target is None:
                    self.add(
                        "L0",
                        "RDL_FIELD_OUTSIDE_DATA_REGION",
                        "error",
                        "A field is referenced outside a data region without a dataset scope",
                    )
                elif name not in self.datasets.get(target, set()):
                    self.add(
                        "L0",
                        "RDL_UNKNOWN_FIELD",
                        "error",
                        "An expression names a field that is not in its dataset",
                    )

    def service_rules(self, size: int) -> None:
        if size > MAX_RDL_BYTES:
            self.add(
                "L1", "PBI_RDL_TOO_LARGE", "error", "The report exceeds the 20 MB upload limit"
            )
        if len(self.sources) > MAX_DATA_SOURCES:
            self.add(
                "L1",
                "PBI_TOO_MANY_DATA_SOURCES",
                "error",
                "The report has more than 250 data sources",
            )
        unsupported = {
            "DataSourceReference": (
                "PBI_SHARED_DATA_SOURCE",
                "Shared data sources are not supported",
            ),
            "SharedDataSet": ("PBI_SHARED_DATASET", "Shared datasets are not supported"),
            "SharedDataSetReference": ("PBI_SHARED_DATASET", "Shared datasets are not supported"),
            "CodeModules": ("PBI_CUSTOM_ASSEMBLY", "Custom assemblies are not supported"),
            "Classes": ("PBI_CUSTOM_ASSEMBLY", "Custom assemblies are not supported"),
        }
        for tag, (code, message) in unsupported.items():
            if _descendants(self.root, tag):
                self.add("L1", code, "error", f"{message} in the Power BI service")
        for image in _descendants(self.root, "Image"):
            if _text(_child(image, "Source")).casefold() == "external":
                self.add(
                    "L1",
                    "PBI_EXTERNAL_IMAGE",
                    "warning",
                    "External images must be public and unauthenticated in the Power BI service",
                )
            if "svg" in _text(_child(image, "MIMEType")).casefold():
                self.add("L1", "PBI_SVG_IMAGE", "error", "SVG images are not supported")
        if _descendants(self.root, "Subreport"):
            self.add(
                "L1",
                "PBI_SUBREPORT_WORKSPACE",
                "warning",
                "Subreports must be published to the same workspace as the main report",
            )
        for font in _descendants(self.root, "FontFamily"):
            family = _text(font)
            if family and not family.startswith("=") and family.casefold() not in SERVICE_PDF_FONTS:
                self.add(
                    "L1",
                    "PBI_FONT_NOT_SUPPORTED",
                    "warning",
                    "A font is not in the list the Power BI service supports for PDF export",
                )

    def overlaps(self) -> None:
        """Flag page-section items beyond the printable width and overlapping body items."""

        def box(item: etree._Element) -> tuple[float, float, float, float] | None:
            keys = ("Left", "Top", "Width", "Height")
            values = [_inches(_text(_child(item, key)) or "0in") for key in keys]
            if any(value is None for value in values):
                return None
            left, top, width, height = (float(value or 0.0) for value in values)
            return left, top, width, height

        for section in _descendants(self.root, "ReportSection"):
            width = _inches(_text(_child(section, "Width")))
            page = _child(section, "Page")
            for kind in ("PageHeader", "PageFooter"):
                part = _child(page, kind) if page is not None else None
                items = _child(part, "ReportItems") if part is not None else None
                for item in items if items is not None and width is not None else []:
                    bounds = box(item)
                    if bounds is not None and bounds[0] + bounds[2] > (width or 0) + 1e-6:
                        self.add(
                            "L1",
                            "PBI_PAGE_ITEM_OUTSIDE_WIDTH",
                            "warning",
                            "A page header or footer item extends beyond the body width and "
                            "can be clipped",
                        )
            body = _child(section, "Body")
            items = _child(body, "ReportItems") if body is not None else None
            boxes = [b for b in (box(item) for item in (items if items is not None else [])) if b]
            for index, first in enumerate(boxes):
                for second in boxes[index + 1 :]:
                    if (
                        first[0] < second[0] + second[2] - 1e-6
                        and second[0] < first[0] + first[2] - 1e-6
                        and first[1] < second[1] + second[3] - 1e-6
                        and second[1] < first[1] + first[3] - 1e-6
                    ):
                        self.add(
                            "L1",
                            "PBI_ITEMS_OVERLAP",
                            "warning",
                            "Two report items in the body overlap; check the rendered layout",
                        )

    def widths(self) -> None:
        for section in _descendants(self.root, "ReportSection"):
            body_width = _inches(_text(_child(section, "Width")))
            page = _child(section, "Page")
            if body_width is None or page is None:
                continue
            page_width = _inches(_text(_child(page, "PageWidth")) or "8.5in")
            left = _inches(_text(_child(page, "LeftMargin")) or "0in")
            right = _inches(_text(_child(page, "RightMargin")) or "0in")
            if None not in (page_width, left, right):
                assert page_width is not None and left is not None and right is not None
                if body_width > page_width - left - right + 1e-6:
                    self.add(
                        "L1",
                        "PBI_BODY_WIDER_THAN_PAGE",
                        "warning",
                        "The body is wider than the page less its margins; PDF output adds pages",
                    )
            body = _child(section, "Body")
            items = _child(body, "ReportItems") if body is not None else None
            for item in items if items is not None else []:
                item_left = _inches(_text(_child(item, "Left")) or "0in")
                item_width = _inches(_text(_child(item, "Width")))
                if item_left is not None and item_width is not None:
                    if item_left + item_width > body_width + 1e-6:
                        self.add(
                            "L1",
                            "PBI_ITEM_WIDER_THAN_BODY",
                            "warning",
                            "A report item extends beyond the body width",
                        )


def _parse(rdl: bytes) -> etree._Element:
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
        recover=False,
    )
    root = etree.fromstring(rdl, parser=parser)
    if root.getroottree().docinfo.doctype:
        raise ValueError("DTD declarations are not accepted")
    return root


def _status(checks: Iterable[RdlCheck], level: Level) -> LevelStatus:
    severities = {check.severity for check in checks if check.level == level}
    if "error" in severities:
        return "fail"
    return "pass_with_warnings" if "warning" in severities else "pass"


def check_rdl(
    rdl: bytes,
    crd: CommonReportDefinition | None = None,
    trace: Iterable[TraceEntry] = (),
    schema: etree.XMLSchema | None = None,
) -> RdlCheckResult:
    """Run L0, the optional XSD check and L1 on one generated report."""
    try:
        root = _parse(rdl)
    except (etree.XMLSyntaxError, ValueError):
        return RdlCheckResult(
            checks=[
                RdlCheck("L0", "RDL_NOT_WELL_FORMED", "error", "The report is not well formed")
            ],
            levels={"L0": "fail", "L0_XSD": "not_run", "L1": "not_run"},
        )
    checker = _Checker(root)
    if root.tag != f"{{{RDL_NAMESPACE}}}Report":
        checker.add(
            "L0",
            "RDL_NAMESPACE_UNEXPECTED",
            "error",
            "The report root is not a 2016/01 report definition",
        )
    checker.names()
    checker.references()
    checker.tablix()
    checker.expressions()
    xsd_status: LevelStatus = "not_run"
    if schema is not None:
        if schema.validate(root):
            xsd_status = "pass"
        else:
            xsd_status = "fail"
            for error in list(schema.error_log)[:20]:
                checker.add(
                    "L0_XSD",
                    "RDL_SCHEMA_INVALID",
                    "error",
                    f"The report does not conform to the RDL schema at line {error.line}",
                )
    checker.service_rules(len(rdl))
    checker.widths()
    checker.overlaps()
    entries = list(trace)
    if crd is not None:
        missing = component_trace_ids(crd) - {entry.trace_id for entry in entries}
        if missing:
            checker.add(
                "L1",
                "TRACE_INCOMPLETE",
                "error",
                f"{len(missing)} source components have no trace entry",
            )
    unfinished = sum(entry.status != "auto" for entry in entries)
    if unfinished:
        checker.add(
            "L1",
            "COMPONENTS_NEED_MANUAL_WORK",
            "warning",
            f"{unfinished} components are manual or unsupported and are flagged in the trace",
        )
    levels: dict[str, LevelStatus] = {
        "L0": _status(checker.checks, "L0"),
        "L0_XSD": xsd_status,
        "L1": _status(checker.checks, "L1"),
    }
    return RdlCheckResult(checks=checker.checks, levels=levels)
