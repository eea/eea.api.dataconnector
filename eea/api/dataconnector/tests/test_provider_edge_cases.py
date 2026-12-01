"""Edge cases of the Discodata provider that the outcome table does not reach.

Each test describes the behaviour the provider should have. They drive the
real ``requests`` stack against a local socket where the failure happens on
the wire, because a mocked ``requests.post`` cannot raise what ``requests``
raises after the response headers arrived.
"""

import copy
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
from eea.api.dataconnector.adapter import DataProviderForConnectors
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
    """Serve one HTTP exchange that breaks after the headers were sent.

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
    """A failure while the body downloads belongs to one query, not the endpoint.

    ``requests`` downloads the body inside ``requests.post`` and re-raises a
    read timeout there as ``requests.ConnectionError``, and a truncated body as
    ``requests.exceptions.ChunkedEncodingError``. Neither is a
    ``requests.Timeout``, so both currently land in the generic transport
    branch: 502 and an endpoint-wide breaker.
    """

    env: ClassVar[dict] = {
        "DISCODATA_READ_TIMEOUT": "0.3",
        "DISCODATA_CONNECT_TIMEOUT": "1",
    }

    def _fail_on_the_wire(self, mode):
        with (
            WireServer(mode) as server,
            self.assertRaises(DiscodataProviderError) as caught,
        ):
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


class ClientParametersTest(ProviderTestBase):
    """Pagination sent by one anonymous client must not close a connector.

    ``nrOfHits`` and ``p`` come from the request and are forwarded to
    Discodata unchanged, while the query breaker key only covers the stored
    ``sql_query``. One oversized page therefore opens the circuit for every
    visitor of the same connector on that worker.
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
        with (
            patch(f"{MODULE}.requests.post", side_effect=requests.ReadTimeout("slow")),
            self.assertRaises(GatewayTimeout),
        ):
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


class BreakerKillSwitchTest(ProviderTestBase):
    """Operations can switch the breakers off without a release.

    ``DISCODATA_CIRCUIT_COOLDOWN=0`` is rejected today and falls back to 15
    seconds, so a misbehaving breaker can only be removed by a revert.
    """

    endpoint = "https://discodata.example.com/sql"
    env: ClassVar[dict] = {"DISCODATA_CIRCUIT_COOLDOWN": "0"}

    def test_zero_cooldown_disables_the_breakers(self):
        with (
            patch(
                f"{MODULE}.requests.post",
                side_effect=requests.ConnectionError("down"),
            ),
            self.assertRaises(BadGateway),
        ):
            _ = self._provider(self.endpoint).provided_data

        with patch(f"{MODULE}.requests.post", return_value=ROWS) as post:
            data = self._provider(self.endpoint).provided_data

        self.assertEqual(post.call_count, 1)
        self.assertEqual(data["results"], {"a": [1]})
