"""Tests for distinct_column_values in eea.api.dataconnector.adapter."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import requests

from eea.api.dataconnector import breaker
from eea.api.dataconnector.adapter import distinct_column_values
from eea.api.dataconnector.exceptions import BadGateway, GatewayTimeout

ADAPTER_POST = "eea.api.dataconnector.adapter.requests.post"
ENDPOINT = "https://discodata.eea.europa.eu/sql"


class FakeResponse:
    """Minimal requests.Response stand-in."""

    def __init__(self, status_code=200, payload=None, text="", json_error=None):
        self.status_code = status_code
        self.payload = payload
        self.text = text
        self.json_error = json_error

    def json(self):
        if self.json_error is not None:
            raise self.json_error
        return self.payload


def _connector(
    sql_query="SELECT * FROM [BISE].[DB_VERSION].[species] WHERE active = 1",
    endpoint_url=ENDPOINT,
    parameters=None,
    data_query=None,
):
    return SimpleNamespace(
        sql_query=sql_query,
        endpoint_url=endpoint_url,
        parameters=list(parameters or []),
        data_query=data_query,
    )


class TestDistinctColumnValues(unittest.TestCase):
    """Verify paged distinct-value loading and failure classification."""

    def setUp(self):
        breaker.reset()

    def tearDown(self):
        breaker.reset()

    def test_pages_until_empty_page_even_when_upstream_caps_page_size(self):
        ctx = _connector()
        pages = [
            FakeResponse(payload={"results": [{"id_eunis": 2000}, {"id_eunis": 1435}]}),
            FakeResponse(payload={"results": [{"id_eunis": 3000}]}),
            FakeResponse(payload={"results": []}),
        ]
        calls = []

        def fake_post(endpoint, data=None, timeout=None):
            calls.append((endpoint, dict(data), timeout))
            return pages[len(calls) - 1]

        # Request 10 per page while Discodata caps at 2: must keep paging until empty.
        env = patch.dict(os.environ, {"DISCODATA_DISTINCT_PAGE_SIZE": "10"})
        with patch(ADAPTER_POST, side_effect=fake_post), env:
            values = distinct_column_values(ctx, "id_eunis")

        self.assertEqual(values, ["1435", "2000", "3000"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][0], ENDPOINT)
        self.assertEqual([c[1]["p"] for c in calls], [1, 2, 3])
        self.assertEqual([c[1]["nrOfHits"] for c in calls], [10, 10, 10])
        self.assertEqual(
            calls[0][1]["query"],
            "SELECT DISTINCT id_eunis FROM BISE.latest.species "
            "WHERE active = 1 ORDER BY id_eunis",
        )

    def test_stops_when_page_adds_no_new_values(self):
        ctx = _connector()
        pages = [
            FakeResponse(payload={"results": [{"id_eunis": "A"}, {"id_eunis": "B"}]}),
            FakeResponse(payload={"results": [{"id_eunis": "A"}, {"id_eunis": "B"}]}),
        ]
        calls = []

        def fake_post(endpoint, data=None, timeout=None):
            calls.append(dict(data))
            return pages[len(calls) - 1]

        env = patch.dict(os.environ, {"DISCODATA_DISTINCT_PAGE_SIZE": "2"})
        with patch(ADAPTER_POST, side_effect=fake_post), env:
            values = distinct_column_values(ctx, "id_eunis")

        self.assertEqual(values, ["A", "B"])
        self.assertEqual([c["p"] for c in calls], [1, 2])

    def test_uses_table_qualifier_from_declared_parameters_and_handles_union(self):
        joined = _connector(
            sql_query=(
                "SELECT s.id_eunis, s.name FROM species s JOIN habitat h ON s.id = h.id"
            ),
            parameters=["s*id_eunis"],
        )
        union_ctx = _connector(
            sql_query=(
                "SELECT a.site_code FROM sites_a a "
                "UNION SELECT b.site_code FROM sites_b b"
            ),
        )
        queries = []

        def fake_post(endpoint, data=None, timeout=None):
            queries.append(data["query"])
            if data["p"] > 1:
                return FakeResponse(payload={"results": []})
            key = "id_eunis" if "species" in data["query"] else "site_code"
            return FakeResponse(payload={"results": [{key: "X1"}]})

        with patch(ADAPTER_POST, side_effect=fake_post):
            self.assertEqual(distinct_column_values(joined, "id_eunis"), ["X1"])
            self.assertEqual(distinct_column_values(union_ctx, "site_code"), ["X1"])

        self.assertIn("SELECT DISTINCT s.id_eunis FROM species AS s", queries[0])
        self.assertIn("ORDER BY s.id_eunis", queries[0])
        self.assertIn("SELECT DISTINCT site_code FROM (", queries[2])
        self.assertIn("ORDER BY site_code", queries[2])

    def test_raises_on_discodata_errors_answer(self):
        ctx = _connector()
        post = patch(
            ADAPTER_POST,
            return_value=FakeResponse(payload={"errors": ["Invalid column"]}),
        )
        with post, self.assertRaises(BadGateway) as caught:
            distinct_column_values(ctx, "id_eunis")
        self.assertNotIn(ENDPOINT, str(caught.exception))

    def test_raises_on_empty_result_or_only_nulls(self):
        ctx = _connector()
        for payload in (
            {"results": []},
            {"results": [{"id_eunis": None}, {"id_eunis": ""}]},
        ):
            with self.subTest(payload=payload):
                post = patch(ADAPTER_POST, return_value=FakeResponse(payload=payload))
                with post, self.assertRaises(BadGateway) as caught:
                    distinct_column_values(ctx, "id_eunis")
                self.assertNotIn(ENDPOINT, str(caught.exception))

    def test_raises_on_transport_timeout_non_2xx_and_malformed_answers(self):
        ctx = _connector()
        cases = [
            ("timeout", requests.ReadTimeout("timed out"), GatewayTimeout),
            ("http_500", FakeResponse(status_code=500, text="boom"), BadGateway),
            (
                "invalid_json",
                FakeResponse(text="not json", json_error=ValueError("bad json")),
                BadGateway,
            ),
            ("non_dict_payload", FakeResponse(payload=["bad"]), BadGateway),
            (
                "non_list_results",
                FakeResponse(payload={"results": "bad"}),
                BadGateway,
            ),
        ]
        for label, outcome, expected_exc in cases:
            with self.subTest(case=label):
                breaker.reset()
                if isinstance(outcome, Exception):
                    patcher = patch(ADAPTER_POST, side_effect=outcome)
                else:
                    patcher = patch(ADAPTER_POST, return_value=outcome)
                with patcher, self.assertRaises(expected_exc) as caught:
                    distinct_column_values(ctx, "id_eunis")
                self.assertNotIn(ENDPOINT, str(caught.exception))

    def test_connection_error_trips_endpoint_breaker(self):
        ctx = _connector()
        with patch(
            ADAPTER_POST, side_effect=requests.ConnectionError("refused")
        ) as mock_post:
            with self.assertRaises(BadGateway):
                distinct_column_values(ctx, "id_eunis")
            with self.assertRaises(BadGateway):
                distinct_column_values(ctx, "id_eunis")

        self.assertEqual(mock_post.call_count, 1)

    def test_enforces_max_values_and_stops_paging_early(self):
        ctx = _connector()
        pages = [
            FakeResponse(payload={"results": [{"id_eunis": "1"}, {"id_eunis": "2"}]}),
            FakeResponse(payload={"results": [{"id_eunis": "3"}, {"id_eunis": "4"}]}),
            FakeResponse(payload={"results": [{"id_eunis": "5"}]}),
        ]
        calls = []

        def fake_post(endpoint, data=None, timeout=None):
            calls.append(dict(data))
            return pages[len(calls) - 1]

        post = patch(ADAPTER_POST, side_effect=fake_post)
        env = patch.dict(os.environ, {"DISCODATA_DISTINCT_PAGE_SIZE": "2"})
        with post, env, self.assertRaises(ValueError):
            distinct_column_values(ctx, "id_eunis", max_values=3)

        self.assertEqual(len(calls), 2)

    def test_missing_sql_or_endpoint_raises_value_error_without_calling_discodata(self):
        with patch(ADAPTER_POST) as mock_post:
            for bad_sql in ("", "   ", "SELECT 1; SELECT 2"):
                with self.assertRaises(ValueError):
                    distinct_column_values(_connector(sql_query=bad_sql), "id_eunis")
            with self.assertRaises(ValueError):
                distinct_column_values(_connector(endpoint_url=""), "id_eunis")
            for non_dict in (None, [{"select": 1}, {"select": 2}]):
                parsed_bad = patch(
                    "eea.api.dataconnector.adapter.getParsedSQLQuery",
                    return_value=non_dict,
                )
                with parsed_bad, self.assertRaises(ValueError):
                    distinct_column_values(_connector(sql_query="SELECT 1"), "id_eunis")

        self.assertEqual(mock_post.call_count, 0)

    def test_wraps_groupby_and_having_queries_as_derived_table(self):
        grouped = _connector(
            sql_query=(
                "SELECT id_eunis, COUNT(*) AS cnt FROM species GROUP BY id_eunis"
            )
        )
        having = _connector(
            sql_query=(
                "SELECT id_eunis, COUNT(*) AS cnt FROM species "
                "GROUP BY id_eunis HAVING COUNT(*) > 1"
            )
        )
        queries = []

        def fake_post(endpoint, data=None, timeout=None):
            queries.append(data["query"])
            if data["p"] > 1:
                return FakeResponse(payload={"results": []})
            return FakeResponse(payload={"results": [{"id_eunis": 1435.0}]})

        with patch(ADAPTER_POST, side_effect=fake_post):
            self.assertEqual(distinct_column_values(grouped, "id_eunis"), ["1435"])
            self.assertEqual(distinct_column_values(having, "id_eunis"), ["1435"])

        self.assertIn("SELECT DISTINCT id_eunis FROM (", queries[0])
        self.assertIn("GROUP BY id_eunis", queries[0])
        self.assertIn("SELECT DISTINCT id_eunis FROM (", queries[2])
        self.assertIn("HAVING COUNT(*) > 1", queries[2])

    def test_union_with_table_qualified_stored_filter_uses_unqualified_outer_where(
        self,
    ):
        union_ctx = _connector(
            sql_query=(
                "SELECT t1.site_code, t1.language FROM sites_a t1 "
                "UNION SELECT t2.site_code, t2.language FROM sites_b t2"
            ),
            parameters=["t1*language"],
            data_query=[
                {
                    "i": "language",
                    "o": "eea.api.dataconnector.queryparser._equal",
                    "v": ["English"],
                }
            ],
        )
        queries = []

        def fake_post(endpoint, data=None, timeout=None):
            queries.append(data["query"])
            if data["p"] > 1:
                return FakeResponse(payload={"results": []})
            return FakeResponse(payload={"results": [{"site_code": "S1"}]})

        with patch(ADAPTER_POST, side_effect=fake_post), patch(
            "eea.api.dataconnector.queryparser.getUtility", return_value={}
        ):
            self.assertEqual(distinct_column_values(union_ctx, "site_code"), ["S1"])

        outer_clause = queries[0].split("AS _distinct_src", 1)[1]
        self.assertIn("WHERE language = 'English'", outer_clause)
        self.assertNotIn("t1.language", outer_clause)

    def test_undeclared_stored_filters_log_warning_during_distinct_refresh(self):
        ctx = _connector(
            parameters=["language"],
            data_query=[
                {
                    "i": "language",
                    "o": "eea.api.dataconnector.queryparser._equal",
                    "v": ["English"],
                },
                {
                    "i": "region",
                    "o": "eea.api.dataconnector.queryparser._equal",
                    "v": ["North"],
                },
            ],
        )

        def fake_post(endpoint, data=None, timeout=None):
            if data["p"] > 1:
                return FakeResponse(payload={"results": []})
            return FakeResponse(payload={"results": [{"id_eunis": "1435"}]})

        post_patch = patch(ADAPTER_POST, side_effect=fake_post)
        util_patch = patch(
            "eea.api.dataconnector.queryparser.getUtility", return_value={}
        )
        log_cap = self.assertLogs("eea.api.dataconnector.adapter", level="WARNING")
        with post_patch, util_patch, log_cap as logs:
            self.assertEqual(distinct_column_values(ctx, "id_eunis"), ["1435"])

        self.assertEqual(len(logs.records), 1)
        self.assertIn("region", logs.records[0].getMessage())
        self.assertNotIn("language", logs.records[0].getMessage())


def test_suite():
    """Test suite."""
    return unittest.defaultTestLoader.loadTestsFromName(__name__)
