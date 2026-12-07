"""Filter-key and declared-parameter parsing helpers."""

import re

from Acquisition import aq_base, aq_inner, aq_parent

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


def _is_virtual_context(context):
    return bool(getattr(aq_base(context), "is_virtual", False))


def virtual_id_parameter(context):
    """Return ``virtual_id_parameter`` from context or its parent on virtual pages."""
    param = getattr(aq_base(context), "virtual_id_parameter", None)
    if not param and _is_virtual_context(context):
        parent = aq_parent(aq_inner(context))
        if parent is not None:
            param = getattr(aq_base(parent), "virtual_id_parameter", None)
    return param if isinstance(param, str) and param else None


def effective_parameters(context):
    """Return declared ``{param: table}`` plus any implicit virtual ID parameter."""
    parameters = getParameters(getattr(aq_base(context), "parameters", None)) or {}
    virtual_param = virtual_id_parameter(context)
    if virtual_param and virtual_param not in parameters:
        parameters[virtual_param] = ""
    return parameters


def effective_required_parameters(context):
    """Return required parameters, making ``virtual_id_parameter`` required on virtual pages."""
    required = list(getattr(aq_base(context), "required_parameters", None) or ())
    if _is_virtual_context(context):
        virtual_param = virtual_id_parameter(context)
        if virtual_param and virtual_param not in required:
            required.append(virtual_param)
    return required
