"""Offline Oracle schema catalogue from DDL and selected ALL_* CSV exports."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlglot import exp
from sqlglot.errors import ParseError

from ora2pbi.discovery.models import CatalogueSummary, DiscoveryFinding
from ora2pbi.discovery.sql_parser import mask_sql_literals_and_comments, parse_oracle_sql

_MAX_CATALOGUE_FILE_BYTES = 64 * 1024 * 1024
_SQL_IDENTIFIER = r'"(?:[^"]|"")*"|[A-Za-z][A-Za-z0-9_$#]*'
_DDL_SYNONYM = re.compile(
    rf"""
    \s*(?:OR\s+REPLACE\s+)?
    (?P<public>PUBLIC\s+)?
    SYNONYM\s+
    (?:(?P<owner>{_SQL_IDENTIFIER})\s*\.\s*)?(?P<name>{_SQL_IDENTIFIER})
    \s+FOR\s+
    (?:(?P<target_owner>{_SQL_IDENTIFIER})\s*\.\s*)?(?P<target_name>{_SQL_IDENTIFIER})
    (?:\s*@\s*(?P<db_link>{_SQL_IDENTIFIER}))?
    \s*
    """,
    re.IGNORECASE | re.VERBOSE,
)

_CSV_COLUMNS = {
    "all_tables.csv": {"OWNER", "TABLE_NAME"},
    "all_views.csv": {"OWNER", "VIEW_NAME"},
    "all_tab_columns.csv": {
        "OWNER",
        "TABLE_NAME",
        "COLUMN_NAME",
        "DATA_TYPE",
        "NULLABLE",
        "DATA_LENGTH",
        "DATA_PRECISION",
        "DATA_SCALE",
        "COLUMN_ID",
    },
    "all_constraints.csv": {
        "OWNER",
        "CONSTRAINT_NAME",
        "CONSTRAINT_TYPE",
        "TABLE_NAME",
        "R_CONSTRAINT_NAME",
    },
    "all_cons_columns.csv": {
        "OWNER",
        "CONSTRAINT_NAME",
        "TABLE_NAME",
        "COLUMN_NAME",
        "POSITION",
    },
    "all_synonyms.csv": {
        "OWNER",
        "SYNONYM_NAME",
        "TABLE_OWNER",
        "TABLE_NAME",
        "DB_LINK",
    },
    "all_dependencies.csv": {
        "OWNER",
        "NAME",
        "TYPE",
        "REFERENCED_OWNER",
        "REFERENCED_NAME",
        "REFERENCED_TYPE",
    },
    "all_source.csv": {"OWNER", "NAME", "TYPE", "LINE", "TEXT"},
}


@dataclass
class CatalogObject:
    owner: str
    name: str
    kind: str
    columns: dict[str, dict[str, Any]] = field(default_factory=dict)
    keys: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class OfflineCatalogue:
    objects: dict[tuple[str, str], CatalogObject] = field(default_factory=dict)
    synonyms: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)
    package_specifications: set[tuple[str, str]] = field(default_factory=set)
    dependencies: set[tuple[str, str, str, str]] = field(default_factory=set)
    findings: list[DiscoveryFinding] = field(default_factory=list)

    def summary(self) -> CatalogueSummary:
        objects = list(self.objects.values())
        return CatalogueSummary(
            object_count=len(objects),
            table_count=sum(item.kind == "table" for item in objects),
            view_count=sum(item.kind == "view" for item in objects),
            column_count=sum(len(item.columns) for item in objects),
            synonym_count=len(self.synonyms),
            package_specification_count=len(self.package_specifications),
            dependency_count=len(self.dependencies),
        )

    def resolve(self, reference: str) -> str:
        parts = [part.strip('"`[]').upper() for part in reference.split(".")]
        if len(parts) >= 2:
            owner, name = parts[-2], parts[-1]
            key = (owner, name)
            if key in self.objects:
                return "found"
            synonym_target = self.synonyms.get(key)
            if synonym_target is not None:
                return "found" if synonym_target in self.objects else "missing"
            return "missing"
        name = parts[0]
        matches = [key for key in self.objects if key[1] == name]
        if len(matches) == 1:
            return "found"
        if len(matches) > 1:
            return "ambiguous"
        synonym_matches = [
            target
            for (owner, synonym), target in self.synonyms.items()
            if synonym == name and owner in {"PUBLIC", *[key[0] for key in self.objects]}
        ]
        if len(synonym_matches) == 1:
            return "found" if synonym_matches[0] in self.objects else "missing"
        return "ambiguous" if synonym_matches else "missing"


def _upper(value: object) -> str:
    return str(value or "").strip().upper()


def _object(catalogue: OfflineCatalogue, owner: str, name: str, kind: str) -> CatalogObject:
    key = (owner or "UNKNOWN", name)
    return catalogue.objects.setdefault(key, CatalogObject(*key, kind))


def _normalise_ddl_identifier(value: str | None) -> str:
    if value is None:
        return ""
    if value.startswith('"'):
        return value[1:-1].replace('""', '"').upper()
    return value.upper()


def _ddl_synonym(statement: exp.Expression) -> tuple[str, str, str, str, bool] | None:
    if not isinstance(statement, exp.Command) or _upper(statement.this) != "CREATE":
        return None
    expression = statement.args.get("expression")
    if not isinstance(expression, str):
        return None
    match = _DDL_SYNONYM.fullmatch(expression)
    if match is None:
        return None
    public = bool(match.group("public"))
    owner = "PUBLIC" if public else _normalise_ddl_identifier(match.group("owner")) or "UNKNOWN"
    target_owner = _normalise_ddl_identifier(match.group("target_owner")) or owner
    return (
        owner,
        _normalise_ddl_identifier(match.group("name")),
        target_owner,
        _normalise_ddl_identifier(match.group("target_name")),
        bool(match.group("db_link")),
    )


def _parse_ddl_file(path: Path, catalogue: OfflineCatalogue) -> None:
    try:
        if path.stat().st_size > _MAX_CATALOGUE_FILE_BYTES:
            catalogue.findings.append(
                DiscoveryFinding(
                    code="DDL_SIZE_LIMIT",
                    severity="warning",
                    message="A schema DDL file exceeds the catalogue size limit",
                )
            )
            return
        content = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        catalogue.findings.append(
            DiscoveryFinding(
                code="DDL_READ_ERROR",
                severity="warning",
                message="A schema DDL file could not be read",
            )
        )
        return
    try:
        statements = parse_oracle_sql(content)
    except (ParseError, RecursionError):
        statements = None
    if statements is None:
        _salvage_ddl(content, catalogue)
        return
    unsupported = _catalogue_statements(statements, catalogue)
    # A file can parse as a whole yet lose tables when statements run together, so every
    # CREATE TABLE in the text must be in the catalogue; any that are not are read singly.
    masked = mask_sql_literals_and_comments(content)
    if any(
        _split_name(match.group("name")) not in catalogue.objects
        for match in _create_table_matches(content, masked)
    ):
        _salvage_ddl(content, catalogue)
        return
    if unsupported:
        catalogue.findings.append(
            DiscoveryFinding(
                code="DDL_STATEMENT_UNSUPPORTED",
                severity="info",
                message=(
                    "One or more schema DDL statements are outside the supported "
                    "CREATE-object catalogue subset"
                ),
            )
        )


def _catalogue_statements(statements: list[Any], catalogue: OfflineCatalogue) -> bool:
    """Add parsed CREATE statements to the catalogue; return whether any were unsupported."""
    unsupported_statement = False
    for statement in statements:
        synonym = _ddl_synonym(statement)
        if synonym is not None:
            owner, name, target_owner, target_name, is_remote = synonym
            if is_remote:
                catalogue.findings.append(
                    DiscoveryFinding(
                        code="DDL_SYNONYM_REMOTE",
                        severity="info",
                        message="A DDL synonym targets a remote database link",
                    )
                )
            else:
                catalogue.synonyms[(owner, name)] = (target_owner, target_name)
            continue
        if not isinstance(statement, exp.Create):
            unsupported_statement = unsupported_statement or statement is not None
            continue
        schema = statement.this if isinstance(statement.this, exp.Schema) else None
        target = schema.this if schema is not None else statement.this
        if not isinstance(target, exp.Table):
            unsupported_statement = True
            continue
        owner = _upper(target.db) or "UNKNOWN"
        name = _upper(target.name)
        kind = _upper(statement.args.get("kind")) or "TABLE"
        if not name or kind not in {"TABLE", "VIEW", "PACKAGE", "SYNONYM"}:
            unsupported_statement = True
            continue
        if kind == "PACKAGE":
            catalogue.package_specifications.add((owner, name))
            continue
        if kind == "SYNONYM":
            expression = statement.args.get("expression")
            if isinstance(expression, exp.Table):
                catalogue.synonyms[(owner, name)] = (
                    _upper(expression.db) or owner,
                    _upper(expression.name),
                )
            continue
        item = catalogue.objects.setdefault(
            (owner, name), CatalogObject(owner, name, kind.casefold())
        )
        columns = schema.expressions if schema is not None else []
        for column in columns:
            if isinstance(column, exp.ColumnDef) and column.name:
                column_name = _upper(column.name)
                column_type = column.args.get("kind")
                constraints = column.args.get("constraints", [])
                constraint_kinds = {
                    type(constraint.args.get("kind")).__name__
                    for constraint in constraints
                    if constraint.args.get("kind") is not None
                }
                item.columns[column_name] = {
                    "data_type": (
                        column_type.sql(dialect="oracle")
                        if isinstance(column_type, exp.DataType)
                        else ""
                    ),
                    "nullable": (
                        "N"
                        if constraint_kinds.intersection(
                            {"NotNullColumnConstraint", "PrimaryKeyColumnConstraint"}
                        )
                        else "Y"
                    ),
                }
                for constraint in constraints:
                    constraint_kind = constraint.args.get("kind")
                    if constraint_kind is None:
                        continue
                    kind_name = type(constraint_kind).__name__
                    if kind_name in {
                        "PrimaryKeyColumnConstraint",
                        "UniqueColumnConstraint",
                    }:
                        item.keys[f"DDL_{kind_name}_{column_name}"] = [column_name]
            elif type(column).__name__ in {"PrimaryKey", "Unique"}:
                key_columns = [
                    _upper(identifier.name) for identifier in column.find_all(exp.Identifier)
                ]
                if key_columns:
                    key_name = f"DDL_{type(column).__name__.upper()}_{name}"
                    item.keys[key_name] = key_columns
                    for column_name in key_columns:
                        if column_name in item.columns:
                            item.columns[column_name]["nullable"] = "N"
    return unsupported_statement


_CREATE_TABLE = re.compile(
    rf"CREATE\s+(?:GLOBAL\s+TEMPORARY\s+)?TABLE\s+"
    rf"(?P<name>(?:{_SQL_IDENTIFIER})(?:\s*\.\s*(?:{_SQL_IDENTIFIER}))?)\s*\(",
    re.IGNORECASE,
)
_CREATE_VIEW = re.compile(
    rf"CREATE\s+(?:OR\s+REPLACE\s+)?(?:NO\s*FORCE\s+|FORCE\s+)?"
    rf"(?:EDITIONABLE\s+|NONEDITIONABLE\s+)?(?:MATERIALIZED\s+)?VIEW\s+"
    rf"(?P<name>(?:{_SQL_IDENTIFIER})(?:\s*\.\s*(?:{_SQL_IDENTIFIER}))?)",
    re.IGNORECASE,
)
_CREATE_SYNONYM = re.compile(
    r"CREATE(?=\s+(?:OR\s+REPLACE\s+)?(?:PUBLIC\s+)?SYNONYM\b)", re.IGNORECASE
)
_PRIMARY_KEY = re.compile(
    rf"ALTER\s+TABLE\s+(?P<table>(?:{_SQL_IDENTIFIER})(?:\s*\.\s*(?:{_SQL_IDENTIFIER}))?)"
    rf"\s+ADD\s+(?:CONSTRAINT\s+(?P<constraint>{_SQL_IDENTIFIER})\s+)?"
    r"(?P<kind>PRIMARY\s+KEY|UNIQUE)\s*\((?P<columns>[^)]*)\)",
    re.IGNORECASE,
)
_COLUMN_STOP = re.compile(
    r"\s+(?:DEFAULT|NOT\s+NULL|NULL|CONSTRAINT|PRIMARY\s+KEY|UNIQUE|CHECK|REFERENCES|"
    r"ENABLE|DISABLE|VISIBLE|INVISIBLE|GENERATED|COLLATE)\b",
    re.IGNORECASE,
)
_TABLE_CONSTRAINT = re.compile(
    r"^(?:CONSTRAINT|PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK)\b", re.IGNORECASE
)


def _split_name(text: str) -> tuple[str, str]:
    parts = [
        _normalise_ddl_identifier(part.strip())
        for part in re.findall(_SQL_IDENTIFIER, text)
    ]
    return (parts[-2], parts[-1]) if len(parts) >= 2 else ("UNKNOWN", parts[-1] if parts else "")


def _closing_parentheses(masked: str) -> dict[int, int]:
    """Map each opening parenthesis to the index after the one that closes it."""
    closing: dict[int, int] = {}
    opened: list[int] = []
    for match in re.finditer(r"""[()'"]""", masked):
        if match.group() == "(":
            opened.append(match.start())
        elif match.group() != ")":
            # Complete literals are masked, so this one never ends and hides what follows it.
            opened.clear()
        elif opened:
            closing[opened.pop()] = match.end()
    return closing


def _top_level_items(body: str) -> list[str]:
    items: list[str] = []
    depth = 0
    quote: str | None = None
    current: list[str] = []
    for character in body:
        if quote:
            if character == quote:
                quote = None
        elif character in "'\"":
            quote = character
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif character == "," and depth == 0:
            items.append("".join(current).strip())
            current = []
            continue
        current.append(character)
    if "".join(current).strip():
        items.append("".join(current).strip())
    return items


def _add_table_columns(item: CatalogObject, body: str) -> None:
    for definition in _top_level_items(body):
        if not definition or _TABLE_CONSTRAINT.match(definition):
            continue
        match = re.match(rf"(?P<name>{_SQL_IDENTIFIER})\s+(?P<rest>.+)", definition, re.S)
        if match is None:
            continue
        rest = match.group("rest")
        stop = _COLUMN_STOP.search(" " + rest)
        data_type = (rest[: stop.start()] if stop else rest).strip()
        item.columns[_normalise_ddl_identifier(match.group("name"))] = {
            "data_type": " ".join(data_type.split()),
            "nullable": (
                "N" if re.search(r"\bNOT\s+NULL\b|\bPRIMARY\s+KEY\b", rest, re.IGNORECASE) else "Y"
            ),
        }


_STATEMENT_START = re.compile(r"CREATE|ALTER", re.IGNORECASE)


def _statements(
    pattern: re.Pattern[str], content: str, masked: str
) -> list[re.Match[str]]:
    """Match a statement pattern only where its keyword is real SQL, not in a comment or string.

    Literals, quoted identifiers and comments are blanks in ``masked``, which keeps every
    offset, so a keyword found there starts a real statement; its names are read from the
    original text, where quoted identifiers keep their spelling.
    """
    matches = []
    for keyword in _STATEMENT_START.finditer(masked):
        match = pattern.match(content, keyword.start())
        if match is not None and masked[keyword.start() : match.end()].strip():
            matches.append(match)
    return matches


def _create_table_matches(content: str, masked: str) -> list[re.Match[str]]:
    return _statements(_CREATE_TABLE, content, masked)


def _salvage_ddl(content: str, catalogue: OfflineCatalogue) -> None:
    """Read a DDL file statement by statement when it does not parse as a whole.

    Exported DDL often joins statements without a separator, for example
    ``NOPARALLELCOMMENT ON ...``, and carries Oracle storage clauses. Each table,
    view and synonym is read on its own, so one bad statement never hides the rest.
    """
    tables = views = synonyms = failed = 0
    masked = mask_sql_literals_and_comments(content)
    closing = _closing_parentheses(masked)
    for match in _create_table_matches(content, masked):
        owner, name = _split_name(match.group("name"))
        end = closing.get(match.end() - 1)
        if not name or end is None:
            failed += 1
            continue
        body = content[match.end() : end - 1]
        item = catalogue.objects.setdefault((owner, name), CatalogObject(owner, name, "table"))
        try:
            parsed = parse_oracle_sql(f"CREATE TABLE {match.group('name')} ({body})")
        except (ParseError, RecursionError):
            parsed = []
        if not parsed or _catalogue_statements(parsed, catalogue) or not item.columns:
            _add_table_columns(item, body)
        if item.columns:
            tables += 1
        else:
            failed += 1
    for match in _statements(_CREATE_VIEW, content, masked):
        owner, name = _split_name(match.group("name"))
        if name:
            catalogue.objects.setdefault((owner, name), CatalogObject(owner, name, "view"))
            views += 1
    for match in _statements(_CREATE_SYNONYM, content, masked):
        synonym = _DDL_SYNONYM.match(content, match.end())
        if synonym is None:
            continue
        public = bool(synonym.group("public"))
        owner = (
            "PUBLIC"
            if public
            else _normalise_ddl_identifier(synonym.group("owner")) or "UNKNOWN"
        )
        target_owner = _normalise_ddl_identifier(synonym.group("target_owner")) or owner
        if not synonym.group("db_link"):
            catalogue.synonyms[(owner, _normalise_ddl_identifier(synonym.group("name")))] = (
                target_owner,
                _normalise_ddl_identifier(synonym.group("target_name")),
            )
            synonyms += 1
    for match in _statements(_PRIMARY_KEY, content, masked):
        owner, name = _split_name(match.group("table"))
        keyed = catalogue.objects.get((owner, name))
        if keyed is None:
            continue
        columns = [
            _normalise_ddl_identifier(part.strip())
            for part in match.group("columns").split(",")
            if part.strip()
        ]
        key = _normalise_ddl_identifier(match.group("constraint") or "") or f"DDL_KEY_{name}"
        keyed.keys[key] = columns
        if match.group("kind").upper().startswith("PRIMARY"):
            for column in columns:
                if column in keyed.columns:
                    keyed.columns[column]["nullable"] = "N"
    catalogue.findings.append(
        DiscoveryFinding(
            code="DDL_READ_BY_STATEMENT",
            severity="info",
            message=(
                f"The schema DDL file did not parse as a whole, so it was read statement by "
                f"statement: {tables} tables, {views} views and {synonyms} synonyms"
            ),
        )
    )
    if failed or not (tables or views or synonyms):
        catalogue.findings.append(
            DiscoveryFinding(
                code="DDL_PARSE_UNCERTAIN",
                severity="warning",
                message=(
                    f"{failed} table definitions in a schema DDL file could not be read"
                    if failed
                    else "A schema DDL file contains no table, view or synonym that could be read"
                ),
            )
        )


def _read_csv(path: Path, required: set[str], catalogue: OfflineCatalogue) -> list[dict[str, str]]:
    try:
        if path.stat().st_size > _MAX_CATALOGUE_FILE_BYTES:
            catalogue.findings.append(
                DiscoveryFinding(
                    code="CATALOGUE_FILE_SIZE_LIMIT",
                    severity="warning",
                    message=f"{path.name} exceeds the catalogue file size limit",
                )
            )
            return []
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            headers = {_upper(name) for name in reader.fieldnames or []}
            if not required.issubset(headers):
                catalogue.findings.append(
                    DiscoveryFinding(
                        code="CATALOGUE_COLUMNS_MISSING",
                        severity="warning",
                        message=f"{path.name} is missing required dictionary export columns",
                    )
                )
                return []
            return [
                {_upper(key): (value or "").strip() for key, value in row.items() if key}
                for row in reader
            ]
    except (OSError, UnicodeError, csv.Error):
        catalogue.findings.append(
            DiscoveryFinding(
                code="CATALOGUE_CSV_READ_ERROR",
                severity="warning",
                message=f"{path.name} could not be read as a dictionary CSV export",
            )
        )
        return []


def build_catalogue(schema_root: Path) -> OfflineCatalogue:
    catalogue = OfflineCatalogue()
    if not schema_root.is_dir():
        return catalogue

    csv_files = {
        path.name.casefold(): path
        for path in sorted(
            schema_root.rglob("*.csv"), key=lambda item: item.as_posix().casefold()
        )
        if path.is_file() and not path.is_symlink()
    }
    missing_exports = sorted(set(_CSV_COLUMNS) - set(csv_files))
    if missing_exports:
        catalogue.findings.append(
            DiscoveryFinding(
                code="CATALOGUE_EXPORTS_INCOMPLETE",
                severity="info",
                message=(
                    "Offline catalogue exports are incomplete: "
                    + ", ".join(missing_exports)
                ),
            )
        )
    for filename, required_columns in _CSV_COLUMNS.items():
        path = csv_files.get(filename)
        if path is None:
            continue
        rows = _read_csv(path, required_columns, catalogue)
        if filename == "all_tables.csv":
            for row in rows:
                _object(catalogue, _upper(row["OWNER"]), _upper(row["TABLE_NAME"]), "table")
        elif filename == "all_views.csv":
            for row in rows:
                _object(catalogue, _upper(row["OWNER"]), _upper(row["VIEW_NAME"]), "view")
        elif filename == "all_tab_columns.csv":
            for row in rows:
                item = _object(catalogue, _upper(row["OWNER"]), _upper(row["TABLE_NAME"]), "table")
                item.columns[_upper(row["COLUMN_NAME"])] = {
                    key.casefold(): value
                    for key, value in row.items()
                    if key not in {"OWNER", "TABLE_NAME"}
                }
        elif filename == "all_constraints.csv":
            constraints = {
                (_upper(row["OWNER"]), _upper(row["CONSTRAINT_NAME"])): row for row in rows
            }
            constraint_columns = (
                _read_csv(
                    csv_files["all_cons_columns.csv"],
                    _CSV_COLUMNS["all_cons_columns.csv"],
                    catalogue,
                )
                if "all_cons_columns.csv" in csv_files
                else []
            )
            by_constraint: dict[tuple[str, str], list[dict[str, str]]] = {}
            for column in constraint_columns:
                key = (_upper(column["OWNER"]), _upper(column["CONSTRAINT_NAME"]))
                by_constraint.setdefault(key, []).append(column)

            def position(candidate: dict[str, str]) -> int:
                try:
                    return int(candidate.get("POSITION") or 0)
                except ValueError:
                    catalogue.findings.append(
                        DiscoveryFinding(
                            code="CATALOGUE_POSITION_INVALID",
                            severity="warning",
                            message=(
                                "A dictionary constraint column has an invalid position"
                            ),
                        )
                    )
                    return 0

            for key, row in constraints.items():
                if row["CONSTRAINT_TYPE"] not in {"P", "U"}:
                    continue
                item = _object(catalogue, _upper(row["OWNER"]), _upper(row["TABLE_NAME"]), "table")
                item.keys[_upper(row["CONSTRAINT_NAME"])] = [
                    _upper(column["COLUMN_NAME"])
                    for column in sorted(
                        by_constraint.get(key, []),
                        key=position,
                    )
                ]
        elif filename == "all_synonyms.csv":
            for row in rows:
                if not row.get("DB_LINK"):
                    catalogue.synonyms[(_upper(row["OWNER"]), _upper(row["SYNONYM_NAME"]))] = (
                        _upper(row["TABLE_OWNER"]),
                        _upper(row["TABLE_NAME"]),
                    )
        elif filename == "all_dependencies.csv":
            catalogue.dependencies.update(
                (
                    _upper(row["OWNER"]),
                    _upper(row["NAME"]),
                    _upper(row["REFERENCED_OWNER"]),
                    _upper(row["REFERENCED_NAME"]),
                )
                for row in rows
            )
        elif filename == "all_source.csv":
            catalogue.package_specifications.update(
                (_upper(row["OWNER"]), _upper(row["NAME"]))
                for row in rows
                if _upper(row["TYPE"]) == "PACKAGE"
            )

    for path in sorted(schema_root.rglob("*.sql")):
        if path.is_file() and not path.is_symlink():
            _parse_ddl_file(path, catalogue)
    return catalogue
