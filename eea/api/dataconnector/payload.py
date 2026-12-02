"""Canonical connector request payload helpers."""

import re

from Acquisition import aq_base

from eea.api.dataconnector.interfaces import (
    IConnectorDataProvider,
    IFileDataProvider,
)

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
DISCODATA_CONTROL_KEYS = frozenset(("p", "nrOfHits"))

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
    """Split an optional ``table*param`` declaration into ``(param, table)``."""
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


def provider_kind(context):
    """Return ``'file'``, ``'connector'``, or ``None`` for context."""
    has_file = getattr(aq_base(context), "file", None) is not None
    is_file = IFileDataProvider.providedBy(context)
    is_connector = IConnectorDataProvider.providedBy(context)
    if is_file and has_file:
        return "file"
    if is_connector:
        return "connector"
    if is_file:
        return "file"
    return None


def _stored_data_query(context):
    """Return the provider's stored ``data_query`` list if present."""
    stored = getattr(aq_base(context), "data_query", None)
    return list(stored) if stored else []


def _effective_data_query(context, body_data_query, allowed_indexes=None):
    """Return allowed request ``data_query`` rows, or stored provider rows."""
    rows = list(body_data_query or ())
    if allowed_indexes is not None:
        rows = [
            row
            for row in rows
            if isinstance(row, dict) and row.get("i") in allowed_indexes
        ]
    return rows or _stored_data_query(context)


def _is_allowed_discodata_key(key, declared, has_db_version):
    """Return True when a form key is allowed for a Discodata provider."""
    if key in DISCODATA_CONTROL_KEYS:
        return True
    if key == "db_version":
        return has_db_version
    index, _, _ = parse_filter_key(key)
    return index in declared


def _canonical_discodata(context, merged, body_data_query):
    raw = aq_base(context)
    declared = set(getParameters(getattr(raw, "parameters", None)) or ())
    has_db_version = "DB_VERSION" in (getattr(raw, "sql_query", None) or "")
    form = {
        key: value
        for key, value in merged.items()
        if _is_allowed_discodata_key(key, declared, has_db_version)
    }
    if has_db_version:
        form["db_version"] = merged.get("db_version") or "latest"
    return form, _effective_data_query(context, body_data_query, declared)


def _canonical_legacy(context, merged, body_data_query):
    form = {
        key: value
        for key, value in merged.items()
        if key != "expand" and not key.startswith("expand.")
    }
    form["db_version"] = form.get("db_version") or "latest"
    return form, _effective_data_query(context, body_data_query)


def canonical_form(context, query_form=None, body_form=None, data_query=None):
    """Return the allowed ``(form, data_query)`` pair for execution and payload.

    Body form values override URL values. Discodata providers allow only
    declared parameters, pagination controls, and ``db_version`` when the SQL
    references ``DB_VERSION``.
    """
    merged = dict(query_form or {})
    merged.update(body_form or {})
    if provider_kind(context) == "connector":
        return _canonical_discodata(context, merged, data_query)
    return _canonical_legacy(context, merged, data_query)
