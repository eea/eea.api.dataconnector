"""behavior module"""

import json
import logging
import os
import time

import requests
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
from eea.api.dataconnector.utils import parse_positive_float, timing
from eea.api.dataconnector.queryparser import parseQuery
from eea.api.dataconnector.queryfilter import filteredData
from eea.api.dataconnector import breaker
from eea.api.dataconnector.exceptions import BadGateway, GatewayTimeout

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_READ_TIMEOUT = 30.0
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
    value = form.get(name)
    return str(value) if value else None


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

        formatted_query = sql_format(query)
        if " <> " in formatted_query:
            formatted_query = formatted_query.replace(" <> ", " != ")

        data["query"] = formatted_query

        if form.get("p"):
            data["p"] = form.get("p")

        if form.get("nrOfHits"):
            data["nrOfHits"] = form.get("nrOfHits")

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

    # TO DO: persistent caching, periodical refresh, etc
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
