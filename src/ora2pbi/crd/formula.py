"""Deterministic, target-neutral Oracle formula expression analysis."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, Literal

from sqlglot import exp
from sqlglot.errors import SqlglotError

from ora2pbi.discovery.sql_parser import parse_oracle_sql

_IDENTIFIER = r"[A-Za-z][A-Za-z0-9_$#]*"
# Structural patterns run on text whose comments and literals are masked, so
# keywords or semicolons inside them cannot change the recognised structure. No two
# neighbouring parts of a pattern may match the same whitespace: masked comments become
# long runs of spaces, and overlapping parts would try every way of splitting them.
_LITERAL_OR_COMMENT = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\r\n]*|/\*(?:.*?\*/|.*)", re.S
)
_BEGIN = re.compile(r"(?i)\bBEGIN\b")
_FUNCTION_HEADER = re.compile(
    rf"(?is)\s*FUNCTION\s+{_IDENTIFIER}\s*(?:\([^)]*\)\s*)?RETURN\s+"
    r"[A-Za-z][A-Za-z0-9_$#.%]*\s+(?:IS|AS)\b(?P<declarations>.*)"
)
_DECLARE = re.compile(r"(?is)\s*DECLARE\b(?P<declarations>.*)")
_BLOCK_END = re.compile(
    rf"(?is)\bEND\b(?:\s+(?!(?:IF|LOOP|CASE)\b){_IDENTIFIER})?\s*(?:;\s*)?$"
)
_RETURN = re.compile(r"(?is)\s*RETURN\b(?P<value>[^;]+)(?:;\s*)?")
_RETURN_IF = re.compile(
    r"(?is)\s*IF\b(?P<condition>[^;]+?)\bTHEN\b\s*RETURN\b(?P<then>[^;]+);\s*"
    r"(?:ELSE\b\s*RETURN\b(?P<otherwise>[^;]+);\s*END\s+IF\s*(?:;\s*)?"
    r"|END\s+IF\s*;\s*RETURN\b(?P<final>[^;]+)(?:;\s*)?"
    r"|END\s+IF\s*(?:;\s*)?)"
)
# A formula beyond these limits is left for manual work. CASE and DECODE repeat their
# operand in every branch, so nesting them grows the stored tree exponentially.
_MAX_BODY_CHARACTERS = 32_767
_MAX_EXPRESSION_SIZE = 2_000
_MAX_EXPRESSION_DEPTH = 100
_SIDE_EFFECT = re.compile(
    r"(?i)\b(?:SELECT|INSERT|UPDATE|DELETE|MERGE|COMMIT|ROLLBACK|"
    r"EXECUTE\s+IMMEDIATE|OPEN\s+\w+\s+FOR|LOOP|WHILE|SRW\s*\.)\b"
)
_COMMON_MASKS = {
    "DD-MON-YYYY",
    "DD/MM/YYYY",
    "DD/MM/RR",
    "MM/DD/YYYY",
    "MM/DD/RR",
    "YYYY-MM-DD",
    "YYYYMMDD",
    "HH24:MI:SS",
    "FM999G999G999D00",
    "FM999G999G999D99",
    "L999G999G999D00",
    "L999G999G999D99",
    "999G999G999D00",
    "999G999G999D99",
}
_STRFTIME_MASKS = {
    "%d-%b-%Y": "DD-MON-YYYY",
    "%d/%m/%Y": "DD/MM/YYYY",
    "%d/%m/%y": "DD/MM/RR",
    "%m/%d/%Y": "MM/DD/YYYY",
    "%m/%d/%y": "MM/DD/RR",
    "%Y-%m-%d": "YYYY-MM-DD",
    "%Y%m%d": "YYYYMMDD",
    "%H:%M:%S": "HH24:MI:SS",
}


@dataclass(frozen=True)
class FormulaResult:
    status: Literal["auto", "manual", "unsupported"]
    expression: dict[str, Any] | None = None
    rule_id: str | None = None
    reason_code: str | None = None


class ReferenceResolutionError(ValueError):
    """A bind reference that does not identify exactly one report object."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


BindResolver = Callable[[str], dict[str, Any]]


class _UnsupportedExpression(ValueError):
    def __init__(self, reason_code: str = "FORMULA_EXPRESSION_UNSUPPORTED") -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


def _blank(match: re.Match[str]) -> str:
    return re.sub(r"[^\r\n]", " ", match.group())


def _mask_literals_and_comments(source: str) -> str:
    # Comments become whitespace; literal characters become a non-word,
    # non-space placeholder so expression boundaries stay where they are.
    return _LITERAL_OR_COMMENT.sub(
        lambda match: "~" * len(match.group()) if match.group()[0] in "'\"" else _blank(match),
        source,
    )


def _blank_comments(source: str) -> str:
    return _LITERAL_OR_COMMENT.sub(
        lambda match: match.group() if match.group()[0] in "'\"" else _blank(match),
        source,
    )


def _literal(node: exp.Literal) -> dict[str, Any]:
    if node.is_string and not str(node.this):
        # Oracle treats an empty string as NULL.
        return {"node": "literal", "valueType": "null", "value": None}
    return {
        "node": "literal",
        "valueType": "string" if node.is_string else "number",
        "value": str(node.this),
    }


def _target_expression(node: exp.Expression) -> dict[str, Any]:
    if isinstance(node, exp.Paren):
        # The JSON tree encodes precedence, so grouping parentheses carry no meaning.
        if node.this is None:
            raise _UnsupportedExpression
        return _target_expression(node.this)
    if isinstance(node, exp.Literal):
        return _literal(node)
    if isinstance(node, exp.Boolean):
        return {"node": "literal", "valueType": "boolean", "value": bool(node.this)}
    if isinstance(node, exp.Null):
        return {"node": "literal", "valueType": "null", "value": None}
    if isinstance(node, (exp.CurrentDate, exp.CurrentTimestamp, exp.Systimestamp)):
        if isinstance(node, exp.CurrentDate):
            name = "currentDate"
        elif isinstance(node, exp.Systimestamp):
            name = "systemTimestamp"
        else:
            name = "sysdate" if node.args.get("sysdate") else "currentTimestamp"
        return {"node": "systemValue", "name": name}
    if isinstance(node, exp.Placeholder):
        name = str(node.this or "")
        if not re.fullmatch(_IDENTIFIER, name):
            raise _UnsupportedExpression
        # Resolved to a column or parameter node before a CRD is persisted.
        return {"node": "bind", "name": name}
    if isinstance(node, exp.Column):
        # Report objects are referenced with bind syntax; a bare identifier is a
        # local variable, package member or built-in such as USER.
        raise _UnsupportedExpression("FORMULA_IDENTIFIER_UNSUPPORTED")
    if isinstance(node, exp.Case):
        base = _target_expression(node.this) if node.this is not None else None
        branches: list[dict[str, Any]] = []
        for item in node.args.get("ifs") or []:
            condition = _target_expression(item.this)
            if base is not None:
                condition = {
                    "node": "binary",
                    "operator": "eq",
                    "left": base,
                    "right": condition,
                }
            branches.append(
                {"when": condition, "then": _target_expression(item.args["true"])}
            )
        result: dict[str, Any] = {"node": "case", "branches": branches}
        default = node.args.get("default")
        if default is not None:
            result["else"] = _target_expression(default)
        return result
    if isinstance(node, exp.Coalesce):
        arguments = [node.this, *(node.expressions or [])]
        return {
            "node": "function",
            "name": "nvl" if node.args.get("is_nvl") else "coalesce",
            "arguments": [_target_expression(value) for value in arguments if value is not None],
        }
    if isinstance(node, exp.DecodeCase):
        expressions = list(node.expressions)
        if len(expressions) < 3:
            raise _UnsupportedExpression
        base = _target_expression(expressions[0])
        pairs = expressions[1:]
        default = pairs.pop() if len(pairs) % 2 else None
        # DECODE treats two NULLs as equal, unlike SQL "=", so it has its own operator.
        branches = [
            {
                "when": {
                    "node": "binary",
                    "operator": "notDistinct",
                    "left": base,
                    "right": _target_expression(pairs[index]),
                },
                "then": _target_expression(pairs[index + 1]),
            }
            for index in range(0, len(pairs), 2)
        ]
        result = {"node": "case", "branches": branches}
        if default is not None:
            result["else"] = _target_expression(default)
        return result
    if isinstance(node, (exp.ToChar, exp.TimeToStr)):
        mask_node = node.args.get("format")
        if not isinstance(mask_node, exp.Literal) or not mask_node.is_string:
            raise _UnsupportedExpression
        if any(node.args.get(name) is not None for name in ("nlsparam", "culture", "zone")):
            # The third argument sets the language or separators, which masks alone cannot.
            raise _UnsupportedExpression
        source_mask = str(mask_node.this)
        mask = _STRFTIME_MASKS.get(source_mask, source_mask.upper())
        if mask not in _COMMON_MASKS:
            raise _UnsupportedExpression
        return {
            "node": "format",
            "value": _target_expression(node.this),
            "mask": mask,
        }
    binary_operators = {
        exp.Add: "add",
        exp.Sub: "subtract",
        exp.Mul: "multiply",
        exp.Div: "divide",
        exp.Mod: "modulo",
        exp.EQ: "eq",
        exp.NEQ: "neq",
        exp.GT: "gt",
        exp.GTE: "gte",
        exp.LT: "lt",
        exp.LTE: "lte",
        exp.And: "and",
        exp.Or: "or",
    }
    for expression_type, operator in binary_operators.items():
        if isinstance(node, expression_type):
            left = node.args.get("this")
            right = node.args.get("expression")
            if left is None or right is None:
                raise _UnsupportedExpression
            return {
                "node": "binary",
                "operator": operator,
                "left": _target_expression(left),
                "right": _target_expression(right),
            }
    if isinstance(node, exp.Neg):
        operand = node.args.get("this")
        if operand is None:
            raise _UnsupportedExpression
        return {"node": "unary", "operator": "negate", "operand": _target_expression(operand)}
    if isinstance(node, exp.Not):
        operand = node.args.get("this")
        if operand is None:
            raise _UnsupportedExpression
        return {"node": "unary", "operator": "not", "operand": _target_expression(operand)}
    raise _UnsupportedExpression


def _measure(value: Any, known: dict[int, tuple[int, int]]) -> tuple[int, int]:
    """Return a tree's size and nesting once written out, where shared parts are repeated."""
    if not isinstance(value, (dict, list)):
        return 0, 0
    if id(value) not in known:
        size, depth = 1, 0
        for child in value.values() if isinstance(value, dict) else value:
            child_size, child_depth = _measure(child, known)
            size += child_size
            depth = max(depth, child_depth)
        known[id(value)] = size, depth + 1
    return known[id(value)]


def _is_date(node: Any, dates: Collection[str]) -> bool:
    if not isinstance(node, dict):
        return False
    kind = node.get("node")
    if kind == "systemValue":
        return True
    if kind in {"column", "parameter"}:
        return node.get("ref") in dates
    if kind == "function":
        return any(_is_date(item, dates) for item in node.get("arguments", []))
    if kind == "case":
        results = [branch.get("then") for branch in node.get("branches", [])]
        return any(_is_date(item, dates) for item in [*results, node.get("else")])
    return False


def uses_date_arithmetic(value: Any, dates: Collection[str]) -> bool:
    """Return whether an expression adds to or subtracts from a date.

    Oracle counts in days; Visual Basic and DAX do not, so such a formula would convert
    to an expression that runs but gives a different answer. ``dates`` holds the trace IDs
    of the columns and parameters declared as dates.
    """
    if isinstance(value, dict):
        if (
            value.get("node") == "binary"
            and value.get("operator") in {"add", "subtract"}
            and (_is_date(value.get("left"), dates) or _is_date(value.get("right"), dates))
        ):
            return True
        return any(uses_date_arithmetic(item, dates) for item in value.values())
    if isinstance(value, list):
        return any(uses_date_arithmetic(item, dates) for item in value)
    return False


def _parse_expression(expression: str) -> tuple[dict[str, Any], set[str]]:
    statements = parse_oracle_sql(f"SELECT {expression} FROM DUAL")
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise _UnsupportedExpression
    selected = statements[0].expressions
    if len(selected) != 1:
        raise _UnsupportedExpression
    parsed = selected[0]
    found = {type(node).__name__ for node in parsed.walk()}
    target = _target_expression(parsed)
    size, depth = _measure(target, {})
    if size > _MAX_EXPRESSION_SIZE or depth > _MAX_EXPRESSION_DEPTH:
        raise _UnsupportedExpression("FORMULA_TOO_COMPLEX")
    return target, found


def _body_span(masked: str) -> tuple[int, int] | str:
    """Locate the executable body; return a reason code for unsupported structure."""
    begin = _BEGIN.search(masked)
    if begin is None:
        return 0, len(masked)
    prologue = masked[: begin.start()]
    if prologue.strip():
        header = _FUNCTION_HEADER.fullmatch(prologue) or _DECLARE.fullmatch(prologue)
        if header is None:
            return "FORMULA_CONTROL_FLOW_UNSUPPORTED"
        if header.group("declarations").strip():
            return "FORMULA_DECLARATIONS_UNSUPPORTED"
    end = _BLOCK_END.search(masked, begin.end())
    if end is None:
        return "FORMULA_CONTROL_FLOW_UNSUPPORTED"
    return begin.end(), end.start()


def _resolve_binds(value: Any, resolve_bind: BindResolver) -> Any:
    if isinstance(value, dict):
        if value.get("node") == "bind":
            return resolve_bind(str(value["name"]))
        return {key: _resolve_binds(item, resolve_bind) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve_binds(item, resolve_bind) for item in value]
    return value


def column_references(value: Any) -> set[str]:
    """Return the trace IDs of every resolved column node in an expression tree."""
    if isinstance(value, dict):
        found = (
            {value["ref"]}
            if value.get("node") == "column" and isinstance(value.get("ref"), str)
            else set()
        )
        for item in value.values():
            found |= column_references(item)
        return found
    if isinstance(value, list):
        return set().union(*(column_references(item) for item in value))
    return set()


def _rule_id(nodes: set[str]) -> str:
    if nodes & {"ToChar", "TimeToStr"}:
        return "F-TO-CHAR"
    if "DecodeCase" in nodes:
        return "F-DECODE"
    if "Case" in nodes:
        return "F-CASE"
    if "Coalesce" in nodes:
        return "F-NVL"
    return "F-ARITHMETIC"


def analyse_formula(source: str, resolve_bind: BindResolver | None = None) -> FormulaResult:
    """Translate only a small, explicit PL/SQL expression subset to neutral JSON.

    Without a resolver the result is purely syntactic and bind references remain
    unresolved ``bind`` nodes; the CRD always supplies a resolver, so ``bind``
    nodes are never persisted.
    """
    if not source.strip():
        return FormulaResult("manual", reason_code="FORMULA_SOURCE_MISSING")
    masked = _mask_literals_and_comments(source)
    if _SIDE_EFFECT.search(masked):
        return FormulaResult("unsupported", reason_code="FORMULA_SIDE_EFFECT_OR_SQL")
    span = _body_span(masked)
    if isinstance(span, str):
        return FormulaResult("manual", reason_code=span)
    start, end = span
    body = masked[start:end]
    if not body.strip():
        return FormulaResult("manual", reason_code="FORMULA_SOURCE_MISSING")
    if len(body) > _MAX_BODY_CHARACTERS:
        return FormulaResult("manual", reason_code="FORMULA_TOO_COMPLEX")
    readable = _blank_comments(source)

    def segment(match: re.Match[str], group: str) -> str:
        # Literal values are read from the original text at the masked positions.
        return readable[start + match.start(group) : start + match.end(group)].strip()

    returned = _RETURN.fullmatch(body)
    branches = _RETURN_IF.fullmatch(body) if returned is None else None
    if returned is None and branches is None:
        return FormulaResult("manual", reason_code="FORMULA_CONTROL_FLOW_UNSUPPORTED")
    try:
        if returned is not None:
            expression, used_nodes = _parse_expression(segment(returned, "value"))
        else:
            assert branches is not None
            fallback = next(
                (name for name in ("otherwise", "final") if branches.group(name) is not None),
                None,
            )
            if fallback is None:
                # Oracle raises ORA-06503 when a function ends without returning.
                return FormulaResult("manual", reason_code="FORMULA_IF_WITHOUT_ELSE")
            condition, condition_nodes = _parse_expression(segment(branches, "condition"))
            result, result_nodes = _parse_expression(segment(branches, "then"))
            otherwise, otherwise_nodes = _parse_expression(segment(branches, fallback))
            expression = {
                "node": "case",
                "branches": [{"when": condition, "then": result}],
                "else": otherwise,
            }
            used_nodes = {"Case", *condition_nodes, *result_nodes, *otherwise_nodes}
        if resolve_bind is not None:
            expression = _resolve_binds(expression, resolve_bind)
    except (ReferenceResolutionError, _UnsupportedExpression) as exc:
        return FormulaResult("manual", reason_code=exc.reason_code)
    except (SqlglotError, RecursionError, KeyError, TypeError):
        return FormulaResult("manual", reason_code="FORMULA_EXPRESSION_UNSUPPORTED")
    return FormulaResult("auto", expression, _rule_id(used_nodes))
