"""Canonical connector request payload helpers."""

import json
import logging
import re
from contextlib import contextmanager

from Acquisition import aq_base

from eea.api.dataconnector.filterkeys import (
    effective_parameters,
    parse_filter_key,
    virtual_id_parameter,
)
from eea.api.dataconnector.providers import file_headers, provider_kind
from eea.api.dataconnector.utils import BoundedCache, parse_positive_int

logger = logging.getLogger(__name__)

CONTROL_KEYS = frozenset(("p", "nrOfHits"))
SET_OPERATORS = frozenset(("in", "nin"))

_DB_VERSION_RE = re.compile(r"[A-Za-z0-9_]+")
_ENDPOINT_REQUEST_ATTR = "_connector_data_endpoint"
_FILTER_CONTROL_KEYS = CONTROL_KEYS | frozenset(("db_version",))
_WARNED_DROPS_MAX = 2048
_warned_drops = BoundedCache(_WARNED_DROPS_MAX)


def is_endpoint_request(request):
    """Return True while executing an explicit ``@connector-data`` service request."""
    return bool(getattr(request, _ENDPOINT_REQUEST_ATTR, False))


@contextmanager
def endpoint_request_scope(request, is_endpoint):
    """Mark ``request`` as an endpoint call for downstream query canonicalization."""
    if not is_endpoint:
        yield
        return
    previous = getattr(request, _ENDPOINT_REQUEST_ATTR, None)
    try:
        setattr(request, _ENDPOINT_REQUEST_ATTR, True)
    except AttributeError:
        yield
        return
    try:
        yield
    finally:
        if previous is None:
            delattr(request, _ENDPOINT_REQUEST_ATTR)
        else:
            setattr(request, _ENDPOINT_REQUEST_ATTR, previous)


def _stored_data_query(context):
    stored = getattr(aq_base(context), "data_query", None)
    return list(stored) if stored else []


def reset_warned_drops():
    _warned_drops.clear()


def _is_expand_key(key):
    return key == "expand" or key.startswith("expand.")


def _dropped_form_name(key):
    if _is_expand_key(key):
        return None
    return parse_filter_key(key)[0]


def _virtual_filter_rules(context, is_endpoint):
    """Return ``(is_virtual_ctx, pinned_param, drop_param, stored)``."""
    vparam = virtual_id_parameter(context)
    if not vparam:
        return False, None, None, []
    stored = _stored_data_query(context)
    if getattr(aq_base(context), "is_virtual", False):
        has_row = any(_row_index(row) == vparam for row in stored)
        return True, (vparam if has_row else None), None, stored
    return True, None, (vparam if is_endpoint else None), stored


def _form_filter_indexes(form):
    return frozenset(
        parse_filter_key(key)[0] for key in form if key not in _FILTER_CONTROL_KEYS
    )


def _merge_virtual_data_query(stored, allowed, drop_param=None, form_indexes=()):
    by_index = {}
    for row in allowed:
        by_index.setdefault(_row_index(row), []).append(row)

    merged = []
    seen = set()
    for row in stored:
        index = _row_index(row)
        if index in by_index:
            if index not in seen:
                merged.extend(by_index[index])
                seen.add(index)
        elif index != drop_param and index not in form_indexes:
            merged.append(row)

    for row in allowed:
        index = _row_index(row)
        if index not in seen:
            merged.extend(by_index[index])
            seen.add(index)

    return merged


def _partition_form(merged, predicate, pinned_param=None):
    form = {}
    dropped = set()
    for key, value in merged.items():
        if pinned_param and parse_filter_key(key)[0] == pinned_param:
            continue
        if predicate(key, value):
            form[key] = value
            continue
        name = _dropped_form_name(key)
        if name:
            dropped.add(name)
    return form, dropped


def _row_index(row):
    if not isinstance(row, dict):
        return None
    index = row.get("i")
    return str(index) if index else None


def _partition_data_query(
    context,
    body_data_query,
    allowed_indexes,
    *,
    is_virtual_ctx=False,
    pinned_param=None,
    drop_param=None,
    stored=(),
    form_indexes=(),
):
    allowed = []
    dropped = set()
    for row in body_data_query or ():
        index = _row_index(row)
        if pinned_param and index == pinned_param:
            continue
        if index and index in allowed_indexes:
            allowed.append(row)
            continue
        if index:
            dropped.add(index)
    if is_virtual_ctx:
        return (
            _merge_virtual_data_query(
                stored, allowed, drop_param=drop_param, form_indexes=form_indexes
            ),
            dropped,
        )
    return allowed or _stored_data_query(context), dropped


def _is_allowed_entry(key, value, indexes):
    if key in CONTROL_KEYS:
        return parse_positive_int(value) is not None
    index, _, _ = parse_filter_key(key)
    return index in indexes


def _is_valid_db_version(value):
    return isinstance(value, str) and bool(_DB_VERSION_RE.fullmatch(value))


def _is_allowed_discodata_entry(key, value, declared, has_db_version):
    if key == "db_version":
        return has_db_version and _is_valid_db_version(value)
    return _is_allowed_entry(key, value, declared)


def _json_sort_key(value):
    return json.dumps(value, sort_keys=True)


def _sort_list(values):
    return sorted(values, key=_json_sort_key)


def _normalize_form_value(key, value):
    if key in CONTROL_KEYS:
        return parse_positive_int(value)
    _, op, _ = parse_filter_key(key)
    if isinstance(value, list) and (op is None or op in SET_OPERATORS):
        return _sort_list(value)
    if isinstance(value, str) and op in SET_OPERATORS:
        return _sort_list(value.split(","))
    return value


def cache_identity(payload):
    """Return the normalised cache identity for a canonical payload."""
    form = payload.get("form") or {}
    data_query = payload.get("data_query") or []
    return {
        "data_query": _sort_list(data_query),
        "form": {key: _normalize_form_value(key, form[key]) for key in sorted(form)},
    }


def _canonicalize(
    context, merged, body_data_query, is_allowed, allowed_indexes, is_endpoint=False
):
    is_virtual_ctx, pinned_param, drop_param, stored = _virtual_filter_rules(
        context, is_endpoint
    )
    form, dropped_form = _partition_form(merged, is_allowed, pinned_param=pinned_param)
    data_query, dropped_rows = _partition_data_query(
        context,
        body_data_query,
        allowed_indexes,
        is_virtual_ctx=is_virtual_ctx,
        pinned_param=pinned_param,
        drop_param=drop_param,
        stored=stored,
        form_indexes=_form_filter_indexes(form) if is_virtual_ctx else (),
    )
    return form, data_query, frozenset(dropped_form | dropped_rows)


def _canonical_discodata(context, merged, body_data_query, is_endpoint=False):
    raw = aq_base(context)
    declared = set(effective_parameters(context))
    has_db_version = "DB_VERSION" in (getattr(raw, "sql_query", None) or "")
    form, data_query, dropped = _canonicalize(
        context,
        merged,
        body_data_query,
        lambda key, value: _is_allowed_discodata_entry(
            key, value, declared, has_db_version
        ),
        declared,
        is_endpoint=is_endpoint,
    )
    if has_db_version:
        form["db_version"] = form.get("db_version") or "latest"
    return form, data_query, dropped


def _canonical_file(context, merged, body_data_query, is_endpoint=False):
    headers = file_headers(context)
    return _canonicalize(
        context,
        merged,
        body_data_query,
        lambda key, value: _is_allowed_entry(key, value, headers),
        headers,
        is_endpoint=is_endpoint,
    )


def _merge_forms(query_form=None, body_form=None):
    merged = dict(query_form or {})
    merged.update(body_form or {})
    return merged


def canonicalize_request(
    context, query_form=None, body_form=None, data_query=None, *, is_endpoint=False
):
    """Return ``(form, data_query, dropped)`` for execution, cache key, and logging."""
    merged = _merge_forms(query_form, body_form)
    if provider_kind(context) == "connector":
        return _canonical_discodata(
            context, merged, data_query, is_endpoint=is_endpoint
        )
    return _canonical_file(context, merged, data_query, is_endpoint=is_endpoint)


def echo_payload(payload, query_form=None, body_form=None):
    """Return a copy of ``payload`` whose ``form`` always carries ``db_version``."""
    raw = _merge_forms(query_form, body_form).get("db_version")
    form = dict(payload.get("form") or {})
    form["db_version"] = raw if _is_valid_db_version(raw) else "latest"
    return {**payload, "form": form}


def _result_columns(context, results):
    if provider_kind(context) != "connector" or not isinstance(results, dict):
        return frozenset()
    return frozenset(results.keys()) - CONTROL_KEYS


def log_dropped_names(context, context_path, dropped, results):
    """Warn once per ``(path, name)`` on result-column drops; debug other drops."""
    if not dropped:
        return
    columns = _result_columns(context, results)
    for name in sorted(dropped - columns):
        logger.debug(
            "connector-data dropped request parameter %s on %s",
            name,
            context_path,
        )
    for name in sorted(dropped & columns):
        if _warned_drops.add_once((context_path, name)):
            logger.warning(
                "connector-data dropped undeclared filter %s "
                "matching a result column on %s",
                name,
                context_path,
            )
