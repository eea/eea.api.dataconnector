"""Edge cases of the Discodata provider that the outcome table does not reach.

Each test describes the behaviour the provider should have. They drive the
real ``requests`` stack against a local socket where the failure happens on
the wire, because a mocked ``requests.post`` cannot raise what ``requests``
raises after the response headers arrived.
"""

import copy
import logging
import os
import socket
import threading
import time
import unittest
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

import requests
from plone.registry.interfaces import IRegistry
from zope.component import provideUtility
from zope.component.testing import setUp as componentSetUp
from zope.component.testing import tearDown as componentTearDown

from eea.api.dataconnector import breaker
from eea.api.dataconnector.adapter import (
    DataProviderForConnectors,
    _query_identity,
)
from eea.api.dataconnector.exceptions import (
    BadGateway,
    DiscodataProviderError,
    GatewayTimeout,
)

MODULE = "eea.api.dataconnector.adapter"
README = "Connector documentation"
SLOW_SQL = "SELECT * FROM slow_table"
OTHER_SQL = "SELECT * FROM other_table"
SQL = {
    "conditions": [],
    "data_query": [],
    "form": {},
    "query": {"select": "*", "from": "t"},
}


def _discodata_env(overrides):
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("DISCODATA_")
    }
    env.update(overrides)
    return env


def _parsed_sql(form=None):
    sql = copy.deepcopy(SQL)
    sql["form"] = dict(form or {})
    return sql


class RegistryStub(dict):
    """Minimal registry utility for query filter lookups."""


class FakeResponse:
    """Minimal stand-in for a successful requests response."""

    status_code = 200
    text = ""

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


ROWS = FakeResponse({"results": [{"a": 1}]})


class WireServer:
    """Serve one HTTP exchange that breaks before or after the headers are sent.

    ``abort`` drops the connection after reading the request with no answer.
    ``stall`` keeps the socket open without sending the rest of the body, so
    the client hits its read timeout while it downloads the body. ``truncate``
    closes the socket before the announced ``Content-Length`` was sent.
    """

    def __init__(self, mode):
        self.mode = mode
        self.release = threading.Event()
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.sock.settimeout(5)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/sql"
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn:
            conn.recv(65536)
            if self.mode == "abort":
                return
            conn.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 100000\r\n\r\n"
                b'{"results": [{"a": 1},'
            )
            if self.mode == "stall":
                self.release.wait(5)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.release.set()
        self.thread.join(5)
        self.sock.close()


class ProviderTestBase(unittest.TestCase):
    """Component registry, clean breakers and a controlled environment."""

    env: ClassVar[dict] = {}

    def setUp(self):
        componentSetUp()
        provideUtility(RegistryStub(), IRegistry)
        self.addCleanup(componentTearDown)
        breaker.reset()
        self.addCleanup(breaker.reset)
        environ = patch.dict(os.environ, _discodata_env(self.env), clear=True)
        environ.start()
        self.addCleanup(environ.stop)
        self.forms = {}
        parser = patch(f"{MODULE}.parseQuery", side_effect=self._parse)
        parser.start()
        self.addCleanup(parser.stop)

    def _parse(self, context, request):
        return _parsed_sql(self.forms.get(id(request)))

    def _provider(self, endpoint_url, sql_query=SLOW_SQL, form=None):
        context = SimpleNamespace(
            sql_query=sql_query,
            endpoint_url=endpoint_url,
            readme=README,
        )
        request = object()
        self.forms[id(request)] = form
        return DataProviderForConnectors(context, request)


class BodyPhaseFailureTest(ProviderTestBase):
    """A failure after connecting belongs to one query, not the endpoint.

    A body that stalls raises ``GatewayTimeout`` and a truncated body or
    aborted exchange raises ``BadGateway``; each opens only the statement's
    circuit.
    """

    env: ClassVar[dict] = {
        "DISCODATA_READ_TIMEOUT": "0.3",
        "DISCODATA_CONNECT_TIMEOUT": "1",
    }

    def _fail_on_the_wire(self, mode):
        server_cm = WireServer(mode)
        with server_cm as server, self.assertRaises(DiscodataProviderError) as caught:
            _ = self._provider(server.url).provided_data
        return server.url, caught.exception

    def test_body_read_timeout_is_a_gateway_timeout(self):
        _, error = self._fail_on_the_wire("stall")

        self.assertIsInstance(error, GatewayTimeout)

    def test_body_read_timeout_opens_only_the_query_breaker(self):
        endpoint, _ = self._fail_on_the_wire("stall")

        with patch(f"{MODULE}.requests.post", return_value=ROWS) as post:
            with self.assertRaises(GatewayTimeout):
                _ = self._provider(endpoint, sql_query=SLOW_SQL).provided_data
            data = self._provider(endpoint, sql_query=OTHER_SQL).provided_data

        self.assertEqual(post.call_count, 1)
        self.assertEqual(data["results"], {"a": [1]})

    def test_truncated_body_keeps_other_queries_on_the_endpoint(self):
        endpoint, error = self._fail_on_the_wire("truncate")
        self.assertIsInstance(error, BadGateway)

        with patch(f"{MODULE}.requests.post", return_value=ROWS) as post:
            data = self._provider(endpoint, sql_query=OTHER_SQL).provided_data

        self.assertEqual(post.call_count, 1)
        self.assertEqual(data["results"], {"a": [1]})

    def test_aborted_exchange_keeps_other_queries_on_the_endpoint(self):
        endpoint, error = self._fail_on_the_wire("abort")
        self.assertIsInstance(error, BadGateway)

        with patch(f"{MODULE}.requests.post", return_value=ROWS) as post:
            data = self._provider(endpoint, sql_query=OTHER_SQL).provided_data

        self.assertEqual(post.call_count, 1)
        self.assertEqual(data["results"], {"a": [1]})


class ClientParametersTest(ProviderTestBase):
    """Pagination sent by one anonymous client must not close a connector.

    The query breaker identity includes ``p`` and ``nrOfHits``, so an
    oversized page opens only its own circuit and leaves regular pages open.
    """

    endpoint = "https://discodata.example.com/sql"

    def _post(self, endpoint, data, timeout):
        if int(data.get("nrOfHits") or 0) > 10000:
            raise requests.ReadTimeout("oversized page")
        return ROWS

    def test_oversized_page_does_not_block_regular_pages(self):
        with patch(f"{MODULE}.requests.post", side_effect=self._post) as post:
            with self.assertRaises(GatewayTimeout):
                _ = self._provider(
                    self.endpoint, form={"nrOfHits": 10000000}
                ).provided_data

            data = self._provider(
                self.endpoint, form={"nrOfHits": 10, "p": 1}
            ).provided_data

        self.assertEqual(post.call_count, 2)
        self.assertEqual(data["results"], {"a": [1]})


class FilteredStatementTest(ProviderTestBase):
    """Every filter variant of one statement shares a single circuit.

    A virtual page asks for its own entity, so the formatted WHERE differs per
    page while the stored statement stays the same.
    """

    endpoint = "https://discodata.example.com/sql"

    def _parse(self, context, request):
        sql = copy.deepcopy(SQL)
        entity = (self.forms.get(id(request)) or {}).get("site_id")
        sql["form"] = {"site_id": entity}
        sql["query"] = {
            "select": "*",
            "from": "t",
            "where": {"eq": ["site_id", entity]},
        }
        return sql

    def test_entity_filters_share_one_circuit(self):
        slow = patch(
            f"{MODULE}.requests.post", side_effect=requests.ReadTimeout("slow")
        )
        with slow as post:
            with self.assertRaises(GatewayTimeout):
                _ = self._provider(self.endpoint, form={"site_id": "A"}).provided_data
            with self.assertRaises(GatewayTimeout):
                _ = self._provider(self.endpoint, form={"site_id": "B"}).provided_data

        self.assertEqual(post.call_count, 1)


class HalfOpenTest(ProviderTestBase):
    """After the cooldown, one request probes Discodata while the rest fail fast.

    Without a half-open state every request that arrives after the cooldown
    goes upstream at once. With a read timeout longer than the cooldown, a
    hanging Discodata pins the whole thread pool again on every cycle.
    """

    endpoint = "https://discodata.example.com/sql"
    env: ClassVar[dict] = {"DISCODATA_CIRCUIT_COOLDOWN": "0.2"}
    concurrency = 4

    def test_only_one_probe_after_the_cooldown(self):
        slow = patch(
            f"{MODULE}.requests.post", side_effect=requests.ReadTimeout("slow")
        )
        with slow, self.assertRaises(GatewayTimeout):
            _ = self._provider(self.endpoint).provided_data
        time.sleep(0.25)

        barrier = threading.Barrier(self.concurrency)
        probing = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        upstream_calls = []

        def hanging_post(endpoint, data, timeout):
            with lock:
                upstream_calls.append(endpoint)
                probing.set()
            release.wait(5)
            return ROWS

        def visit():
            barrier.wait(5)
            try:
                _ = self._provider(self.endpoint).provided_data
            except DiscodataProviderError:
                pass

        with patch(f"{MODULE}.requests.post", side_effect=hanging_post):
            visitors = [threading.Thread(target=visit) for _ in range(self.concurrency)]
            for visitor in visitors:
                visitor.start()
            self.assertTrue(probing.wait(5))
            time.sleep(0.1)
            with lock:
                calls_while_probing = len(upstream_calls)
            release.set()
            for visitor in visitors:
                visitor.join(5)

        self.assertEqual(calls_while_probing, 1)


class ProbeHoldTest(ProviderTestBase):
    """A running probe holds its circuit, however long the call takes."""

    endpoint = "https://discodata.example.com/sql"
    env: ClassVar[dict] = {"DISCODATA_CIRCUIT_COOLDOWN": "0.1"}

    def test_probe_outliving_the_cooldown_blocks_new_requests(self):
        slow = patch(
            f"{MODULE}.requests.post", side_effect=requests.ReadTimeout("slow")
        )
        with slow, self.assertRaises(GatewayTimeout):
            _ = self._provider(self.endpoint).provided_data
        time.sleep(0.15)

        probing = threading.Event()
        release = threading.Event()
        upstream_calls = []

        def hanging_post(endpoint, data, timeout):
            upstream_calls.append(endpoint)
            probing.set()
            release.wait(5)
            return ROWS

        def visit():
            try:
                _ = self._provider(self.endpoint).provided_data
            except DiscodataProviderError:
                pass

        with patch(f"{MODULE}.requests.post", side_effect=hanging_post):
            probe = threading.Thread(target=visit)
            probe.start()
            self.assertTrue(probing.wait(5))
            time.sleep(0.25)
            with self.assertRaises(GatewayTimeout):
                _ = self._provider(self.endpoint).provided_data
            release.set()
            probe.join(5)

        self.assertEqual(upstream_calls, [self.endpoint])

    def test_request_during_probe_reports_probe_in_flight(self):
        identity = _query_identity(SLOW_SQL, {})
        key = breaker._query_key(self.endpoint, identity)
        now = time.monotonic()
        breaker._query_circuits[key] = (
            now - 1.0,
            GatewayTimeout,
            (object(), now + 120.0),
        )

        with self.assertRaises(GatewayTimeout) as caught:
            _ = self._provider(self.endpoint).provided_data

        message = str(caught.exception)
        self.assertIn(
            "Discodata query probe in flight, retry shortly",
            message,
        )
        self.assertNotIn(self.endpoint, message)
        self.assertNotIn("120", message)


class ProbeOwnershipTest(ProviderTestBase):
    """A call blocked by its statement must not consume the endpoint probe."""

    endpoint = "https://discodata.example.com/sql"

    def test_open_statement_keeps_the_endpoint_probe(self):
        identity = _query_identity(SLOW_SQL, {})
        breaker._endpoint_circuits[self.endpoint] = (
            time.monotonic() - 1.0,
            GatewayTimeout,
            None,
        )
        breaker._query_circuits[breaker._query_key(self.endpoint, identity)] = (
            time.monotonic() + 60.0,
            GatewayTimeout,
            None,
        )

        with patch(f"{MODULE}.requests.post", return_value=ROWS) as post:
            with self.assertRaises(GatewayTimeout):
                _ = self._provider(self.endpoint).provided_data
            data = self._provider(self.endpoint, sql_query=OTHER_SQL).provided_data

        self.assertEqual(post.call_count, 1)
        self.assertEqual(data["results"], {"a": [1]})


class ProbeReleaseTest(ProviderTestBase):
    """A call that fails before Discodata releases its statement probe."""

    endpoint = "https://discodata.example.com/sql"

    def _open_statement(self):
        identity = _query_identity(SLOW_SQL, {})
        key = breaker._query_key(self.endpoint, identity)
        breaker._query_circuits[key] = (
            time.monotonic() - 1.0,
            GatewayTimeout,
            None,
        )
        return key

    def test_connect_failure_releases_the_statement_probe(self):
        key = self._open_statement()
        down = patch(
            f"{MODULE}.requests.post", side_effect=requests.ConnectTimeout("down")
        )

        with down, self.assertRaises(GatewayTimeout):
            _ = self._provider(self.endpoint).provided_data

        self.assertNotIn(key, breaker._query_circuits)
        self.assertEqual(list(breaker._endpoint_circuits), [self.endpoint])

    def test_unexpected_failure_releases_the_statement_probe(self):
        key = self._open_statement()
        broken = patch(f"{MODULE}.requests.post", side_effect=ValueError("boom"))

        with broken, self.assertRaises(ValueError):
            _ = self._provider(self.endpoint).provided_data

        self.assertNotIn(key, breaker._query_circuits)


class ProbeLogTest(ProviderTestBase):
    """A probe that fails re-opens its circuit without a second opened log."""

    endpoint = "https://discodata.example.com/sql"

    def test_failed_probe_does_not_log_a_new_circuit(self):
        identity = _query_identity(SLOW_SQL, {})
        key = breaker._query_key(self.endpoint, identity)
        now = time.monotonic()
        breaker._query_circuits[key] = (
            now - 1.0,
            GatewayTimeout,
            (object(), now + 60.0),
        )
        records = []
        handler = logging.Handler()
        handler.emit = records.append
        logger = logging.getLogger("eea.api.dataconnector.breaker")
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)

        breaker.trip_query(self.endpoint, identity)

        self.assertEqual(records, [])

    def test_closing_logs_info_only_when_circuit_was_open(self):
        records = []
        handler = logging.Handler()
        handler.emit = records.append
        logger = logging.getLogger("eea.api.dataconnector.breaker")
        previous_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        self.addCleanup(logger.setLevel, previous_level)
        self.addCleanup(logger.removeHandler, handler)

        breaker.record_endpoint(self.endpoint)
        breaker.record_success(self.endpoint, "id")
        self.assertEqual(records, [])

        breaker.trip_endpoint(self.endpoint)
        breaker.trip_query(self.endpoint, "id")
        records.clear()

        breaker.record_endpoint(self.endpoint)
        breaker.record_endpoint(self.endpoint)
        breaker.record_success(self.endpoint, "id")
        breaker.record_success(self.endpoint, "id")

        self.assertEqual(
            [(r.levelno, r.getMessage()) for r in records],
            [
                (logging.INFO, f"Discodata circuit closed for {self.endpoint}"),
                (logging.INFO, f"Discodata circuit closed for {self.endpoint} query"),
            ],
        )


class QueryIdentityTest(unittest.TestCase):
    """The breaker identity normalizes paging the way Discodata receives it."""

    def test_paging_values_are_normalized(self):
        self.assertEqual(
            _query_identity("SELECT * FROM t", {"nrOfHits": 10}),
            _query_identity("SELECT * FROM t", {"nrOfHits": "10"}),
        )
        self.assertEqual(
            _query_identity("SELECT * FROM t", {}),
            _query_identity("SELECT * FROM t", {"p": ""}),
        )


class BreakerKillSwitchTest(ProviderTestBase):
    """``DISCODATA_CIRCUIT_COOLDOWN=0`` disables the breakers."""

    endpoint = "https://discodata.example.com/sql"
    env: ClassVar[dict] = {"DISCODATA_CIRCUIT_COOLDOWN": "0"}

    def test_zero_cooldown_disables_the_breakers(self):
        down = patch(
            f"{MODULE}.requests.post", side_effect=requests.ConnectionError("down")
        )
        with down, self.assertRaises(BadGateway):
            _ = self._provider(self.endpoint).provided_data

        with patch(f"{MODULE}.requests.post", return_value=ROWS) as post:
            data = self._provider(self.endpoint).provided_data

        self.assertEqual(post.call_count, 1)
        self.assertEqual(data["results"], {"a": [1]})
