"""Filter-key and declared-parameter parsing helpers."""

import re

FILTER_OPERATORS = (
    "gt",
    "gte",
    "lt",
    "lte",
    "eq",
    "ne",
    "in",
    "nin",
    "like",
    "not_like",
)
FILTER_TYPES = ("int", "float")

_OPS_PATTERN = "|".join(FILTER_OPERATORS)
_TYPES_PATTERN = "|".join(FILTER_TYPES)
_FILTER_KEY_RE = re.compile(
    rf"(?P<index>.+?)(?:\[(?P<op>{_OPS_PATTERN})\]|:(?P<type>{_TYPES_PATTERN}))*",
    re.DOTALL,
)


def parse_filter_key(expression):
    """Split a ``name[op]:type`` or ``name:type[op]`` key into ``(index, op, type)``."""
    match = _FILTER_KEY_RE.fullmatch(expression)
    if not match:
        return expression, None, None
    return match.group("index"), match.group("op"), match.group("type")


def _parse_declared_parameter(row):
    parts = row.split("*")
    if len(parts) == 1:
        return row, ""
    if len(parts) == 2:
        return parts[1], parts[0]
    return None, None


def getParameters(params_expression):
    """Parse ``table*param`` declarations into ``{param: table}``."""
    if not params_expression:
        return None
    parameters = {}
    for row in params_expression:
        param, table = _parse_declared_parameter(row)
        if param:
            parameters[param] = table
    return parameters
