"""Content-safe SQLGlot parsing helpers."""

from __future__ import annotations

import logging
import re
from typing import Any

# Oracle alternative-quote literals such as q'[it's]' may contain single quotes,
# so they are matched first. A bracket delimiter closes with its pair; any other
# delimiter closes with itself.
_SQL_LITERAL_OR_COMMENT = re.compile(
    r"(?<![A-Za-z0-9_$#])[Nn]?[Qq]'(?:\[.*?\]|\{.*?\}|<.*?>|\(.*?\)|([^\s'\[{<(]).*?\1)'"
    r"|'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\r\n]*|/\*.*?\*/",
    re.S,
)


def mask_sql_literals_and_comments(sql: str) -> str:
    """Blank literals, quoted identifiers and comments, keeping offsets and line breaks."""
    return _SQL_LITERAL_OR_COMMENT.sub(lambda match: re.sub(r"[^\r\n]", " ", match.group()), sql)


class _SQLGlotLogRedactor(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = "SQLGlot parser diagnostic"
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        return True


def parse_oracle_sql(source: str) -> list[Any]:
    """Parse Oracle SQL without allowing parser diagnostics to expose source text.

    Every parser failure is raised as a content-free ``ParseError``, so callers
    need to handle only that and ``RecursionError``. SQLGlot's own errors quote
    the source, ``TokenError`` (for example on an unterminated literal) is not a
    ``ParseError``, and malformed numbers such as ``1E`` raise
    ``decimal.InvalidOperation``.
    """
    from sqlglot import parse
    from sqlglot.errors import ParseError

    sqlglot_logger = logging.getLogger("sqlglot")
    redactor = _SQLGlotLogRedactor()
    sqlglot_logger.addFilter(redactor)
    try:
        statements: list[Any] = parse(source, read="oracle")
    except (RecursionError, MemoryError):
        raise
    except Exception:
        raise ParseError("Oracle SQL could not be parsed by the local analyser") from None
    finally:
        sqlglot_logger.removeFilter(redactor)
    return statements


# Oracle objects that every database provides; they are not dependencies on the
# customer's schema. DUAL is the one-row table; SYS owns the data dictionary.
ORACLE_SYSTEM_OBJECTS = frozenset({"DUAL"})
_SYSTEM_OWNERS = frozenset({"SYS"})


def _ctes_in_scope(node: Any) -> set[str]:
    """Return the CTE names visible at a node: those of every enclosing WITH clause."""
    from sqlglot import exp

    names: set[str] = set()
    parent = node.parent
    while parent is not None:
        with_clause = (
            parent.args.get("with_") or parent.args.get("with")
            if isinstance(parent, exp.Expression)
            else None
        )
        if isinstance(with_clause, exp.With):
            names.update((cte.alias_or_name or "").upper() for cte in with_clause.expressions)
        parent = parent.parent
    return names


def is_system_object(table: Any) -> bool:
    name = (table.name or "").upper()
    owner = (table.db or "").upper()
    return (
        owner in _SYSTEM_OWNERS
        or name.startswith(("V$", "GV$"))
        or (name in ORACLE_SYSTEM_OBJECTS and owner in {"", "PUBLIC"})
    )


def is_cte_reference(table: Any) -> bool:
    """Return whether an unqualified table name refers to a CTE visible where it is used."""
    return not table.db and (table.name or "").upper() in _ctes_in_scope(table)


def physical_tables(statement: Any) -> list[Any]:
    """Return the statement's database tables, without CTEs and Oracle system objects.

    A name is a CTE only where a WITH clause that defines it encloses the reference, so a
    nested CTE never hides a database table of the same name elsewhere in the query.
    """
    from sqlglot import exp

    return [
        table
        for table in statement.find_all(exp.Table)
        if table.name and not is_cte_reference(table) and not is_system_object(table)
    ]


def scope_sources(select: Any) -> dict[str, Any]:
    """Map the aliases of one SELECT's FROM and JOIN sources to their expressions."""
    from sqlglot import exp

    sources: dict[str, Any] = {}
    from_clause = select.args.get("from_") or select.args.get("from")
    items = [from_clause.this] if isinstance(from_clause, exp.From) else []
    items += [join.this for join in select.args.get("joins") or []]
    for index, item in enumerate(items):
        # Oracle allows an inline view without an alias; it is still a source.
        alias = (item.alias_or_name or "").upper() or f"#{index}"
        sources[alias] = item
        if isinstance(item, exp.Table) and item.alias and item.name:
            sources.setdefault(item.name.upper(), item)
    return sources


def select_branches(statement: Any) -> list[Any]:
    """Return the SELECT branches of a query, left to right, through UNION, INTERSECT and MINUS."""
    from sqlglot import exp

    if isinstance(statement, exp.Subquery):
        return select_branches(statement.this)
    if isinstance(statement, exp.SetOperation):
        return select_branches(statement.left) + select_branches(statement.right)
    return [statement] if isinstance(statement, exp.Select) else []

