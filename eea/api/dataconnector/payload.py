"""Canonical connector request payload helpers."""

import json
import re
from collections import OrderedDict
from threading import Lock

from Acquisition import aq_base

from eea.api.dataconnector.interfaces import (
    IConnectorDataProvider,
    IFileDataProvider,
)
from eea.api.dataconnector.io_csv import read_csv_headers
from eea.api.dataconnector.utils import parse_positive_int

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
CONTROL_KEYS = frozenset(("p", "nrOfHits"))
SET_OPERATORS = frozenset((None, "in", "nin"))

_ZODB_INITIAL_SERIAL = b"\x00" * 8
_FILE_HEADER_CACHE_MAX = 512
_file_header_cache = OrderedDict()
_file_header_lock = Lock()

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


def _format_serial(serial):
    """Format a ZODB ``_p_serial`` value, ignoring the uncommitted sentinel."""
    if not serial or serial == _ZODB_INITIAL_SERIAL:
        return ""
    try:
        return serial.hex()
    except AttributeError:
        return str(serial)


def context_cache_revision(context):
    """Return a stable revision that changes when provider content is edited."""
    raw = aq_base(context)
    serial = _format_serial(getattr(raw, "_p_serial", None))
    modified = getattr(raw, "modified", None)
    if callable(modified):
        modified = modified()
    modified_str = "" if modified is None else str(modified)
    return ":".join(value for value in (serial, modified_str) if value)


def reset_file_header_cache():
    """Clear the cached CSV header index."""
    with _file_header_lock:
        _file_header_cache.clear()


def _file_header_cache_key(context):
    """Return ``(path, revision)`` for caching CSV headers, or ``None``."""
    revision = context_cache_revision(context)
    if not revision:
        return None
    return "/".join(context.getPhysicalPath()), revision


def _cache_get(key):
    with _file_header_lock:
        cached = _file_header_cache.get(key)
        if cached is not None:
            _file_header_cache.move_to_end(key)
        return cached


def _cache_put(key, headers):
    with _file_header_lock:
        _file_header_cache[key] = headers
        _file_header_cache.move_to_end(key)
        while len(_file_header_cache) > _FILE_HEADER_CACHE_MAX:
            _file_header_cache.popitem(last=False)


def _file_headers(context):
    """Return the CSV column names allowed as filters for a File provider."""
    file_obj = getattr(aq_base(context), "file", None)
    if file_obj is None:
        return frozenset()

    cache_key = _file_header_cache_key(context)
    if cache_key is None:
        return frozenset(read_csv_headers(file_obj))

    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    headers = frozenset(read_csv_headers(file_obj))
    _cache_put(cache_key, headers)
    return headers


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


def _is_allowed_entry(key, value, indexes):
    """Return True when a form entry is valid paging or targets an allowed index."""
    if key in CONTROL_KEYS:
        return parse_positive_int(value) is not None
    index, _, _ = parse_filter_key(key)
    return index in indexes


def _is_allowed_discodata_entry(key, value, declared, has_db_version):
    """Return True when a form entry is allowed for a Discodata provider."""
    if key == "db_version":
        return has_db_version
    return _is_allowed_entry(key, value, declared)


def _json_sort_key(value):
    return json.dumps(value, sort_keys=True)


def _sort_list(values):
    return sorted(values, key=_json_sort_key)


def _is_set_filter(op):
    return op in SET_OPERATORS


def _normalize_form_value(key, value):
    if key in CONTROL_KEYS:
        return parse_positive_int(value)
    _, op, _ = parse_filter_key(key)
    if not _is_set_filter(op):
        return value
    if isinstance(value, list):
        return _sort_list(value)
    if op in ("in", "nin") and isinstance(value, str):
        return _sort_list(value.split(","))
    return value


def cache_identity(payload):
    """Return the normalised cache identity for a canonical payload."""
    form = payload.get("form") or {}
    data_query = payload.get("data_query") or []
    return {
        "data_query": sorted(data_query, key=_json_sort_key),
        "form": {key: _normalize_form_value(key, form[key]) for key in sorted(form)},
    }


def _canonical_discodata(context, merged, body_data_query):
    raw = aq_base(context)
    declared = set(getParameters(getattr(raw, "parameters", None)) or ())
    has_db_version = "DB_VERSION" in (getattr(raw, "sql_query", None) or "")
    form = {
        key: value
        for key, value in merged.items()
        if _is_allowed_discodata_entry(key, value, declared, has_db_version)
    }
    if has_db_version:
        form["db_version"] = merged.get("db_version") or "latest"
    return form, _effective_data_query(context, body_data_query, declared)


def _canonical_file(context, merged, body_data_query):
    headers = _file_headers(context)
    form = {
        key: value
        for key, value in merged.items()
        if _is_allowed_entry(key, value, headers)
    }
    return form, _effective_data_query(context, body_data_query, headers)


def canonical_form(context, query_form=None, body_form=None, data_query=None):
    """Return the allowed ``(form, data_query)`` pair for execution and payload.

    Body form values override URL values. Discodata providers allow declared
    parameters, pagination controls, and ``db_version`` when the SQL uses
    ``DB_VERSION``. File providers allow CSV header columns and pagination
    controls.
    """
    merged = dict(query_form or {})
    merged.update(body_form or {})
    if provider_kind(context) == "connector":
        return _canonical_discodata(context, merged, data_query)
    return _canonical_file(context, merged, data_query)
