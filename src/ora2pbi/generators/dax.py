"""Render CRD expressions as DAX for Power BI semantic models.

The CRD stores a target-neutral expression tree (see
``docs/common-report-definition.md``). This module renders the same vocabulary
as ``expressions.render_expression`` does for Visual Basic, with DAX's rules:

- DAX compares BLANK as equal to zero or an empty string, whereas SQL never
  matches NULL, so every operand that can be empty is tested with ``ISBLANK``.
- ``IF`` and ``SWITCH`` evaluate only the branch they return, and division by
  zero returns infinity instead of failing, so conditional division is safe.
- ``MOD`` keeps the divisor's sign, whereas Oracle's keeps the dividend's.
- ``FORMAT`` of BLANK returns an empty string, whereas Oracle's ``TO_CHAR`` of
  NULL is NULL, so the value is tested first.

Anything outside the vocabulary raises ``ExpressionError`` with a reason code.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from ora2pbi.generators.expressions import (
    MAX_EXPRESSION_LENGTH,
    ExpressionError,
    convert_format_mask,
    dax_string,
    number_literal,
)

_ARITHMETIC = {"add": "+", "subtract": "-", "multiply": "*", "divide": "/"}
_COMPARISONS = {"eq": "=", "neq": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_LOGICAL = {"and": "&&", "or": "||"}
_NEGATED = {"eq": "neq", "neq": "eq", "gt": "lte", "gte": "lt", "lt": "gte", "lte": "gt"}
_SYSTEM_VALUES = {
    "sysdate": "NOW()",
    "currentDate": "NOW()",
    "currentTimestamp": "NOW()",
    "systemTimestamp": "NOW()",
}
AGGREGATES = {
    "sum": "SUM",
    "count": "COUNTA",
    "avg": "AVERAGE",
    "average": "AVERAGE",
    "min": "MIN",
    "max": "MAX",
}


def quote_table(name: str) -> str:
    """Return a DAX table reference, always quoted."""
    return "'" + name.replace("'", "''") + "'"


def quote_member(name: str) -> str:
    """Return a DAX column or measure reference in square brackets."""
    return "[" + name.replace("]", "]]") + "]"


def render_dax(
    node: Mapping[str, Any],
    columns: Mapping[str, str],
    parameters: Mapping[str, str],
) -> str:
    """Return a DAX expression for a calculated column.

    ``columns`` maps CRD column trace IDs to fully qualified column references,
    for example ``'Q_SALES'[AMOUNT]``; ``parameters`` maps CRD parameter trace
    IDs to expressions that return the parameter's value.
    """
    return _render(node, columns, parameters, nested=False)


def _render(
    node: Mapping[str, Any],
    columns: Mapping[str, str],
    parameters: Mapping[str, str],
    *,
    nested: bool,
) -> str:
    text = _render_node(node, columns, parameters, nested=nested)
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise ExpressionError("FORMULA_TOO_COMPLEX")
    return text


def _render_node(
    node: Mapping[str, Any],
    columns: Mapping[str, str],
    parameters: Mapping[str, str],
    *,
    nested: bool,
) -> str:
    kind = node.get("node")
    if kind == "literal":
        return _literal(node)
    if kind == "column":
        reference = columns.get(str(node.get("ref")))
        if reference is None:
            raise ExpressionError("FORMULA_REFERENCE_NOT_IN_DATASET")
        return reference
    if kind == "parameter":
        reference = parameters.get(str(node.get("ref")))
        if reference is None:
            raise ExpressionError("FORMULA_PARAMETER_NOT_CONVERTED")
        return reference
    if kind == "systemValue":
        value = _SYSTEM_VALUES.get(str(node.get("name")))
        if value is None:
            raise ExpressionError("FORMULA_SYSTEM_VALUE_UNSUPPORTED")
        return value
    if kind == "binary":
        operator = str(node.get("operator"))
        left_node = _child(node, "left")
        right_node = _child(node, "right")
        if operator in _COMPARISONS:
            rendered = _comparison(
                _COMPARISONS[operator], left_node, right_node, columns, parameters
            )
        elif operator == "notDistinct":
            rendered = _not_distinct(left_node, right_node, columns, parameters)
        elif operator == "modulo":
            left = _render(left_node, columns, parameters, nested=False)
            right = _render(right_node, columns, parameters, nested=False)
            rendered = _modulo(left, right, right_node)
        else:
            symbol = _ARITHMETIC.get(operator) or _LOGICAL.get(operator)
            if symbol is None:
                raise ExpressionError("FORMULA_OPERATOR_UNSUPPORTED")
            left = _render(left_node, columns, parameters, nested=True)
            right = _render(right_node, columns, parameters, nested=True)
            rendered = f"{left} {symbol} {right}"
        if rendered in {"TRUE()", "FALSE()"}:
            return rendered
        return f"({rendered})" if nested else rendered
    if kind == "unary":
        operand = _child(node, "operand")
        if node.get("operator") == "negate":
            value = _render(operand, columns, parameters, nested=True)
            # Two minus signs together would start a DAX comment.
            return f"-({value})" if value.startswith("-") else f"-{value}"
        if node.get("operator") != "not":
            raise ExpressionError("FORMULA_OPERATOR_UNSUPPORTED")
        if operand.get("node") == "binary" and operand.get("operator") == "notDistinct":
            return "NOT " + _render(operand, columns, parameters, nested=True)
        return _render(_negate(operand), columns, parameters, nested=nested)
    if kind == "function":
        arguments = node.get("arguments")
        if node.get("name") not in {"nvl", "coalesce"} or not isinstance(arguments, list):
            raise ExpressionError("FORMULA_FUNCTION_UNSUPPORTED")
        if len(arguments) < 2:
            raise ExpressionError("FORMULA_FUNCTION_UNSUPPORTED")
        values: list[str] = []
        for argument in arguments:
            argument_node = _mapping(argument)
            value = _render(argument_node, columns, parameters, nested=False)
            operands, always_null = _null_operands(argument_node)
            if always_null:
                value = "BLANK()"
            elif operands and operands != [argument_node]:
                # A sum with an empty operand is NULL in Oracle but a number in DAX.
                tests = _null_tests(operands, columns, parameters, negate=False)
                condition = " || ".join(tests)
                value = f"IF({condition}, BLANK(), {value})"
            values.append(value)
        return f"COALESCE({', '.join(values)})"
    if kind == "case":
        branches = node.get("branches")
        if not isinstance(branches, list) or not branches:
            raise ExpressionError("FORMULA_EXPRESSION_UNSUPPORTED")
        parts = ["TRUE()"]
        for branch in branches:
            branch_node = _mapping(branch)
            parts.append(_render(_child(branch_node, "when"), columns, parameters, nested=False))
            parts.append(_render(_child(branch_node, "then"), columns, parameters, nested=False))
        otherwise = node.get("else")
        if otherwise is not None:
            parts.append(_render(_mapping(otherwise), columns, parameters, nested=False))
        # SWITCH returns BLANK when nothing matches, as CASE and DECODE return NULL.
        return f"SWITCH({', '.join(parts)})"
    if kind == "format":
        mask = dax_format(str(node.get("mask", "")))
        value = _render(_child(node, "value"), columns, parameters, nested=False)
        return f"IF(ISBLANK({value}), BLANK(), FORMAT({value}, {dax_string(mask)}))"
    raise ExpressionError("FORMULA_EXPRESSION_UNSUPPORTED")


def dax_format(mask: str) -> str:
    """Return a DAX format string for an Oracle mask, or raise ``ExpressionError``.

    DAX format strings follow the .NET custom format syntax for the masks the
    paginated generator supports, except the standard currency format and the
    single-letter escape, which are refused rather than guessed.
    """
    converted = convert_format_mask(mask)
    if converted is None or converted.net_format.startswith(("C", "%")):
        raise ExpressionError("FORMAT_MASK_NOT_CONVERTED")
    return converted.net_format


def _null_operands(node: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], bool]:
    """Return the operands whose NULL makes a value NULL, and whether it is always NULL."""
    kind = node.get("node")
    if kind == "literal":
        return [], node.get("valueType") == "null"
    if kind == "systemValue":
        return [], False
    if kind == "unary" and node.get("operator") == "negate":
        return _null_operands(_child(node, "operand"))
    if kind == "format":
        return _null_operands(_child(node, "value"))
    if kind == "binary" and (
        node.get("operator") in _ARITHMETIC or node.get("operator") == "modulo"
    ):
        left, left_null = _null_operands(_child(node, "left"))
        right, right_null = _null_operands(_child(node, "right"))
        return left + right, left_null or right_null
    return [node], False


def _null_tests(
    operands: list[Mapping[str, Any]],
    columns: Mapping[str, str],
    parameters: Mapping[str, str],
    *,
    negate: bool,
) -> list[str]:
    tests: list[str] = []
    for operand in operands:
        rendered = _render(operand, columns, parameters, nested=False)
        test = f"NOT ISBLANK({rendered})" if negate else f"ISBLANK({rendered})"
        if test not in tests:
            tests.append(test)
    return tests


def _group(parts: list[str], joiner: str) -> str:
    text = f" {joiner} ".join(parts)
    return f"({text})" if len(parts) > 1 else text


def _comparison(
    symbol: str,
    left_node: Mapping[str, Any],
    right_node: Mapping[str, Any],
    columns: Mapping[str, str],
    parameters: Mapping[str, str],
) -> str:
    left_operands, left_null = _null_operands(left_node)
    right_operands, right_null = _null_operands(right_node)
    if left_null or right_null:
        return "FALSE()"
    left = _render(left_node, columns, parameters, nested=True)
    right = _render(right_node, columns, parameters, nested=True)
    tests = _null_tests(left_operands + right_operands, columns, parameters, negate=True)
    return " && ".join([*tests, f"{left} {symbol} {right}"])


def _not_distinct(
    left_node: Mapping[str, Any],
    right_node: Mapping[str, Any],
    columns: Mapping[str, str],
    parameters: Mapping[str, str],
) -> str:
    left_operands, left_null = _null_operands(left_node)
    right_operands, right_null = _null_operands(right_node)
    if left_null and right_null:
        return "TRUE()"
    if left_null or right_null:
        other = right_operands if left_null else left_operands
        if not other:
            return "FALSE()"
        return " || ".join(_null_tests(other, columns, parameters, negate=False))
    left = _render(left_node, columns, parameters, nested=True)
    right = _render(right_node, columns, parameters, nested=True)
    tests = _null_tests(left_operands + right_operands, columns, parameters, negate=True)
    equal = " && ".join([*tests, f"{left} = {right}"])
    if not left_operands or not right_operands:
        return equal
    both_null = (
        _group(_null_tests(left_operands, columns, parameters, negate=False), "||")
        + " && "
        + _group(_null_tests(right_operands, columns, parameters, negate=False), "||")
    )
    return f"({both_null}) || ({equal})"


def _negate(node: Mapping[str, Any]) -> Mapping[str, Any]:
    kind = node.get("node")
    operator = node.get("operator")
    if kind == "unary" and operator == "not":
        return _child(node, "operand")
    if kind == "binary" and operator in _NEGATED:
        return {**node, "operator": _NEGATED[str(operator)]}
    if kind == "binary" and operator in _LOGICAL:
        return {
            "node": "binary",
            "operator": "or" if operator == "and" else "and",
            "left": _negate(_child(node, "left")),
            "right": _negate(_child(node, "right")),
        }
    if kind == "binary" and operator == "notDistinct":
        return {"node": "unary", "operator": "not", "operand": node}
    if kind == "literal" and node.get("valueType") == "boolean":
        return {**node, "value": node.get("value") is not True}
    if kind == "literal" and node.get("valueType") == "null":
        return node
    raise ExpressionError("FORMULA_EXPRESSION_UNSUPPORTED")


def _mapping(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ExpressionError("FORMULA_EXPRESSION_UNSUPPORTED")
    return value


def _child(node: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    return _mapping(node.get(key))


def _literal(node: Mapping[str, Any]) -> str:
    value_type = node.get("valueType")
    value = node.get("value")
    if value_type == "null":
        return "BLANK()"
    if value_type == "boolean":
        return "TRUE()" if value is True else "FALSE()"
    if value_type == "string":
        return dax_string(str(value))
    if value_type == "number":
        return number_literal(value)
    raise ExpressionError("FORMULA_LITERAL_UNSUPPORTED")


def _modulo(left: str, right: str, divisor: Mapping[str, Any]) -> str:
    """Return Oracle's MOD, which keeps the dividend's sign; DAX's keeps the divisor's."""
    if divisor.get("valueType") == "number" and Decimal(right) != 0:
        return f"SIGN({left}) * MOD(ABS({left}), {right})"
    # Oracle returns the dividend when the divisor is zero; DAX fails.
    return f"IF({right} = 0, {left}, SIGN({left}) * MOD(ABS({left}), ABS({right})))"
