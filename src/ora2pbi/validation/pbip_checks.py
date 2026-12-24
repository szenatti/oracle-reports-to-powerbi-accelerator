"""Static L0 and L1 checks for generated Power BI projects (PBIP).

L0 checks that the project is complete and consistent without Power BI: the
required files exist, every JSON file parses and declares a Microsoft schema,
page and visual names match their folders, every field a visual uses exists in
the semantic model, every DAX reference resolves and every Power Query step
uses a parameter that is defined. ``L0_SCHEMA`` validates each JSON file
against Microsoft's published schema when the schemas have been downloaded
with ``scripts/setup/fetch_pbir_schemas.py``. L1 checks service rules that can
be verified without publishing, and trace completeness. No level opens the
project in Power BI Desktop, refreshes data or renders pages.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from ora2pbi.crd.models import CommonReportDefinition
from ora2pbi.generators.rdl import TraceEntry, component_trace_ids

Level = Literal["L0", "L0_SCHEMA", "L1"]
Severity = Literal["info", "warning", "error"]
LevelStatus = Literal["pass", "pass_with_warnings", "fail", "not_run"]

SCHEMA_PREFIX = "https://developer.microsoft.com/json-schemas/"
DEFAULT_SCHEMA_FOLDER = Path(".ora2pbi") / "pbir-schemas"
_JSON_SUFFIXES = (".json", ".pbir", ".pbism", ".pbip", ".platform")
_NAME = re.compile(r"^[\w-]+$")
_TABLE = re.compile(r"^table\s+('(?:[^']|'')+'|[^\s=]+)\s*$")
_COLUMN = re.compile(r"^\tcolumn\s+('(?:[^']|'')+'|[^\s=]+)(\s*=\s*(.*))?$")
_MEASURE = re.compile(r"^\tmeasure\s+('(?:[^']|'')+'|[^\s=]+)\s*=\s*(.*)$")
_PARTITION = re.compile(r"^\tpartition\s+")
_EXPRESSION = re.compile(r"^expression\s+('(?:[^']|'')+'|[^\s=]+)\s*=")
_DAX_COLUMN = re.compile(r"'((?:[^']|'')+)'\[((?:[^\]]|\]\])+)\]")
_LIT_CALL = re.compile(r"Lit\(([^()]+)\)")
_SECRETS = re.compile(r"(?i)(password|pwd)\s*=|user\s+id\s*=|accountkey=|sharedaccesssignature")
_MAX_VISUALS = 1000
_MAX_PAGES = 1000


@dataclass(frozen=True)
class PbipCheck:
    level: Level
    code: str
    severity: Severity
    message: str


@dataclass
class PbipCheckResult:
    checks: list[PbipCheck] = field(default_factory=list)
    levels: dict[str, LevelStatus] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(status != "fail" for status in self.levels.values())


def local_schema_path(folder: Path, url: str) -> Path:
    """Return where a published schema URL is stored in the local schema folder."""
    relative = url.split("#", 1)[0][len(SCHEMA_PREFIX) :]
    return folder.joinpath(*relative.split("/"))


def resolve_schema_folder(repository_root: Path) -> Path | None:
    """Return the downloaded schema folder, if it holds any schema."""
    folder = repository_root / DEFAULT_SCHEMA_FOLDER
    return folder if folder.is_dir() and any(folder.rglob("*.json")) else None


class JsonSchemaStore:
    """Validate JSON documents against locally stored Microsoft schemas, offline."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._validators: dict[str, Any] = {}

    def _contents(self, url: str) -> Any:
        path = local_schema_path(self.folder, url)
        return json.loads(path.read_text(encoding="utf-8"))

    def errors(self, document: Mapping[str, Any]) -> list[str] | None:
        """Return schema errors, or None when the declared schema is not available."""
        from jsonschema import validators
        from referencing import Registry, Resource
        from referencing.jsonschema import DRAFT7

        url = str(document.get("$schema", ""))
        if not url.startswith(SCHEMA_PREFIX):
            return None
        validator = self._validators.get(url)
        if validator is None:
            try:
                schema = self._contents(url)
            except (OSError, ValueError):
                return None

            def retrieve(uri: str) -> Resource[Any]:
                return Resource.from_contents(self._contents(uri), default_specification=DRAFT7)

            registry: Registry[Any] = Registry(retrieve=retrieve)  # type: ignore[call-arg]
            cls = validators.validator_for(schema)
            schema = {**schema, "$id": schema.get("$id", url)}
            validator = cls(schema, registry=registry)
            self._validators[url] = validator
        try:
            return [
                f"{'/'.join(str(part) for part in error.absolute_path) or '(root)'}: "
                f"{error.message[:200]}"
                for error in list(validator.iter_errors(document))[:10]
            ]
        except Exception as exc:  # a referenced schema could not be loaded
            return [f"the schema could not be resolved ({type(exc).__name__})"]


def _name(token: str) -> str:
    return token[1:-1].replace("''", "'") if token.startswith("'") else token


@dataclass
class _Model:
    tables: dict[str, set[str]] = field(default_factory=dict)
    expressions: set[str] = field(default_factory=set)
    dax: list[str] = field(default_factory=list)
    partitions: dict[str, str] = field(default_factory=dict)


class _Checker:
    def __init__(self, files: Mapping[str, bytes], project: str) -> None:
        self.files = files
        self.project = project
        self.checks: list[PbipCheck] = []
        self.documents: dict[str, dict[str, Any]] = {}

    def add(self, level: Level, code: str, severity: Severity, message: str) -> None:
        check = PbipCheck(level, code, severity, message)
        if check not in self.checks:
            self.checks.append(check)

    def text(self, path: str) -> str | None:
        data = self.files.get(path)
        if data is None:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            self.add("L0", "PBIP_FILE_NOT_UTF8", "error", f"{path} is not UTF-8 text")
            return None

    def json_files(self) -> None:
        for path in sorted(self.files):
            if not path.endswith(_JSON_SUFFIXES):
                continue
            text = self.text(path)
            if text is None:
                continue
            try:
                document = json.loads(text)
            except ValueError:
                self.add("L0", "PBIP_JSON_INVALID", "error", f"{path} is not valid JSON")
                continue
            if not isinstance(document, dict):
                self.add("L0", "PBIP_JSON_INVALID", "error", f"{path} is not a JSON object")
                continue
            self.documents[path] = document
            if not str(document.get("$schema", "")).startswith(SCHEMA_PREFIX):
                self.add(
                    "L0",
                    "PBIP_SCHEMA_NOT_DECLARED",
                    "error",
                    f"{path} does not declare a published Microsoft schema",
                )

    def required(self) -> None:
        model = f"{self.project}.SemanticModel"
        report = f"{self.project}.Report"
        for path in (
            f"{self.project}.pbip",
            f"{model}/definition.pbism",
            f"{model}/definition/database.tmdl",
            f"{model}/definition/model.tmdl",
            f"{report}/definition.pbir",
            f"{report}/definition/version.json",
            f"{report}/definition/report.json",
        ):
            if path not in self.files:
                self.add("L0", "PBIP_REQUIRED_FILE_MISSING", "error", f"{path} is missing")
        pbip = self.documents.get(f"{self.project}.pbip", {})
        for artifact in pbip.get("artifacts", []):
            target = str(artifact.get("report", {}).get("path", ""))
            if f"{target}/definition.pbir" not in self.files:
                self.add(
                    "L0", "PBIP_REFERENCE_BROKEN", "error", "The .pbip file names a missing report"
                )
        pbir = self.documents.get(f"{report}/definition.pbir", {})
        by_path = str(pbir.get("datasetReference", {}).get("byPath", {}).get("path", ""))
        target = f"{report}/{by_path}".replace(f"{report}/../", "")
        if not by_path or f"{target}/definition.pbism" not in self.files:
            self.add(
                "L0",
                "PBIP_REFERENCE_BROKEN",
                "error",
                "definition.pbir does not reference the project's semantic model",
            )

    def model(self) -> _Model:
        model = _Model()
        prefix = f"{self.project}.SemanticModel/definition/"
        for path in sorted(self.files):
            if not path.startswith(prefix) or not path.endswith(".tmdl"):
                continue
            text = self.text(path) or ""
            lines = text.split("\n")
            for number, line in enumerate(lines, 1):
                if line and line[0] == " ":
                    self.add(
                        "L0",
                        "TMDL_INDENTATION",
                        "error",
                        f"{path} line {number} is indented with spaces instead of tabs",
                    )
            if path.startswith(f"{prefix}tables/"):
                self._table(path, lines, model)
            for line in lines:
                match = _EXPRESSION.match(line)
                if match:
                    model.expressions.add(_name(match.group(1)))
        model_text = self.text(f"{prefix}model.tmdl") or ""
        for line in model_text.split("\n"):
            if line.startswith("ref table "):
                name = _name(line[len("ref table ") :].strip())
                if name not in model.tables:
                    self.add(
                        "L0",
                        "TMDL_REFERENCE_BROKEN",
                        "error",
                        "model.tmdl refers to a table that has no definition",
                    )
        return model

    def _table(self, path: str, lines: list[str], model: _Model) -> None:
        header = _TABLE.match(lines[0]) if lines else None
        if header is None:
            self.add("L0", "TMDL_STRUCTURE", "error", f"{path} does not start with a table")
            return
        table = _name(header.group(1))
        members: set[str] = set()
        partition = False
        source: list[str] = []
        in_source = False
        for line in lines[1:]:
            column = _COLUMN.match(line)
            measure = _MEASURE.match(line)
            if column:
                members.add(_name(column.group(1)))
                if column.group(3):
                    model.dax.append(column.group(3))
            elif measure:
                members.add(_name(measure.group(1)))
                model.dax.append(measure.group(2))
            elif _PARTITION.match(line):
                partition = True
            if line.strip() == "source =":
                in_source = True
            elif in_source:
                source.append(line)
        if not partition:
            self.add("L0", "TMDL_STRUCTURE", "error", f"Table {table} has no partition")
        if table in model.tables:
            self.add("L0", "TMDL_STRUCTURE", "error", f"Table {table} is defined twice")
        model.tables[table] = members
        model.partitions[table] = "\n".join(source)

    def references(self, model: _Model) -> None:
        for expression in model.dax:
            for table, member in _DAX_COLUMN.findall(expression):
                table_name = table.replace("''", "'")
                if member.replace("]]", "]") not in model.tables.get(table_name, set()):
                    self.add(
                        "L0",
                        "DAX_REFERENCE_UNRESOLVED",
                        "error",
                        "A DAX expression refers to a column that is not in the model",
                    )
        for table, source in model.partitions.items():
            if "Oracle.Database(" in source and "OracleServer" not in model.expressions:
                self.add(
                    "L0",
                    "M_PARAMETER_UNRESOLVED",
                    "error",
                    f"The partition of {table} uses an undefined server parameter",
                )
            for argument in _LIT_CALL.findall(source):
                name = argument.strip()
                if name.startswith('#"'):
                    name = name[2:-1].replace('""', '"')
                defined = name in model.expressions or re.search(
                    rf"(^|\s){re.escape(argument.strip())}\s*=", source, re.MULTILINE
                )
                if not defined:
                    self.add(
                        "L0",
                        "M_PARAMETER_UNRESOLVED",
                        "error",
                        f"The partition of {table} uses a parameter that is not defined",
                    )

    def report(self, model: _Model) -> int:
        root = f"{self.project}.Report/definition/pages/"
        pages = self.documents.get(f"{root}pages.json", {})
        page_folders = {
            path[len(root) :].split("/", 1)[0]
            for path in self.files
            if path.startswith(root) and path.endswith("/page.json")
        }
        if len(page_folders) > _MAX_PAGES:
            self.add("L1", "PBIR_TOO_MANY_PAGES", "error", "The report has over 1,000 pages")
        for name in pages.get("pageOrder", []):
            if name not in page_folders:
                self.add(
                    "L0", "PBIR_PAGE_MISSING", "error", "pages.json lists a page that is missing"
                )
        visuals = 0
        for path, document in sorted(self.documents.items()):
            if not path.startswith(root):
                continue
            parts = path[len(root) :].split("/")
            if parts[-1] == "page.json" and document.get("name") != parts[0]:
                self.add(
                    "L0", "PBIR_NAME_MISMATCH", "error", "A page name does not match its folder"
                )
            if parts[-1] != "visual.json":
                continue
            visuals += 1
            name = str(document.get("name", ""))
            if name != parts[-2] or not _NAME.match(name):
                self.add(
                    "L0",
                    "PBIR_NAME_MISMATCH",
                    "error",
                    "A visual name does not match its folder or is not a valid name",
                )
            query = document.get("visual", {}).get("query", {})
            fields = [
                projection.get("field", {})
                for state in query.get("queryState", {}).values()
                for projection in state.get("projections", [])
            ] + [item.get("field", {}) for item in query.get("sortDefinition", {}).get("sort", [])]
            for item in fields:
                for kind in ("Column", "Measure"):
                    target = item.get(kind)
                    if not isinstance(target, dict):
                        continue
                    table = target.get("Expression", {}).get("SourceRef", {}).get("Entity")
                    if target.get("Property") not in model.tables.get(str(table), set()):
                        self.add(
                            "L0",
                            "PBIR_FIELD_UNRESOLVED",
                            "error",
                            "A visual uses a field that is not in the semantic model",
                        )
        return visuals

    def service_rules(self) -> None:
        for path in sorted(self.files):
            text = self.text(path) or ""
            if _SECRETS.search(text):
                self.add(
                    "L1",
                    "PBIP_CREDENTIALS_PRESENT",
                    "error",
                    "A project file appears to contain credentials; connections must use the "
                    "gateway's stored credentials",
                )


def _status(checks: Iterable[PbipCheck], level: Level) -> LevelStatus:
    severities = {check.severity for check in checks if check.level == level}
    if "error" in severities:
        return "fail"
    return "pass_with_warnings" if "warning" in severities else "pass"


def check_pbip(
    files: Mapping[str, bytes],
    project: str,
    crd: CommonReportDefinition | None = None,
    trace: Iterable[TraceEntry] = (),
    schemas: JsonSchemaStore | None = None,
) -> PbipCheckResult:
    """Run L0, the optional schema check and L1 on one generated project."""
    checker = _Checker(files, project)
    checker.json_files()
    checker.required()
    model = checker.model()
    checker.references(model)
    visuals_per_page = checker.report(model)
    if visuals_per_page > _MAX_VISUALS:
        checker.add("L1", "PBIR_TOO_MANY_VISUALS", "error", "A page has over 1,000 visuals")
    schema_status: LevelStatus = "not_run"
    if schemas is not None:
        validated = False
        for path, document in sorted(checker.documents.items()):
            errors = schemas.errors(document)
            if errors is None:
                continue
            validated = True
            for error in errors:
                checker.add(
                    "L0_SCHEMA",
                    "PBIP_SCHEMA_INVALID",
                    "error",
                    f"{path} does not conform to its schema: {error}",
                )
        if validated:
            schema_status = _status(checker.checks, "L0_SCHEMA")
    checker.service_rules()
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
    return PbipCheckResult(
        checks=checker.checks,
        levels={
            "L0": _status(checker.checks, "L0"),
            "L0_SCHEMA": schema_status,
            "L1": _status(checker.checks, "L1"),
        },
    )
