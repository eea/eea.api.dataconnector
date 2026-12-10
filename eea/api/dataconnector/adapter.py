"""behavior module"""

import json
import logging
import math
import os
import time

import requests
from Acquisition import aq_base
from mo_sql_parsing import format as sql_format
from urllib3.exceptions import ProtocolError, ReadTimeoutError
from zope.component import adapter
from zope.interface import implementer
from zope.interface import Interface
from zope.schema.interfaces import IField
from zope.publisher.interfaces.browser import IBrowserRequest
from plone.restapi.types.interfaces import IJsonSchemaProvider
from plone.restapi.types.adapters import DefaultJsonSchemaProvider
from eea.api.dataconnector.interfaces import (
    IConnectorDataProvider,
    IDataProvider,
)
from eea.api.dataconnector.filterkeys import effective_parameters
from eea.api.dataconnector.payload import CONTROL_KEYS
from eea.api.dataconnector.utils import parse_positive_float, parse_positive_int, timing
from eea.api.dataconnector.queryparser import (
    buildConditions,
    combine,
    getParsedSQLQuery,
    parseQuery,
    require_parsed_sql,
)
from eea.api.dataconnector.queryfilter import filteredData
from eea.api.dataconnector import breaker
from eea.api.dataconnector.exceptions import (
    BadGateway,
    GatewayTimeout,
    TooManyValuesError,
)

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_READ_TIMEOUT = 30.0
DEFAULT_DISTINCT_PAGE_SIZE = 10000
_LOG_DETAIL_LIMIT = 300


def _log_failure(reason, elapsed, endpoint, detail):
    """Log one upstream failure with its elapsed time and a bounded detail."""
    logger.error(
        "%s after %.3fs on %s: %s",
        reason,
        elapsed,
        endpoint,
        str(detail or "")[:_LOG_DETAIL_LIMIT],
    )


def _paging(form, name):
    """Return one paging value as it is sent upstream, or None."""
    return parse_positive_int(form.get(name))


def _query_identity(sql_query, form):
    """Return the breaker identity of one statement and its paging.

    The filters stay out of the key: a virtual page builds a different WHERE
    for every entity, so one circuit has to cover all of them. The paging is
    part of the key because the page size decides how much is asked upstream.
    """
    return json.dumps([sql_query, _paging(form, "p"), _paging(form, "nrOfHits")])


_BODY_ERRORS = (
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
)


def _classify(err):
    """Return ``(endpoint_wide, error_cls)``: only failed connects trip the endpoint."""
    cause = err.args[0] if err.args else None
    if isinstance(err, requests.ConnectTimeout):
        return True, GatewayTimeout
    if isinstance(err, requests.Timeout) or isinstance(cause, ReadTimeoutError):
        return False, GatewayTimeout
    if isinstance(err, _BODY_ERRORS) or isinstance(cause, ProtocolError):
        return False, BadGateway
    return True, BadGateway


def _trip(endpoint, identity, endpoint_wide, error):
    if endpoint_wide:
        breaker.trip_endpoint(endpoint, error)
        return
    breaker.record_endpoint(endpoint)
    breaker.trip_query(endpoint, identity, error)


def _get_discodata_timeouts():
    """Return the effective connect and read timeouts for Discodata."""
    shared = os.environ.get("DISCODATA_TIMEOUT")
    connect = parse_positive_float(
        os.environ.get("DISCODATA_CONNECT_TIMEOUT"),
        parse_positive_float(shared, DEFAULT_CONNECT_TIMEOUT),
    )
    read_timeout = parse_positive_float(
        os.environ.get("DISCODATA_READ_TIMEOUT"),
        parse_positive_float(shared, DEFAULT_READ_TIMEOUT),
    )
    return connect, read_timeout


def _transport_error(err, started, endpoint, identity):
    endpoint_wide, error = _classify(err)
    reason = (
        "Discodata timeout" if error is GatewayTimeout else "Discodata request failed"
    )
    _log_failure(reason, time.monotonic() - started, endpoint, err)
    _trip(endpoint, identity, endpoint_wide, error)
    return error(reason)


def _record_answer(endpoint, identity, status):
    breaker.record_endpoint(endpoint)
    if status >= 500:
        breaker.trip_query(endpoint, identity, BadGateway)
        return
    breaker.record_success(endpoint, identity)


def _post(endpoint, identity, data):
    """POST under the breakers; return the answer and the seconds it took."""
    connect, read = _get_discodata_timeouts()
    with breaker.guard(endpoint, identity):
        started = time.monotonic()
        try:
            req = requests.post(endpoint, data, timeout=(connect, read))
        except requests.RequestException as err:
            raise _transport_error(err, started, endpoint, identity) from err
        elapsed = time.monotonic() - started
        _record_answer(endpoint, identity, req.status_code)
    return req, elapsed


def _rows(req, elapsed, endpoint):
    """Return usable answer rows, or None for an ``{"errors": ...}`` answer."""
    if not 200 <= req.status_code < 300:
        _log_failure(
            f"Discodata answered HTTP {req.status_code}",
            elapsed,
            endpoint,
            req.text,
        )
        raise BadGateway(f"Discodata answered HTTP {req.status_code}")

    try:
        payload = req.json()
    except ValueError as err:
        _log_failure("Discodata returned invalid JSON", elapsed, endpoint, req.text)
        raise BadGateway("Discodata returned invalid JSON") from err

    if not isinstance(payload, dict):
        _log_failure(
            "Discodata returned an unusable payload",
            elapsed,
            endpoint,
            type(payload).__name__,
        )
        raise BadGateway("Discodata returned an unusable payload")

    sql_errors = payload.get("errors")
    if sql_errors:
        logger.warning(
            "Discodata reported errors after %.3fs on %s: %s",
            elapsed,
            endpoint,
            sql_errors,
        )
        return None

    raw_rows = payload.get("results")
    if raw_rows is None:
        return []

    if not isinstance(raw_rows, list) or not all(
        isinstance(row, dict) for row in raw_rows
    ):
        _log_failure(
            "Discodata returned unusable results",
            elapsed,
            endpoint,
            type(raw_rows).__name__,
        )
        raise BadGateway("Discodata returned unusable results")

    return raw_rows


def _apply_where(query, conditions):
    if not conditions:
        return
    if "where" in query:
        query["where"] = {"and": conditions + [query["where"]]}
    elif len(conditions) > 1:
        query["where"] = {"and": conditions}
    else:
        query["where"] = conditions[0]


def _format_sql(query):
    formatted = sql_format(query)
    if " <> " in formatted:
        formatted = formatted.replace(" <> ", " != ")
    return formatted


def _distinct_page_size():
    return (
        parse_positive_int(os.environ.get("DISCODATA_DISTINCT_PAGE_SIZE"))
        or DEFAULT_DISTINCT_PAGE_SIZE
    )


def _stored_non_id_filters(context, column):
    raw = aq_base(context)
    stored = getattr(raw, "data_query", None) or ()
    excluded = {column} | set(getattr(raw, "virtual_derived_parameters", None) or ())
    return [
        row
        for row in stored
        if isinstance(row, dict) and row.get("i") and row.get("i") not in excluded
    ]


def _format_distinct_value(raw):
    if isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
        return str(int(raw))
    return str(raw)


def _warn_undeclared_filters(context, filters, declared):
    if not filters:
        return
    undeclared = sorted({row["i"] for row in filters if row["i"] not in declared})
    if undeclared:
        target = (
            "/".join(context.getPhysicalPath())
            if hasattr(context, "getPhysicalPath")
            else getattr(context, "endpoint_url", "")
        )
        logger.warning(
            "Ignoring undeclared stored filter(s) %s during distinct refresh on %s",
            ", ".join(undeclared),
            target,
        )


def _build_distinct_sql(context, column, filters=None):
    try:
        parsed = getParsedSQLQuery(context, "latest")
    except Exception as err:
        raise ValueError(f"Could not parse connector SQL: {err}") from err
    parsed = require_parsed_sql(parsed)

    declared = effective_parameters(context)
    _warn_undeclared_filters(context, filters, declared)

    is_select = "select" in parsed or "select_distinct" in parsed
    has_group = "groupby" in parsed or "having" in parsed
    # Compound queries (e.g. UNION) apply stored filters on the outer derived
    # table where inner table qualifiers are out of scope.
    filter_params = declared if is_select else dict.fromkeys(declared, "")
    conditions = (
        buildConditions(context, filters, parameters=filter_params) if filters else []
    )

    # Rewrite plain SELECTs in place because wrapping a `SELECT *` join in a
    # derived table fails in SQL Server on duplicate column names; wrap grouped
    # or compound queries (e.g. GROUP BY, HAVING, UNION) as a derived table.
    if is_select and not has_group:
        _apply_where(parsed, conditions)
        raw_select = parsed.get("select") or parsed.get("select_distinct")
        if isinstance(raw_select, list):
            select_items = raw_select
        elif isinstance(raw_select, dict):
            select_items = [raw_select]
        else:
            select_items = []
        table = declared.get(column) or ""
        col_expr = combine(table, column)
        alias = None
        for item in select_items:
            if isinstance(item, dict) and item.get("name") == column:
                col_expr = item["value"]
                alias = column
                break
        for key in ("select", "select_distinct", "top", "limit", "offset"):
            parsed.pop(key, None)
        select_spec = {"value": col_expr}
        if alias:
            select_spec["name"] = alias
        parsed["select_distinct"] = select_spec
        parsed["orderby"] = {"value": col_expr}
        return _format_sql(parsed)

    if is_select:
        _apply_where(parsed, conditions)
    parsed.pop("orderby", None)
    outer = {
        "select_distinct": {"value": column},
        "from": {"value": parsed, "name": "_distinct_src"},
        "orderby": {"value": column},
    }
    if not is_select:
        _apply_where(outer, conditions)
    return _format_sql(outer)


def distinct_column_values(context, column, max_values=None, filters=None):
    """Return sorted distinct non-empty string values of ``column`` for a connector."""
    endpoint = getattr(context, "endpoint_url", None)
    if not endpoint:
        raise ValueError("Connector has no endpoint_url configured")
    size = _distinct_page_size()
    if filters is None:
        filters = _stored_non_id_filters(context, column)

    formatted_query = _build_distinct_sql(context, column, filters=filters)
    values = set()
    page = 1

    while True:
        data = {"query": formatted_query, "p": page, "nrOfHits": size}
        identity = _query_identity(formatted_query, data)
        req, elapsed = _post(endpoint, identity, data)
        rows = _rows(req, elapsed, endpoint)
        if rows is None:
            raise BadGateway("Discodata reported errors")

        known_before = len(values)
        for row in rows:
            raw = row.get(column)
            if raw is None:
                continue
            value = _format_distinct_value(raw)
            if not value:
                continue
            values.add(value)
            if max_values is not None and len(values) > max_values:
                raise TooManyValuesError(
                    f"Distinct values for {column!r} exceeded cap of {max_values}"
                )

        if not rows or len(values) == known_before:
            break
        page += 1

    if not values:
        logger.warning(
            "Discodata returned no values for %r on %s",
            column,
            endpoint,
        )
        raise BadGateway(f"Discodata returned no values for {column!r}")

    return sorted(values)


@adapter(IConnectorDataProvider, IBrowserRequest)
@implementer(IDataProvider)
class DataProviderForConnectors:
    """data provider for connectors"""

    def __init__(self, context, request):
        self.context = context
        self.request = request

    def _get_metadata(self):
        """_get_metadata."""
        return {"readme": self.context.readme}

    @timing
    def _get_data(self):
        """_get_data."""
        data = {}
        metadata = self._get_metadata()
        sql = parseQuery(self.context, self.request)

        if not sql:
            return {"results": {}, "metadata": metadata}

        conditions = sql.get("conditions")
        data_query = sql.get("data_query")
        form = sql.get("form")
        query = require_parsed_sql(sql.get("query"))

        _apply_where(query, conditions)

        data["query"] = _format_sql(query)

        for key in sorted(CONTROL_KEYS):
            value = _paging(form, key)
            if value is not None:
                data[key] = value

        endpoint = self.context.endpoint_url
        identity = _query_identity(self.context.sql_query, form)
        req, elapsed = _post(endpoint, identity, data)
        rows = _rows(req, elapsed, endpoint)
        if rows is None:
            return {
                "results": {},
                "metadata": {**metadata, "discodata_errors": True},
            }
        return {
            "results": filteredData(rows, data_query),
            "metadata": metadata,
        }

    def _provided_data(self):
        """provided data"""
        if not self.context.sql_query:
            return {"results": {}, "metadata": self._get_metadata()}
        return self._get_data()

    @property
    def provided_data(self):
        """provided data"""
        return self._provided_data()


@adapter(IField, Interface, Interface)
@implementer(IJsonSchemaProvider)
class DataQueryJsonSchemaProvider(DefaultJsonSchemaProvider):
    """Schema provider for DataQuery"""

    def get_type(self):
        """return type of object"""
        return "array"
