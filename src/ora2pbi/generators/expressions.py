"""Render CRD expressions and Oracle format masks for Power BI paginated reports.

The CRD stores a target-neutral expression tree; paginated reports use Visual
Basic expressions. Only the node vocabulary documented in
``docs/common-report-definition.md`` is rendered; anything else raises
``ExpressionError`` with a reason code so the caller can show a placeholder.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any


class ExpressionError(ValueError):
    """An expression or mask that this generator cannot render faithfully."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass(frozen=True)
class FormatMask:
    """A .NET format string, and whether it only approximates the Oracle mask."""

    net_format: str
    approximate: bool = False


_MAX_EXPONENT = 300
_PLAIN_NUMBER = re.compile(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
# Control characters except tab, and Unicode's own line separators.
_LINE_BREAK_CHARACTERS = r"\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029"
_LINE_BREAKS = re.compile(f"([{_LINE_BREAK_CHARACTERS}])")
_VB_STRING_BREAKS = re.compile(rf"([\u201c\u201d\uff02{_LINE_BREAK_CHARACTERS}])")
# NULL tests and MOD repeat their operands, so nested ones double in length at every level.
MAX_EXPRESSION_LENGTH = 32_767
_ARITHMETIC = {"add": "+", "subtract": "-", "multiply": "*", "divide": "/", "modulo": "Mod"}
_COMPARISONS = {"eq": "=", "neq": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_LOGICAL = {"and": "AndAlso", "or": "OrElse"}
_NEGATED = {"eq": "neq", "neq": "eq", "gt": "lte", "gte": "lt", "lt": "gte", "lte": "gt"}
# SYSDATE and friends are evaluated by the report server, not the database. In
# the Power BI service Globals!ExecutionTime is UTC, which callers record as a finding.
_SYSTEM_VALUES = {
    "sysdate": "Globals!ExecutionTime",
    "currentDate": "Globals!ExecutionTime",
    "currentTimestamp": "Globals!ExecutionTime",
    "systemTimestamp": "Globals!ExecutionTime",
}


def render_expression(
    node: Mapping[str, Any],
    fields: Mapping[str, str],
    parameters: Mapping[str, str],
) -> str:
    """Return a paginated-report expression, including the leading ``=``.

    ``fields`` maps CRD column trace IDs to RDL field names in the current
    dataset; ``parameters`` maps CRD parameter trace IDs to report parameters.
    Comparisons keep SQL's NULL semantics. Visual Basic evaluates every
    argument of ``IIf`` and ``Switch``, so a division that Oracle evaluates
    only on a selected branch raises ``FORMULA_CONDITIONAL_DIVISION``.
    """
    return "=" + _render(node, fields, parameters, nested=False, lazy=False)


def uses_approximate_mask(node: Any) -> bool:
    """Return whether any TO_CHAR mask in an expression tree is only approximated."""
    if isinstance(node, Mapping):
        if node.get("node") == "format":
            mask = convert_format_mask(str(node.get("mask", "")))
            if mask is not None and mask.approximate:
                return True
        return any(uses_approximate_mask(value) for value in node.values())
    if isinstance(node, list):
        return any(uses_approximate_mask(value) for value in node)
    return False


def uses_system_value(node: Any) -> bool:
    """Return whether an expression tree reads the server clock."""
    if isinstance(node, Mapping):
        if node.get("node") == "systemValue":
            return True
        return any(uses_system_value(value) for value in node.values())
    if isinstance(node, list):
        return any(uses_system_value(value) for value in node)
    return False


def _render(
    node: Mapping[str, Any],
    fields: Mapping[str, str],
    parameters: Mapping[str, str],
    *,
    nested: bool,
    lazy: bool,
) -> str:
    """Render one node; ``lazy`` marks a position that Oracle evaluates only when needed."""
    text = _render_node(node, fields, parameters, nested=nested, lazy=lazy)
    if len(text) > MAX_EXPRESSION_LENGTH:
        raise ExpressionError("FORMULA_TOO_COMPLEX")
    return text


def _render_node(
    node: Mapping[str, Any],
    fields: Mapping[str, str],
    parameters: Mapping[str, str],
    *,
    nested: bool,
    lazy: bool,
) -> str:
    kind = node.get("node")
    if kind == "literal":
        return _literal(node)
    if kind == "column":
        name = fields.get(str(node.get("ref")))
        if name is None:
            raise ExpressionError("FORMULA_REFERENCE_NOT_IN_DATASET")
        return f"Fields!{name}.Value"
    if kind == "parameter":
        name = parameters.get(str(node.get("ref")))
        if name is None:
            raise ExpressionError("FORMULA_PARAMETER_NOT_CONVERTED")
        return f"Parameters!{name}.Value"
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
                _COMPARISONS[operator], left_node, right_node, fields, parameters, lazy
            )
        elif operator == "notDistinct":
            rendered = _not_distinct(left_node, right_node, fields, parameters, lazy)
        else:
            symbol = _ARITHMETIC.get(operator) or _LOGICAL.get(operator)
            if symbol is None:
                raise ExpressionError("FORMULA_OPERATOR_UNSUPPORTED")
            if lazy and operator in {"divide", "modulo"}:
                raise ExpressionError("FORMULA_CONDITIONAL_DIVISION")
            left = _render(left_node, fields, parameters, nested=True, lazy=lazy)
            right = _render(right_node, fields, parameters, nested=True, lazy=lazy)
            rendered = f"{left} {symbol} {right}"
        if rendered in {"True", "False"}:
            return rendered
        return f"({rendered})" if nested else rendered
    if kind == "unary":
        operand = _child(node, "operand")
        if node.get("operator") == "negate":
            return "-" + _render(operand, fields, parameters, nested=True, lazy=lazy)
        if node.get("operator") != "not":
            raise ExpressionError("FORMULA_OPERATOR_UNSUPPORTED")
        if operand.get("node") == "binary" and operand.get("operator") == "notDistinct":
            # DECODE matching is never unknown, so a plain Not is exact.
            return "Not " + _render(operand, fields, parameters, nested=True, lazy=lazy)
        return _render(_negate(operand), fields, parameters, nested=nested, lazy=lazy)
    if kind == "function":
        arguments = node.get("arguments")
        if node.get("name") not in {"nvl", "coalesce"} or not isinstance(arguments, list):
            raise ExpressionError("FORMULA_FUNCTION_UNSUPPORTED")
        if len(arguments) < 2:
            raise ExpressionError("FORMULA_FUNCTION_UNSUPPORTED")
        rendered_arguments = [
            _render(_mapping(argument), fields, parameters, nested=False, lazy=lazy or index > 0)
            for index, argument in enumerate(arguments)
        ]
        result = rendered_arguments[-1]
        for index in range(len(arguments) - 2, -1, -1):
            # A sum with an empty operand is NULL in Oracle but a number in Visual Basic, so
            # the operands are tested, not the result.
            operands, always_null = _null_operands(_mapping(arguments[index]))
            if always_null:
                continue
            argument = rendered_arguments[index]
            tests = _null_tests(operands, fields, parameters, lazy or index > 0, negate=False)
            if not tests:
                result = argument
                continue
            condition = " OrElse ".join(tests)
            result = f"IIf({condition}, {result}, {argument})"
        return result
    if kind == "case":
        branches = node.get("branches")
        if not isinstance(branches, list) or not branches:
            raise ExpressionError("FORMULA_EXPRESSION_UNSUPPORTED")
        parts: list[str] = []
        for index, branch in enumerate(branches):
            branch_node = _mapping(branch)
            when = _child(branch_node, "when")
            then = _child(branch_node, "then")
            # Oracle evaluates the first condition always, and the rest only as needed.
            parts.append(_render(when, fields, parameters, nested=False, lazy=lazy or index > 0))
            parts.append(_render(then, fields, parameters, nested=False, lazy=True))
        otherwise = node.get("else")
        if otherwise is not None:
            parts.append("True")
            parts.append(_render(_mapping(otherwise), fields, parameters, nested=False, lazy=True))
        # Switch returns Nothing when no condition matches, as SQL CASE and
        # DECODE return NULL without an ELSE.
        return f"Switch({', '.join(parts)})"
    if kind == "format":
        mask = convert_format_mask(str(node.get("mask", "")))
        if mask is None:
            raise ExpressionError("FORMAT_MASK_NOT_CONVERTED")
        value = _render(_child(node, "value"), fields, parameters, nested=False, lazy=lazy)
        return f"Format({value}, {vb_string(mask.net_format)})"
    raise ExpressionError("FORMULA_EXPRESSION_UNSUPPORTED")


def _null_operands(node: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], bool]:
    """Return the operands whose NULL makes a value NULL, and whether it is always NULL.

    Oracle arithmetic and TO_CHAR return NULL for a NULL operand. Visual Basic
    treats Nothing as zero instead, so NULL is tested on these operands rather
    than on the computed value.
    """
    kind = node.get("node")
    if kind == "literal":
        return [], node.get("valueType") == "null"
    if kind == "systemValue":
        return [], False
    if kind == "unary" and node.get("operator") == "negate":
        return _null_operands(_child(node, "operand"))
    if kind == "format":
        return _null_operands(_child(node, "value"))
    if kind == "binary" and node.get("operator") in _ARITHMETIC:
        left, left_null = _null_operands(_child(node, "left"))
        right, right_null = _null_operands(_child(node, "right"))
        return left + right, left_null or right_null
    return [node], False


def _null_tests(
    operands: list[Mapping[str, Any]],
    fields: Mapping[str, str],
    parameters: Mapping[str, str],
    lazy: bool,
    *,
    negate: bool,
) -> list[str]:
    tests: list[str] = []
    for operand in operands:
        rendered = _render(operand, fields, parameters, nested=False, lazy=lazy)
        test = f"Not IsNothing({rendered})" if negate else f"IsNothing({rendered})"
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
    fields: Mapping[str, str],
    parameters: Mapping[str, str],
    lazy: bool,
) -> str:
    """Render a SQL comparison, which is never true when either side is NULL."""
    left_operands, left_null = _null_operands(left_node)
    right_operands, right_null = _null_operands(right_node)
    if left_null or right_null:
        return "False"
    left = _render(left_node, fields, parameters, nested=True, lazy=lazy)
    right = _render(right_node, fields, parameters, nested=True, lazy=lazy)
    tests = _null_tests(left_operands + right_operands, fields, parameters, lazy, negate=True)
    return " AndAlso ".join([*tests, f"{left} {symbol} {right}"])


def _not_distinct(
    left_node: Mapping[str, Any],
    right_node: Mapping[str, Any],
    fields: Mapping[str, str],
    parameters: Mapping[str, str],
    lazy: bool,
) -> str:
    """Render DECODE's match: equal values, or NULL on both sides."""
    left_operands, left_null = _null_operands(left_node)
    right_operands, right_null = _null_operands(right_node)
    if left_null and right_null:
        return "True"
    if left_null or right_null:
        other = right_operands if left_null else left_operands
        if not other:
            return "False"
        return " OrElse ".join(_null_tests(other, fields, parameters, lazy, negate=False))
    left = _render(left_node, fields, parameters, nested=True, lazy=lazy)
    right = _render(right_node, fields, parameters, nested=True, lazy=lazy)
    tests = _null_tests(left_operands + right_operands, fields, parameters, lazy, negate=True)
    equal = " AndAlso ".join([*tests, f"{left} = {right}"])
    if not left_operands or not right_operands:
        return equal
    both_null = (
        _group(_null_tests(left_operands, fields, parameters, lazy, negate=False), "OrElse")
        + " AndAlso "
        + _group(_null_tests(right_operands, fields, parameters, lazy, negate=False), "OrElse")
    )
    return f"({both_null}) OrElse ({equal})"


def _negate(node: Mapping[str, Any]) -> Mapping[str, Any]:
    """Push a SQL NOT inwards, so every comparison keeps SQL's NULL semantics.

    NOT of an unknown comparison is still unknown, which a Visual Basic Not of
    False would turn into True; the negated comparison stays false instead.
    """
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
        return "Nothing"
    if value_type == "boolean":
        return "True" if value is True else "False"
    if value_type == "string":
        return vb_string(str(value))
    if value_type == "number":
        return number_literal(value)
    raise ExpressionError("FORMULA_LITERAL_UNSUPPORTED")


def number_literal(value: object) -> str:
    """Return a formula's numeric literal as plain digits, for Visual Basic and DAX."""
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ExpressionError("FORMULA_LITERAL_UNSUPPORTED") from exc
    # Written out in full, a large exponent would become a huge string of zeros.
    if not number.is_finite() or abs(number.adjusted()) > _MAX_EXPONENT:
        raise ExpressionError("FORMULA_LITERAL_UNSUPPORTED")
    # Both languages need a leading digit: Oracle's .5 becomes 0.5.
    text = format(number, "f") if "e" in str(value).casefold() else str(value)
    if text.startswith("."):
        return "0" + text
    return "-0" + text[1:] if text.startswith("-.") else text


def plain_number(value: str) -> str | None:
    """Return report text as a number that is safe to write into code, or None.

    ``float`` accepts text such as ``nan`` and ``1_000``, which is not a number in Visual
    Basic or Power Query, so only ordinary decimal notation passes.
    """
    text = value.strip()
    if not _PLAIN_NUMBER.fullmatch(text):
        return None
    try:
        return number_literal(text.removeprefix("+"))
    except ExpressionError:
        return None


def _joined(value: str, breaks: re.Pattern[str], function: str) -> str:
    """Return a string literal, joining in by code each character ``breaks`` captures."""
    parts: list[str] = []
    for text in breaks.split(value):
        if breaks.fullmatch(text):
            parts.append(f"{function}({ord(text)})")
        elif text:
            parts.append('"' + text.replace('"', '""') + '"')
    if not parts:
        return '""'
    return parts[0] if len(parts) == 1 else "(" + " & ".join(parts) + ")"


def vb_string(value: str) -> str:
    """Return a Visual Basic string literal for any text.

    Visual Basic also ends a string at a curly or full-width quotation mark or a line
    break, so those characters cannot be written inside the quotes.
    """
    return _joined(value, _VB_STRING_BREAKS, "ChrW")


def dax_string(value: str) -> str:
    """Return a DAX string literal; a line break would end the line in a TMDL file."""
    return _joined(value, _LINE_BREAKS, "UNICHAR")


_DATE_TOKENS = (
    ("HH24", "HH"),
    ("HH12", "hh"),
    ("MONTH", "MMMM"),
    ("RRRR", "yyyy"),
    ("YYYY", "yyyy"),
    ("DAY", "dddd"),
    ("MON", "MMM"),
    ("HH", "hh"),
    ("YY", "yy"),
    ("RR", "yy"),
    ("MM", "MM"),
    ("MI", "mm"),
    ("SS", "ss"),
    ("DD", "dd"),
    ("DY", "ddd"),
    ("AM", "tt"),
    ("PM", "tt"),
)
# Elements whose Oracle output case follows the mask's case (MON gives JAN);
# .NET always uses the culture's casing (Jan).
_CASED_DATE_TOKENS = {"MONTH", "MON", "DAY", "DY"}
_UNPADDED = {"dd": "d", "MM": "M", "HH": "H", "hh": "h", "mm": "m", "ss": "s"}
_DATE_SEPARATORS = {"-": "-", " ": " ", ".": ".", ",": ",", "/": "\\/", ":": "\\:"}
_NUMBER_MASK = re.compile(
    r"^(?P<fm>FM)?(?P<currency>[L$])?(?P<integer>[90N](?:[90NG,]*[90N])?)?"
    r"(?:(?P<decimal>[D.])(?P<fraction>[90N]+))?$"
)


def convert_format_mask(mask: str) -> FormatMask | None:
    """Return the .NET format string for a common Oracle number or date mask.

    Unsupported masks return ``None`` so the caller can keep the value
    unformatted and record a finding instead of guessing.
    """
    text = mask.strip()
    if not text:
        return None
    number = _number_mask(text.upper())
    if number is not None:
        return number
    return _date_mask(text)


def _number_mask(mask: str) -> FormatMask | None:
    match = _NUMBER_MASK.fullmatch(mask)
    if match is None or not (match.group("integer") or match.group("fraction")):
        return None
    # Oracle Reports' N prints a digit without padding, which .NET writes as #.
    integer = match.group("integer") or ""
    fraction = (match.group("fraction") or "").replace("N", "9")
    # Oracle always prints the digit positions from the leftmost 0 onwards.
    first_zero = integer.find("0")
    characters: list[str] = []
    for index, character in enumerate(integer):
        if character in "G,":
            characters.append(",")
        else:
            characters.append("0" if 0 <= first_zero <= index else "#")
    net_integer = "".join(characters)
    if not fraction and "0" not in net_integer:
        # Oracle prints 0 for zero with an all-9 integer mask; .NET would print nothing.
        last = net_integer.rfind("#")
        net_integer = net_integer[:last] + "0" + net_integer[last + 1 :]
    # .NET groups digits by the culture's group size, Oracle where the mask says.
    segments = re.split(r"[G,]", integer)
    approximate = len(segments) > 1 and any(len(segment) != 3 for segment in segments[1:])
    fill_mode = match.group("fm") is not None
    if fill_mode and "9" in fraction:
        # FM drops trailing zeros, as # does, but Oracle keeps the point: 10 gives "10.".
        approximate = True
    net_fraction = "".join("#" if fill_mode and digit == "9" else "0" for digit in fraction)
    net = net_integer + ("." + net_fraction if fraction else "")
    currency = match.group("currency")
    if currency == "$":
        net = "$" + net
    elif currency == "L":
        # L is the NLS currency symbol; the report's language supplies it instead.
        return FormatMask(f"C{len(fraction)}", approximate=True)
    return FormatMask(net, approximate=approximate)


def _date_mask(mask: str) -> FormatMask | None:
    output: list[str] = []
    approximate = False
    fill_mode = False
    has_element = False
    index = 0
    upper = mask.upper()
    while index < len(mask):
        if upper.startswith("FM", index):
            fill_mode = not fill_mode
            index += 2
            continue
        if mask[index] == '"':
            end = mask.find('"', index + 1)
            if end < 0:
                return None
            literal = mask[index + 1 : end].replace("'", "")
            if _LINE_BREAKS.search(literal):
                return None
            output.append(f"'{literal}'" if literal else "")
            index = end + 1
            continue
        if mask[index] in _DATE_SEPARATORS:
            output.append(_DATE_SEPARATORS[mask[index]])
            index += 1
            continue
        token = next((item for item in _DATE_TOKENS if upper.startswith(item[0], index)), None)
        if token is None:
            return None
        source, target = token
        has_element = True
        if source in _CASED_DATE_TOKENS and mask[index : index + len(source)] != source.title():
            approximate = True
        if fill_mode:
            target = _UNPADDED.get(target, target)
        output.append(target)
        index += len(source)
    if not has_element:
        return None
    net = "".join(output)
    # .NET reads a lone character as a standard format ("d" is the short date),
    # so a single custom specifier needs a "%" prefix.
    return FormatMask(f"%{net}" if len(net) == 1 else net, approximate=approximate)
