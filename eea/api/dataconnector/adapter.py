"""behavior module"""

import json
import logging
import os
import time

import requests
from mo_sql_parsing import format as sql_format
from plone.restapi.types.adapters import DefaultJsonSchemaProvider
from plone.restapi.types.interfaces import IJsonSchemaProvider
from urllib3.exceptions import ProtocolError, ReadTimeoutError
from zope.component import adapter
from zope.interface import Interface, implementer
from zope.publisher.interfaces.browser import IBrowserRequest
from zope.schema.interfaces import IField

from eea.api.dataconnector import breaker
from eea.api.dataconnector.exceptions import (
    BadGateway,
    GatewayTimeout,
    TooManyValuesError,
)
from eea.api.dataconnector.filterkeys import effective_parameters
from eea.api.dataconnector.interfaces import (
    IConnectorDataProvider,
    IDataProvider,
)
from eea.api.dataconnector.payload import CONTROL_KEYS
from eea.api.dataconnector.queryfilter import filteredData
from eea.api.dataconnector.queryparser import combine, getParsedSQLQuery, parseQuery
from eea.api.dataconnector.utils import parse_positive_float, parse_positive_int, timing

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
    return error(f"{reason} on {endpoint}")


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
        raise BadGateway(f"Discodata answered HTTP {req.status_code} on {endpoint}")

    try:
        payload = req.json()
    except ValueError as err:
        _log_failure("Discodata returned invalid JSON", elapsed, endpoint, req.text)
        raise BadGateway(f"Discodata returned invalid JSON on {endpoint}") from err

    if not isinstance(payload, dict):
        _log_failure(
            "Discodata returned an unusable payload",
            elapsed,
            endpoint,
            type(payload).__name__,
        )
        raise BadGateway(f"Discodata returned an unusable payload on {endpoint}")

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
        raise BadGateway(f"Discodata returned unusable results on {endpoint}")

    return raw_rows


def _format_sql(query):
    formatted = sql_format(query)
    if " <> " in formatted:
        formatted = formatted.replace(" <> ", " != ")
    return formatted


def _distinct_page_size(page_size=None):
    if page_size is not None:
        parsed = parse_positive_int(page_size)
        if parsed is None:
            raise ValueError(f"Invalid page_size: {page_size!r}")
        return parsed
    return (
        parse_positive_int(os.environ.get("DISCODATA_DISTINCT_PAGE_SIZE"))
        or DEFAULT_DISTINCT_PAGE_SIZE
    )


def _select_items(parsed):
    raw = parsed.get("select") or parsed.get("select_distinct")
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return [raw]
    return []


def _build_distinct_sql(context, column, db_version="latest"):
    sql_query = getattr(context, "sql_query", None)
    if not sql_query or not sql_query.strip():
        raise ValueError("Connector has no sql_query configured")
    if not column or not isinstance(column, str):
        raise ValueError("Column name is required")

    try:
        parsed = getParsedSQLQuery(context, db_version)
    except Exception as err:
        raise ValueError(f"Could not parse connector SQL: {err}") from err

    if "select" in parsed or "select_distinct" in parsed:
        table = effective_parameters(context).get(column) or ""
        col_expr = combine(table, column)
        alias = None
        for item in _select_items(parsed):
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

    parsed.pop("orderby", None)
    return _format_sql(
        {
            "select_distinct": {"value": column},
            "from": {"value": parsed, "name": "_distinct_src"},
            "orderby": {"value": column},
        }
    )


def distinct_column_values(
    context, column, *, page_size=None, max_values=None, db_version="latest"
):
    """Return sorted distinct non-empty string values of ``column`` for a connector.

    Runs the connector's unfiltered SQL reduced to ``SELECT DISTINCT`` and
    paged until a short page, reusing the Discodata timeouts and breakers.
    Raises on transport errors, non-2xx, malformed answers, Discodata error
    answers, empty results, or exceeding ``max_values``.
    """
    endpoint = getattr(context, "endpoint_url", None)
    if not endpoint:
        raise ValueError("Connector has no endpoint_url configured")
    size = _distinct_page_size(page_size)
    if max_values is not None and parse_positive_int(max_values) is None:
        raise ValueError(f"Invalid max_values: {max_values!r}")

    formatted_query = _build_distinct_sql(context, column, db_version=db_version)
    values = set()
    page = 1

    while True:
        data = {"query": formatted_query, "p": page, "nrOfHits": size}
        identity = _query_identity(formatted_query, data)
        req, elapsed = _post(endpoint, identity, data)
        rows = _rows(req, elapsed, endpoint)
        if rows is None:
            raise BadGateway(f"Discodata reported errors on {endpoint}")

        before = len(values)
        for row in rows:
            raw = row.get(column)
            if raw is None:
                continue
            value = str(raw)
            if not value:
                continue
            values.add(value)
            if max_values is not None and len(values) > max_values:
                raise TooManyValuesError(
                    f"Distinct values for {column!r} exceeded cap of {max_values}"
                )

        if len(rows) < size or (before > 0 and len(values) == before):
            break
        page += 1

    if not values:
        raise BadGateway(f"Discodata returned no values for {column!r} on {endpoint}")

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
        query = sql.get("query")

        if "where" in query and conditions:
            query["where"] = {"and": conditions + [query["where"]]}
        elif "where" not in query and len(conditions) > 1:
            query["where"] = {"and": conditions}
        elif len(conditions) == 1:
            query["where"] = conditions[0]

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
            return {"results": {}, "metadata": metadata}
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
