"""Seam characterisation tests for @connector-data."""

import copy
import json
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from Acquisition import Implicit
from plone.memoize.interfaces import ICacheChooser
from plone.memoize.ram import RAMCacheAdapter
from plone.registry.interfaces import IRegistry
from plone.restapi.interfaces import IExpandableElement
from zope.component import provideAdapter, provideUtility
from zope.component.testing import setUp as componentSetUp
from zope.component.testing import tearDown as componentTearDown
from zope.interface import Interface, alsoProvides
from zope.publisher.interfaces.browser import IBrowserRequest
from zope.ramcache.ram import RAMCache

from eea.api.dataconnector import breaker
from eea.api.dataconnector.adapter import DataProviderForConnectors
from eea.api.dataconnector.api.dataconnector import (
    ConnectorData,
    connector_data_response,
)
from eea.api.dataconnector.behavior import DataProviderForFiles
from eea.api.dataconnector.interfaces import (
    IConnectorDataProvider,
    IDataProvider,
    IFileDataProvider,
)
from eea.api.dataconnector.payload import reset_warned_drops
from eea.api.dataconnector.providers import reset_file_header_cache

ENDPOINT = "https://discodata.eea.europa.eu/sql"
ADAPTER_POST = "eea.api.dataconnector.adapter.requests.post"


class ServiceRequest(dict):
    """Minimal browser request double carrying URL form params and JSON body."""

    def __init__(self, form=None, body=None, method="GET"):
        super().__init__()
        self.form = dict(form or {})
        self.method = method
        self["BODY"] = "" if body is None else json.dumps(body)

    def getHeader(self, name, default=None):
        return default


def _get_request(form=None):
    req = ServiceRequest(form=form)
    alsoProvides(req, IBrowserRequest)
    return req


def _post_request(body=None, form=None):
    req = ServiceRequest(form=form, body={} if body is None else body, method="POST")
    alsoProvides(req, IBrowserRequest)
    return req


class LocalCacheChooser:
    """Give each memoized function an isolated RAMCache."""

    def __init__(self):
        self.ramcache = RAMCache()

    def __call__(self, fun_name):
        return RAMCacheAdapter(ramcache=self.ramcache, globalkey=fun_name)


class RegistryStub(dict):
    """Minimal registry utility for querystring operation lookups."""


class FakeResponse:
    """Minimal requests.Response double."""

    status_code = 200
    text = ""

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class FakeDiscodata:
    """Fake Discodata endpoint recording upstream calls and returning rows."""

    def __init__(self, rows=None, responder=None):
        self.rows = list(rows or [])
        self.responder = responder
        self.calls = []

    def __call__(self, endpoint, data=None, timeout=None):
        sent = dict(data or {})
        self.calls.append((endpoint, sent))
        if self.responder is not None:
            payload = self.responder(sent)
        else:
            payload = {"results": copy.deepcopy(self.rows)}
        return FakeResponse(payload)


class ProviderContext(Implicit):
    """Acquisition-aware provider context stub."""

    def __init__(self, path="/site/provider", is_virtual=False):
        self._path = path
        self.is_virtual = is_virtual

    def absolute_url(self):
        return f"http://example.com{self._path}"

    def getPhysicalPath(self):
        return tuple(self._path.split("/"))


def _discodata_provider(
    path="/site/provider",
    sql_query="SELECT * FROM tbl",
    parameters=None,
    required_parameters=None,
    data_query=None,
    collate="",
    readme="",
    endpoint_url=ENDPOINT,
    modified="2026-12-01T00:00:00Z",
    virtual_id_parameter=None,
    is_virtual=False,
    parent=None,
):
    ctx = ProviderContext(path=path, is_virtual=is_virtual)
    alsoProvides(ctx, IConnectorDataProvider)
    ctx.sql_query = sql_query
    ctx.parameters = list(parameters or [])
    ctx.required_parameters = list(required_parameters or [])
    ctx.data_query = data_query
    ctx.collate = collate
    ctx.readme = readme
    ctx.endpoint_url = endpoint_url
    ctx.modified = lambda: modified
    if virtual_id_parameter is not None:
        ctx.virtual_id_parameter = virtual_id_parameter
    if parent is not None:
        return ctx.__of__(parent)
    return ctx


def _file_provider(
    csv_bytes,
    path="/site/file-provider",
    data_query=None,
    modified="2026-12-01T00:00:00Z",
    virtual_id_parameter=None,
    is_virtual=False,
    parent=None,
):
    ctx = ProviderContext(path=path, is_virtual=is_virtual)
    alsoProvides(ctx, IFileDataProvider)
    ctx.file = SimpleNamespace(data=csv_bytes)
    ctx.data_query = data_query
    ctx.modified = lambda: modified
    if virtual_id_parameter is not None:
        ctx.virtual_id_parameter = virtual_id_parameter
    if parent is not None:
        return ctx.__of__(parent)
    return ctx


class ConnectorDataSeamBase(unittest.TestCase):
    """Base fixture wiring @connector-data adapters and an isolated cache."""

    def setUp(self):
        componentSetUp()
        self.addCleanup(componentTearDown)
        breaker.reset()
        self.addCleanup(breaker.reset)
        reset_file_header_cache()
        self.addCleanup(reset_file_header_cache)
        reset_warned_drops()
        self.addCleanup(reset_warned_drops)

        registry = RegistryStub(
            {
                "plone.app.querystring.operation.string.is.operation": (
                    "plone.app.querystring.queryparser._equal"
                ),
                "plone.app.querystring.operation.selection.any.operation": (
                    "plone.app.querystring.queryparser._contains"
                ),
            }
        )
        provideUtility(registry, IRegistry)
        provideUtility(LocalCacheChooser(), ICacheChooser)

        provideAdapter(
            ConnectorData,
            adapts=(IConnectorDataProvider, Interface),
            provides=IExpandableElement,
            name="connector-data",
        )
        provideAdapter(
            ConnectorData,
            adapts=(IFileDataProvider, Interface),
            provides=IExpandableElement,
            name="connector-data",
        )
        provideAdapter(
            DataProviderForConnectors,
            adapts=(IConnectorDataProvider, IBrowserRequest),
            provides=IDataProvider,
            name="connector",
        )
        provideAdapter(
            DataProviderForFiles,
            adapts=(IFileDataProvider, IBrowserRequest),
            provides=IDataProvider,
            name="file",
        )


class TestConnectorDataSeamBaseline(ConnectorDataSeamBase):
    """Pin current invariant @connector-data behaviour before allow-list changes."""

    def _rows_by_country(self, sent):
        sql = sent.get("query", "")
        if "'DE'" in sql:
            return {"results": [{"country": "DE", "year": 2024, "region": "North"}]}
        if "'FR'" in sql:
            return {"results": [{"country": "FR", "year": 2024, "region": "South"}]}
        return {
            "results": [
                {"country": "DE", "year": 2024, "region": "North"},
                {"country": "FR", "year": 2023, "region": "South"},
            ]
        }

    def test_declared_filters_get_post_operators_and_cache_hit(self):
        ctx = _discodata_provider(parameters=["t*country", "year"])
        fake = FakeDiscodata(responder=self._rows_by_country)

        with patch(ADAPTER_POST, side_effect=fake):
            de_first = connector_data_response(ctx, _get_request({"country": "DE"}))
            de_second = connector_data_response(ctx, _get_request({"country": "DE"}))
            fr_resp = connector_data_response(ctx, _get_request({"country": "FR"}))

        self.assertEqual(len(fake.calls), 2)
        self.assertIn("t.country = 'DE'", fake.calls[0][1]["query"])
        self.assertIn("t.country = 'FR'", fake.calls[1][1]["query"])
        self.assertEqual(
            de_first["data"]["results"],
            {"country": ["DE"], "year": [2024], "region": ["North"]},
        )
        self.assertEqual(de_second["data"]["results"], de_first["data"]["results"])
        self.assertEqual(
            fr_resp["data"]["results"],
            {"country": ["FR"], "year": [2024], "region": ["South"]},
        )
        self.assertEqual(de_first["payload"]["form"]["country"], "DE")
        self.assertEqual(fr_resp["payload"]["form"]["country"], "FR")

        with patch(ADAPTER_POST, side_effect=fake):
            override = connector_data_response(
                ctx,
                _post_request(
                    form={"country": "DE"},
                    body={"form": {"country": "FR", "year[gte]:int": "2024"}},
                ),
            )
            in_resp = connector_data_response(
                ctx, _get_request({"country[in]": "DE,FR"})
            )

        self.assertEqual(len(fake.calls), 4)
        post_sql = fake.calls[2][1]["query"]
        self.assertIn("t.country = 'FR'", post_sql)
        self.assertIn("year >= 2024", post_sql)
        self.assertEqual(override["payload"]["form"]["country"], "FR")
        self.assertEqual(override["payload"]["form"]["year[gte]:int"], "2024")
        in_sql = fake.calls[3][1]["query"]
        self.assertIn("t.country IN ('DE', 'FR')", in_sql)
        self.assertEqual(in_resp["payload"]["form"]["country[in]"], "DE,FR")

    def test_stored_data_query_applies_to_sql_and_python_rows(self):
        stored = [
            {
                "i": "country",
                "o": "plone.app.querystring.operation.string.is",
                "v": "DE",
            },
            {
                "i": "region",
                "o": "plone.app.querystring.operation.string.is",
                "v": "North",
            },
        ]
        ctx = _discodata_provider(parameters=["country"], data_query=stored)
        fake = FakeDiscodata(
            rows=[
                {"country": "DE", "region": "North"},
                {"country": "DE", "region": "South"},
            ]
        )

        with patch(ADAPTER_POST, side_effect=fake):
            resp = connector_data_response(ctx, _get_request())

        self.assertEqual(len(fake.calls), 1)
        self.assertIn("country = 'DE'", fake.calls[0][1]["query"])
        self.assertEqual(
            resp["data"]["results"],
            {"country": ["DE"], "region": ["North"]},
        )
        self.assertEqual(resp["payload"]["data_query"], stored)

    def test_required_parameters_gate_upstream_queries(self):
        ctx = _discodata_provider(
            parameters=["country"],
            required_parameters=["country"],
            readme="Readme text",
        )
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            missing = connector_data_response(ctx, _get_request())
            present_get = connector_data_response(ctx, _get_request({"country": "DE"}))
            present_post = connector_data_response(
                ctx, _post_request(body={"form": {"country": "DE"}})
            )

        self.assertEqual(
            missing["data"], {"results": {}, "metadata": {"readme": "Readme text"}}
        )
        self.assertEqual(len(fake.calls), 1)
        self.assertIn("country = 'DE'", fake.calls[0][1]["query"])
        self.assertEqual(present_get["data"]["results"], {"country": ["DE"]})
        self.assertEqual(present_post["data"]["results"], {"country": ["DE"]})

    def test_expand_params_excluded_from_cache_key_and_echo(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            bare = connector_data_response(ctx, _get_request({"country": "DE"}))
            expanded = connector_data_response(
                ctx,
                _get_request(
                    {
                        "country": "DE",
                        "expand": "connector-data",
                        "expand.navigation.depth": "3",
                    }
                ),
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(expanded["data"], bare["data"])
        self.assertNotIn("expand", expanded["payload"]["form"])
        self.assertNotIn("expand.navigation.depth", expanded["payload"]["form"])

    def test_db_version_with_placeholder_switches_sql_and_cache_entry(self):
        ctx = _discodata_provider(
            sql_query="SELECT * FROM db.DB_VERSION.tbl",
            parameters=["country"],
        )
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            omitted = connector_data_response(ctx, _get_request({"country": "DE"}))
            empty = connector_data_response(
                ctx, _get_request({"country": "DE", "db_version": ""})
            )
            explicit_latest = connector_data_response(
                ctx, _get_request({"country": "DE", "db_version": "latest"})
            )
            v2 = connector_data_response(
                ctx, _get_request({"country": "DE", "db_version": "v2"})
            )

        self.assertEqual(len(fake.calls), 2)
        self.assertIn("db.latest.tbl", fake.calls[0][1]["query"])
        self.assertIn("db.v2.tbl", fake.calls[1][1]["query"])
        self.assertEqual(omitted["payload"]["form"]["db_version"], "latest")
        self.assertEqual(empty["payload"]["form"]["db_version"], "latest")
        self.assertEqual(explicit_latest["payload"]["form"]["db_version"], "latest")
        self.assertEqual(v2["payload"]["form"]["db_version"], "v2")

    def test_discodata_pagination_forwarded_and_part_of_cache_key(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            connector_data_response(
                ctx, _get_request({"country": "DE", "p": "2", "nrOfHits": "25"})
            )
            connector_data_response(
                ctx, _get_request({"country": "DE", "p": "3", "nrOfHits": "25"})
            )

        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fake.calls[0][1]["p"], 2)
        self.assertEqual(fake.calls[0][1]["nrOfHits"], 25)
        self.assertEqual(fake.calls[1][1]["p"], 3)
        self.assertEqual(fake.calls[1][1]["nrOfHits"], 25)

    def test_virtual_providers_static_preload_and_dynamic_parent_path(self):
        static_preload = {
            "@id": "http://example.com/parent/DE/@connector-data",
            "path": "http://example.com/parent",
            "data": {"results": {"country": ["DE"]}, "metadata": {}},
            "payload": {"data_query": [], "form": {"country": "DE"}},
        }
        static_ctx = _discodata_provider(path="/site/parent/DE", is_virtual=True)
        static_ctx.connector_data = static_preload
        fake = FakeDiscodata(rows=[{"country": "FR"}])

        with patch(ADAPTER_POST, side_effect=fake):
            static_resp = connector_data_response(
                static_ctx, _get_request({"cachebust": "1"})
            )

        self.assertIs(static_resp, static_preload)
        self.assertEqual(len(fake.calls), 0)

        parent = ProviderContext(path="/site/parent")
        dynamic_ctx = _discodata_provider(
            path="/site/parent/DE",
            parameters=["country"],
            is_virtual=True,
            parent=parent,
        )
        with patch(ADAPTER_POST, side_effect=fake):
            dyn_first = connector_data_response(
                dynamic_ctx, _get_request({"country": "DE"})
            )
            dyn_second = connector_data_response(
                dynamic_ctx, _get_request({"country": "DE"})
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(dyn_first["path"], "http://example.com/site/parent")
        self.assertEqual(dyn_second["data"], dyn_first["data"])

    def test_file_provider_filtering_cache_and_body_pagination(self):
        csv_blob = b"country,value\nDE,10\nFR,20\nES,30\n"
        ctx = _file_provider(csv_blob)

        first = connector_data_response(ctx, _get_request({"country": "DE"}))
        # Prove the second request hits the cache rather than re-reading the blob.
        ctx.file.data = b"country,value\nDE,999\nFR,20\nES,30\n"
        second = connector_data_response(
            ctx,
            _get_request(
                {
                    "country": "DE",
                    "expand": "connector-data",
                    "expand.breadcrumbs.depth": "1",
                }
            ),
        )
        ctx.file.data = csv_blob
        paged = connector_data_response(
            ctx, _post_request(body={"form": {"p": 2, "nrOfHits": 1}})
        )

        self.assertEqual(first["data"]["results"], {"country": ["DE"], "value": ["10"]})
        self.assertEqual(first["payload"]["form"]["country"], "DE")
        self.assertEqual(second["data"], first["data"])
        self.assertNotIn("expand", second["payload"]["form"])
        self.assertNotIn("expand.breadcrumbs.depth", second["payload"]["form"])
        self.assertEqual(paged["data"]["results"], {"country": ["FR"], "value": ["20"]})


class TestFilterKeyParsing(ConnectorDataSeamBase):
    """Verify anchored name[op]:type key parsing at the @connector-data seam."""

    def test_price_float_required_parameter_filters_instead_of_returning_empty(self):
        ctx = _discodata_provider(
            parameters=["price"],
            required_parameters=["price"],
        )
        fake = FakeDiscodata(rows=[{"price": 3.5}, {"price": 9.0}])

        with patch(ADAPTER_POST, side_effect=fake):
            resp = connector_data_response(
                ctx, _post_request(body={"form": {"price:float": "3.5"}})
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertIn("price = 3.5", fake.calls[0][1]["query"])
        self.assertEqual(resp["data"]["results"], {"price": [3.5]})
        self.assertEqual(resp["payload"]["form"]["price:float"], "3.5")

    def test_price_float_optional_parameter_and_operator_filter_sql(self):
        ctx = _discodata_provider(parameters=["price"])
        fake = FakeDiscodata(rows=[{"price": 1.0}, {"price": 3.5}, {"price": 9.0}])

        with patch(ADAPTER_POST, side_effect=fake):
            eq_resp = connector_data_response(
                ctx, _post_request(body={"form": {"price:float": "3.5"}})
            )
            gte_resp = connector_data_response(
                ctx, _post_request(body={"form": {"price[gte]:float": "3.5"}})
            )

        self.assertEqual(len(fake.calls), 2)
        self.assertIn("price = 3.5", fake.calls[0][1]["query"])
        self.assertIn("price >= 3.5", fake.calls[1][1]["query"])
        self.assertEqual(eq_resp["data"]["results"], {"price": [3.5]})
        self.assertEqual(gte_resp["data"]["results"], {"price": [3.5, 9.0]})
        self.assertEqual(eq_resp["payload"]["form"]["price:float"], "3.5")
        self.assertEqual(gte_resp["payload"]["form"]["price[gte]:float"], "3.5")

    def test_reversed_suffix_order_matches_standard_order(self):
        ctx = _discodata_provider(parameters=["price"])
        fake = FakeDiscodata(rows=[{"price": 1.0}, {"price": 3.5}, {"price": 9.0}])

        with patch(ADAPTER_POST, side_effect=fake):
            standard = connector_data_response(
                ctx, _post_request(body={"form": {"price[gte]:float": "3.5"}})
            )
            reversed_order = connector_data_response(
                ctx, _post_request(body={"form": {"price:float[gte]": "3.5"}})
            )

        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fake.calls[0][1]["query"], fake.calls[1][1]["query"])
        self.assertIn("price >= 3.5", fake.calls[1][1]["query"])
        self.assertEqual(standard["data"]["results"], {"price": [3.5, 9.0]})
        self.assertEqual(reversed_order["data"]["results"], {"price": [3.5, 9.0]})

    def test_string_parameter_containing_float_is_not_mangled(self):
        ctx = _discodata_provider(
            path="/site/str-float-provider", parameters=["floating_rate"]
        )
        fake = FakeDiscodata(rows=[{"floating_rate": "1.5"}, {"floating_rate": "2.5"}])

        with patch(ADAPTER_POST, side_effect=fake):
            resp = connector_data_response(ctx, _get_request({"floating_rate": "1.5"}))

        self.assertEqual(len(fake.calls), 1)
        self.assertIn("floating_rate = '1.5'", fake.calls[0][1]["query"])
        self.assertEqual(resp["data"]["results"], {"floating_rate": ["1.5"]})
        self.assertEqual(resp["payload"]["form"]["floating_rate"], "1.5")

    def test_numeric_parameter_containing_float_filters_with_operator(self):
        ctx = _discodata_provider(
            path="/site/num-float-provider", parameters=["floating_rate"]
        )
        fake = FakeDiscodata(
            rows=[
                {"floating_rate": 0.5},
                {"floating_rate": 1.5},
                {"floating_rate": 2.5},
            ]
        )

        with patch(ADAPTER_POST, side_effect=fake):
            resp = connector_data_response(
                ctx,
                _post_request(body={"form": {"floating_rate[gte]:float": "1.5"}}),
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertIn("floating_rate >= 1.5", fake.calls[0][1]["query"])
        self.assertEqual(resp["data"]["results"], {"floating_rate": [1.5, 2.5]})
        self.assertEqual(resp["payload"]["form"]["floating_rate[gte]:float"], "1.5")


class TestDiscodataAllowList(ConnectorDataSeamBase):
    """Verify Discodata request allow list across URL form, body form and data_query."""

    def test_junk_query_params_share_cache_entry_and_are_not_echoed(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            bare = connector_data_response(ctx, _get_request())
            junk = connector_data_response(
                ctx,
                _get_request(
                    {
                        "cachebust": "123",
                        "utm_source": "newsletter",
                        "fbclid": "abc",
                    }
                ),
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(junk["data"], bare["data"])
        self.assertEqual(junk["payload"]["form"], {"db_version": "latest"})

    def test_mixed_declared_and_junk_params_share_cache_entry(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            declared = connector_data_response(ctx, _get_request({"country": "DE"}))
            mixed = connector_data_response(
                ctx,
                _get_request(
                    {
                        "country": "DE",
                        "cachebust": "99",
                        "utm_medium": "email",
                    }
                ),
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertIn("country = 'DE'", fake.calls[0][1]["query"])
        self.assertEqual(mixed["data"], declared["data"])
        self.assertEqual(
            mixed["payload"]["form"], {"country": "DE", "db_version": "latest"}
        )

    def test_extra_conditions_dropped_from_sql_echo_and_cache_key(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])
        cond = [{"eq": ["status", {"literal": "active"}]}]

        with patch(ADAPTER_POST, side_effect=fake):
            clean = connector_data_response(
                ctx, _post_request(body={"form": {"country": "DE"}})
            )
            with_extra = connector_data_response(
                ctx,
                _post_request(
                    body={"form": {"country": "DE", "extra_conditions": cond}}
                ),
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertNotIn("status", fake.calls[0][1]["query"])
        self.assertNotIn("active", fake.calls[0][1]["query"])
        self.assertEqual(with_extra["data"], clean["data"])
        self.assertNotIn("extra_conditions", with_extra["payload"]["form"])

    def test_db_version_without_placeholder_is_dropped(self):
        ctx = _discodata_provider(
            sql_query="SELECT * FROM tbl",
            parameters=["country"],
        )
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            bare = connector_data_response(ctx, _get_request({"country": "DE"}))
            with_version = connector_data_response(
                ctx, _get_request({"country": "DE", "db_version": "v99"})
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(with_version["data"], bare["data"])
        self.assertEqual(
            bare["payload"]["form"], {"country": "DE", "db_version": "latest"}
        )
        self.assertEqual(
            with_version["payload"]["form"], {"country": "DE", "db_version": "v99"}
        )

    def test_request_body_data_query_undeclared_row_dropped_from_sql_echo_and_key(
        self,
    ):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])
        junk_row = {
            "i": "junk",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "1",
        }
        country_row = {
            "i": "country",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "DE",
        }

        with patch(ADAPTER_POST, side_effect=fake):
            bare = connector_data_response(ctx, _get_request())
            junk_only = connector_data_response(
                ctx, _post_request(body={"data_query": [junk_row]})
            )
            mixed = connector_data_response(
                ctx, _post_request(body={"data_query": [country_row, junk_row]})
            )

        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(junk_only["data"], bare["data"])
        self.assertEqual(junk_only["payload"]["data_query"], [])
        self.assertIn("country = 'DE'", fake.calls[1][1]["query"])
        self.assertEqual(mixed["payload"]["data_query"], [country_row])

    def test_required_parameter_passes_with_junk_params(self):
        ctx = _discodata_provider(
            path="/site/strict",
            parameters=["country"],
            required_parameters=["country"],
        )
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            resp = connector_data_response(
                ctx, _get_request({"country": "DE", "cachebust": "1"})
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(resp["data"]["results"], {"country": ["DE"]})
        self.assertNotIn("cachebust", resp["payload"]["form"])

    def test_required_parameter_fails_when_supplied_only_by_undeclared_body_row(self):
        ctx = _discodata_provider(
            path="/site/strict-empty",
            parameters=[],
            required_parameters=["country"],
        )
        undeclared_row = {
            "i": "country",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "DE",
        }
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            resp = connector_data_response(
                ctx, _post_request(body={"data_query": [undeclared_row]})
            )

        self.assertEqual(len(fake.calls), 0)
        self.assertEqual(resp["data"]["results"], {})
        self.assertEqual(resp["payload"]["data_query"], [])

    def test_undeclared_result_column_is_dropped_and_cannot_poison_cache(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(
            rows=[
                {"country": "DE", "region": "North"},
                {"country": "DE", "region": "South"},
            ]
        )

        with patch(ADAPTER_POST, side_effect=fake):
            with_undeclared = connector_data_response(
                ctx, _get_request({"region": "North"})
            )
            bare = connector_data_response(ctx, _get_request())

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(
            with_undeclared["data"]["results"],
            {"country": ["DE", "DE"], "region": ["North", "South"]},
        )
        self.assertEqual(bare["data"]["results"], with_undeclared["data"]["results"])
        self.assertNotIn("region", with_undeclared["payload"]["form"])

    def test_empty_parameters_provider_ignores_filters_and_shares_cache(self):
        ctx = _discodata_provider(parameters=[])
        fake = FakeDiscodata(rows=[{"country": "DE"}, {"country": "FR"}])

        with patch(ADAPTER_POST, side_effect=fake):
            filtered = connector_data_response(ctx, _get_request({"country": "DE"}))
            bare = connector_data_response(ctx, _get_request())

        self.assertEqual(len(fake.calls), 1)
        self.assertNotIn("WHERE", fake.calls[0][1]["query"])
        self.assertEqual(filtered["data"]["results"], {"country": ["DE", "FR"]})
        self.assertEqual(bare["data"]["results"], {"country": ["DE", "FR"]})
        self.assertEqual(filtered["payload"]["form"], {"db_version": "latest"})

    def test_virtual_discodata_provider_drops_junk_params(self):
        parent = ProviderContext(path="/site/parent")
        ctx = _discodata_provider(
            path="/site/parent/DE",
            parameters=["country"],
            is_virtual=True,
            parent=parent,
        )
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            first = connector_data_response(ctx, _get_request({"country": "DE"}))
            second = connector_data_response(
                ctx, _get_request({"country": "DE", "utm_campaign": "spring"})
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(second["data"], first["data"])
        self.assertNotIn("utm_campaign", second["payload"]["form"])

    def test_non_string_db_version_is_dropped_and_defaults_to_latest(self):
        ctx = _discodata_provider(
            path="/site/db-ver-list",
            sql_query="SELECT * FROM db.DB_VERSION.tbl",
            parameters=["country"],
        )
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake), self.assertLogs(
            "eea.api.dataconnector.payload", level="DEBUG"
        ) as logs:
            repeated = connector_data_response(
                ctx, _get_request({"country": "DE", "db_version": ["a", "b"]})
            )
            bare = connector_data_response(ctx, _get_request({"country": "DE"}))

        self.assertEqual(len(fake.calls), 1)
        self.assertIn("db.latest.tbl", fake.calls[0][1]["query"])
        self.assertEqual(repeated["data"]["results"], {"country": ["DE"]})
        self.assertEqual(bare["data"], repeated["data"])
        self.assertEqual(
            repeated["payload"]["form"], {"country": "DE", "db_version": "latest"}
        )
        warns = [r for r in logs.records if r.levelno >= logging.WARNING]
        debugs = "\n".join(
            r.getMessage() for r in logs.records if r.levelno == logging.DEBUG
        )
        self.assertEqual(warns, [])
        self.assertIn("db_version", debugs)

    def test_invalid_db_version_tokens_are_dropped_and_default_to_latest(self):
        bad_values = (
            "v1.tbl WHERE 1=1--",
            "x' OR 1=1--",
            "v1 UNION SELECT 1",
            "other.secret",
            "a-b",
            "v2\n",
            "v2;",
            "/*x*/v2",
        )
        for idx, bad in enumerate(bad_values):
            with self.subTest(db_version=bad):
                ctx = _discodata_provider(
                    path=f"/site/db-ver-invalid-{idx}",
                    sql_query="SELECT * FROM db.DB_VERSION.tbl WHERE active = 1",
                    parameters=["country"],
                )
                fake = FakeDiscodata(rows=[{"country": "DE"}])

                with patch(ADAPTER_POST, side_effect=fake):
                    rejected = connector_data_response(
                        ctx, _get_request({"country": "DE", "db_version": bad})
                    )
                    bare = connector_data_response(ctx, _get_request({"country": "DE"}))

                self.assertEqual(len(fake.calls), 1)
                upstream_sql = fake.calls[0][1]["query"]
                self.assertIn("db.latest.tbl", upstream_sql)
                self.assertIn("active = 1", upstream_sql)
                self.assertEqual(
                    rejected["payload"]["form"],
                    {"country": "DE", "db_version": "latest"},
                )
                self.assertEqual(bare["data"], rejected["data"])

    def test_valid_db_version_tokens_reach_upstream_sql(self):
        ctx = _discodata_provider(
            path="/site/db-ver-valid",
            sql_query="SELECT * FROM db.DB_VERSION.tbl WHERE active = 1",
            parameters=["country"],
        )
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            v2_resp = connector_data_response(
                ctx, _get_request({"country": "DE", "db_version": "v2"})
            )
            latest_resp = connector_data_response(
                ctx, _get_request({"country": "DE", "db_version": "latest"})
            )

        self.assertEqual(len(fake.calls), 2)
        self.assertIn("db.v2.tbl", fake.calls[0][1]["query"])
        self.assertIn("active = 1", fake.calls[0][1]["query"])
        self.assertIn("db.latest.tbl", fake.calls[1][1]["query"])
        self.assertIn("active = 1", fake.calls[1][1]["query"])
        self.assertEqual(v2_resp["payload"]["form"]["db_version"], "v2")
        self.assertEqual(latest_resp["payload"]["form"]["db_version"], "latest")

    def test_discodata_body_data_query_replaces_stored_and_disallowed_falls_back(self):
        stored = [
            {
                "i": "country",
                "o": "eea.api.dataconnector.queryparser._equal",
                "v": "DE",
            }
        ]
        year_row = {
            "i": "year",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "2024",
        }
        bad_row = {
            "i": "secret",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "X",
        }
        ctx = _discodata_provider(
            path="/site/discodata-replace-stored",
            parameters=["country", "year"],
            data_query=stored,
        )
        fake = FakeDiscodata(rows=[{"country": "FR", "year": "2024"}])

        with patch(ADAPTER_POST, side_effect=fake):
            replaced = connector_data_response(
                ctx, _post_request(body={"data_query": [year_row]})
            )
            fallback = connector_data_response(
                ctx, _post_request(body={"data_query": [bad_row]})
            )

        self.assertEqual(len(fake.calls), 2)
        replaced_sql = fake.calls[0][1]["query"]
        self.assertIn("year = '2024'", replaced_sql)
        self.assertNotIn("country = 'DE'", replaced_sql)
        self.assertEqual(replaced["payload"]["data_query"], [year_row])

        fallback_sql = fake.calls[1][1]["query"]
        self.assertIn("country = 'DE'", fallback_sql)
        self.assertNotIn("secret", fallback_sql)
        self.assertEqual(fallback["payload"]["data_query"], stored)


class TestFileCsvAllowList(ConnectorDataSeamBase):
    """Verify File/CSV request allow list derived from CSV header columns."""

    def test_file_junk_db_version_and_extra_conditions_dropped_and_share_cache(self):
        ctx = _file_provider(b"country,value\nDE,10\nFR,20\n")

        first = connector_data_response(ctx, _get_request({"country": "DE"}))
        # Mutate blob without changing revision to observe cache reuse externally.
        ctx.file.data = b"country,value\nDE,999\nFR,20\n"
        second = connector_data_response(
            ctx,
            _get_request(
                {
                    "country": "DE",
                    "cachebust": "1",
                    "utm_source": "x",
                    "db_version": "v2",
                    "extra_conditions": "bad",
                }
            ),
        )

        self.assertEqual(first["data"]["results"], {"country": ["DE"], "value": ["10"]})
        self.assertEqual(second["data"], first["data"])
        self.assertEqual(
            second["payload"]["form"], {"country": "DE", "db_version": "v2"}
        )

    def test_file_undeclared_body_data_query_row_dropped_from_echo_and_key(self):
        ctx = _file_provider(b"country,value\nDE,10\nFR,20\n")
        junk_row = {
            "i": "junk",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "1",
        }
        country_row = {
            "i": "country",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "DE",
        }

        bare = connector_data_response(ctx, _get_request())
        ctx.file.data = b"country,value\nDE,999\nFR,20\n"
        junk_only = connector_data_response(
            ctx, _post_request(body={"data_query": [junk_row]})
        )

        self.assertEqual(
            bare["data"]["results"], {"country": ["DE", "FR"], "value": ["10", "20"]}
        )
        self.assertEqual(junk_only["data"], bare["data"])
        self.assertEqual(junk_only["payload"]["data_query"], [])

        mixed_ctx = _file_provider(
            b"country,value\nDE,10\nFR,20\n", path="/site/file-mixed"
        )
        mixed = connector_data_response(
            mixed_ctx, _post_request(body={"data_query": [country_row, junk_row]})
        )

        self.assertEqual(mixed["data"]["results"], {"country": ["DE"], "value": ["10"]})
        self.assertEqual(mixed["payload"]["data_query"], [country_row])

    def test_file_semicolon_delimiter_headers_recognised_and_filter(self):
        ctx = _file_provider(b"country;value\nDE;10\nFR;20\n", path="/site/file-semi")

        de_resp = connector_data_response(
            ctx, _get_request({"country": "DE", "cachebust": "1"})
        )
        fr_resp = connector_data_response(ctx, _get_request({"country": "FR"}))

        self.assertEqual(
            de_resp["data"]["results"], {"country": ["DE"], "value": ["10"]}
        )
        self.assertEqual(
            de_resp["payload"]["form"], {"country": "DE", "db_version": "latest"}
        )
        self.assertEqual(
            fr_resp["data"]["results"], {"country": ["FR"], "value": ["20"]}
        )
        self.assertEqual(
            fr_resp["payload"]["form"], {"country": "FR", "db_version": "latest"}
        )

    def test_file_utf8_bom_header_recognised_and_filters(self):
        ctx = _file_provider(
            b"\xef\xbb\xbfcountry;value\nDE;10\nFR;20\n", path="/site/file-bom"
        )

        resp = connector_data_response(
            ctx, _get_request({"country": "DE", "utm_campaign": "test"})
        )

        self.assertEqual(resp["data"]["results"], {"country": ["DE"], "value": ["10"]})
        self.assertEqual(
            resp["payload"]["form"], {"country": "DE", "db_version": "latest"}
        )

    def test_file_header_cache_refreshes_when_content_revision_changes(self):
        ctx = _file_provider(
            b"country,value\nDE,10\nFR,20\n",
            path="/site/file-rev",
            modified="2026-12-01T00:00:00Z",
        )

        first = connector_data_response(ctx, _get_request({"country": "DE"}))
        ctx.file.data = b"region;amount\nNorth;5\nSouth;9\n"
        ctx.modified = lambda: "2026-12-02T00:00:00Z"
        second = connector_data_response(
            ctx, _get_request({"region": "North", "country": "DE"})
        )

        self.assertEqual(first["data"]["results"], {"country": ["DE"], "value": ["10"]})
        self.assertEqual(
            second["data"]["results"], {"region": ["North"], "amount": ["5"]}
        )
        self.assertEqual(
            second["payload"]["form"], {"region": "North", "db_version": "latest"}
        )

    def test_file_provider_without_file_drops_filter_params(self):
        ctx = _file_provider(b"", path="/site/file-empty")
        ctx.file = None

        resp = connector_data_response(
            ctx, _get_request({"country": "DE", "cachebust": "1"})
        )

        self.assertEqual(resp["data"]["results"], {})
        self.assertEqual(resp["payload"]["form"], {"db_version": "latest"})

    def test_file_skips_blank_csv_lines(self):
        ctx = _file_provider(
            b"country,value\nDE,10\n\nFR,20\n\n", path="/site/file-blanks"
        )

        bare = connector_data_response(ctx, _get_request())
        filtered = connector_data_response(ctx, _get_request({"country": "FR"}))

        self.assertEqual(
            bare["data"]["results"], {"country": ["DE", "FR"], "value": ["10", "20"]}
        )
        self.assertEqual(
            filtered["data"]["results"], {"country": ["FR"], "value": ["20"]}
        )
        self.assertEqual(
            filtered["payload"]["form"], {"country": "FR", "db_version": "latest"}
        )

    def test_file_skips_leading_blank_line_before_header(self):
        ctx = _file_provider(
            b"\ncountry,value\nDE,10\nFR,20\n", path="/site/file-leading-blank"
        )

        filtered = connector_data_response(ctx, _get_request({"country": "FR"}))

        self.assertEqual(
            filtered["data"]["results"], {"country": ["FR"], "value": ["20"]}
        )
        self.assertEqual(
            filtered["payload"]["form"], {"country": "FR", "db_version": "latest"}
        )

    def test_file_body_data_query_replaces_stored_and_disallowed_falls_back(self):
        stored = [
            {
                "i": "country",
                "o": "eea.api.dataconnector.queryparser._equal",
                "v": "DE",
            }
        ]
        year_row = {
            "i": "year",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "2024",
        }
        bad_row = {
            "i": "secret",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "X",
        }
        ctx = _file_provider(
            b"country,year\nDE,2023\nFR,2024\n",
            path="/site/file-replace-stored",
            data_query=stored,
        )

        replaced = connector_data_response(
            ctx, _post_request(body={"data_query": [year_row]})
        )
        fallback = connector_data_response(
            ctx, _post_request(body={"data_query": [bad_row]})
        )

        self.assertEqual(
            replaced["data"]["results"], {"country": ["FR"], "year": ["2024"]}
        )
        self.assertEqual(replaced["payload"]["data_query"], [year_row])
        self.assertEqual(
            fallback["data"]["results"], {"country": ["DE"], "year": ["2023"]}
        )
        self.assertEqual(fallback["payload"]["data_query"], stored)


class TestPaginationAndPagingNormalization(ConnectorDataSeamBase):
    """Verify merged pagination and positive-int normalization."""

    def test_file_paginates_from_url_and_merged_form(self):
        ctx = _file_provider(b"country,value\nDE,10\nFR,20\nES,30\n")

        url_paged = connector_data_response(
            ctx, _get_request({"p": "2", "nrOfHits": "1"})
        )
        merged_paged = connector_data_response(
            ctx,
            _post_request(form={"p": "3"}, body={"form": {"nrOfHits": 1}}),
        )

        self.assertEqual(
            url_paged["data"]["results"], {"country": ["FR"], "value": ["20"]}
        )
        self.assertEqual(
            url_paged["payload"]["form"],
            {"p": "2", "nrOfHits": "1", "db_version": "latest"},
        )
        self.assertEqual(
            merged_paged["data"]["results"], {"country": ["ES"], "value": ["30"]}
        )
        self.assertEqual(
            merged_paged["payload"]["form"],
            {"p": "3", "nrOfHits": 1, "db_version": "latest"},
        )

    def test_file_paging_keys_do_not_filter_matching_csv_column(self):
        ctx = _file_provider(b"p,value\nA,10\nB,20\nC,30\n", path="/site/file-col-p")

        resp = connector_data_response(ctx, _get_request({"p": "1", "nrOfHits": "2"}))

        self.assertEqual(
            resp["data"]["results"], {"p": ["A", "B"], "value": ["10", "20"]}
        )
        self.assertEqual(
            resp["payload"]["form"],
            {"p": "1", "nrOfHits": "2", "db_version": "latest"},
        )

    def test_file_string_and_int_paging_share_cache_entry(self):
        ctx = _file_provider(b"country,value\nDE,10\nFR,20\nES,30\n")

        first = connector_data_response(ctx, _get_request({"p": "2", "nrOfHits": "1"}))
        ctx.file.data = b"country,value\nDE,10\nFR,999\nES,30\n"
        second = connector_data_response(
            ctx, _post_request(body={"form": {"p": 2, "nrOfHits": 1}})
        )

        self.assertEqual(first["data"]["results"], {"country": ["FR"], "value": ["20"]})
        self.assertEqual(second["data"], first["data"])
        self.assertEqual(
            second["payload"]["form"], {"p": 2, "nrOfHits": 1, "db_version": "latest"}
        )

    def test_file_invalid_paging_is_ignored_without_error_and_shares_bare_cache(self):
        ctx = _file_provider(b"country,value\nDE,10\nFR,20\n")

        bare = connector_data_response(ctx, _get_request())
        ctx.file.data = b"country,value\nDE,999\nFR,20\n"
        invalid_requests = [
            _get_request({"p": "abc"}),
            _get_request({"p": "0"}),
            _get_request({"p": "-1"}),
            _post_request(body={"form": {"p": "abc", "nrOfHits": 0}}),
            _post_request(body={"form": {"p": 0}}),
            _post_request(body={"form": {"p": -1}}),
        ]

        for req in invalid_requests:
            resp = connector_data_response(ctx, req)
            self.assertEqual(resp["data"], bare["data"])
            self.assertEqual(resp["payload"]["form"], {"db_version": "latest"})

    def test_discodata_string_and_int_paging_share_cache_entry(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            get_resp = connector_data_response(
                ctx, _get_request({"country": "DE", "p": "10", "nrOfHits": "25"})
            )
            post_resp = connector_data_response(
                ctx,
                _post_request(
                    body={"form": {"country": "DE", "p": 10, "nrOfHits": 25}}
                ),
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][1]["p"], 10)
        self.assertEqual(fake.calls[0][1]["nrOfHits"], 25)
        self.assertEqual(get_resp["data"], post_resp["data"])
        self.assertEqual(
            get_resp["payload"]["form"],
            {
                "country": "DE",
                "p": "10",
                "nrOfHits": "25",
                "db_version": "latest",
            },
        )
        self.assertEqual(
            post_resp["payload"]["form"],
            {"country": "DE", "p": 10, "nrOfHits": 25, "db_version": "latest"},
        )

    def test_discodata_invalid_paging_is_ignored_and_shares_bare_cache(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            bare = connector_data_response(ctx, _get_request({"country": "DE"}))
            for req in (
                _get_request({"country": "DE", "p": "abc"}),
                _get_request({"country": "DE", "p": "0"}),
                _get_request({"country": "DE", "p": "-1"}),
                _post_request(body={"form": {"country": "DE", "p": 0, "nrOfHits": -5}}),
            ):
                resp = connector_data_response(ctx, req)
                self.assertEqual(resp["data"], bare["data"])
                self.assertEqual(
                    resp["payload"]["form"],
                    {"country": "DE", "db_version": "latest"},
                )

        self.assertEqual(len(fake.calls), 1)

        first_invalid_ctx = _discodata_provider(
            path="/site/invalid-paging-first", parameters=["country"]
        )
        first_fake = FakeDiscodata(rows=[{"country": "DE"}])
        with patch(ADAPTER_POST, side_effect=first_fake):
            connector_data_response(
                first_invalid_ctx,
                _get_request({"country": "DE", "p": "abc", "nrOfHits": "0"}),
            )

        self.assertEqual(len(first_fake.calls), 1)
        self.assertNotIn("p", first_fake.calls[0][1])
        self.assertNotIn("nrOfHits", first_fake.calls[0][1])

    def test_discodata_non_canonical_paging_strings_dropped_and_share_bare_cache(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            bare = connector_data_response(ctx, _get_request({"country": "DE"}))
            for raw in ("1_0", " 10", "+10", "\u0661\u0660"):
                for key in ("p", "nrOfHits"):
                    resp = connector_data_response(
                        ctx, _get_request({"country": "DE", key: raw})
                    )
                    self.assertEqual(resp["data"], bare["data"])
                    self.assertEqual(
                        resp["payload"]["form"],
                        {"country": "DE", "db_version": "latest"},
                    )

        self.assertEqual(len(fake.calls), 1)

    def test_discodata_string_paging_is_sent_upstream_as_int(self):
        ctx = _discodata_provider(path="/site/paging-str-10", parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            resp = connector_data_response(
                ctx, _get_request({"country": "DE", "p": "10"})
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][1]["p"], 10)
        self.assertIs(type(fake.calls[0][1]["p"]), int)
        self.assertEqual(
            resp["payload"]["form"],
            {"country": "DE", "p": "10", "db_version": "latest"},
        )

    def test_boolean_paging_in_post_body_is_dropped_and_shares_bare_cache(self):
        disco_ctx = _discodata_provider(
            path="/site/paging-bool-disco", parameters=["country"]
        )
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            bare = connector_data_response(disco_ctx, _get_request({"country": "DE"}))
            for body_form in (
                {"country": "DE", "p": True, "nrOfHits": False},
                {"country": "DE", "p": False, "nrOfHits": True},
            ):
                resp = connector_data_response(
                    disco_ctx, _post_request(body={"form": body_form})
                )
                self.assertEqual(resp["data"], bare["data"])
                self.assertEqual(
                    resp["payload"]["form"],
                    {"country": "DE", "db_version": "latest"},
                )

        self.assertEqual(len(fake.calls), 1)

        file_ctx = _file_provider(
            b"country,value\nDE,10\nFR,20\n", path="/site/paging-bool-file"
        )
        file_bare = connector_data_response(file_ctx, _get_request())
        file_ctx.file.data = b"country,value\nDE,999\nFR,20\n"
        for body_form in (
            {"p": True, "nrOfHits": True},
            {"p": False, "nrOfHits": False},
        ):
            resp = connector_data_response(
                file_ctx, _post_request(body={"form": body_form})
            )
            self.assertEqual(resp["data"], file_bare["data"])
            self.assertEqual(resp["payload"]["form"], {"db_version": "latest"})

    def test_zero_padded_paging_normalises_to_int_and_shares_cache(self):
        disco_ctx = _discodata_provider(
            path="/site/paging-zero-pad-disco", parameters=["country"]
        )
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            first = connector_data_response(
                disco_ctx,
                _get_request({"country": "DE", "p": "01", "nrOfHits": "02"}),
            )
            second = connector_data_response(
                disco_ctx,
                _get_request({"country": "DE", "p": "1", "nrOfHits": "2"}),
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][1]["p"], 1)
        self.assertIs(type(fake.calls[0][1]["p"]), int)
        self.assertEqual(fake.calls[0][1]["nrOfHits"], 2)
        self.assertEqual(first["data"], second["data"])

        file_ctx = _file_provider(
            b"country,value\nDE,10\nFR,20\nES,30\n",
            path="/site/paging-zero-pad-file",
        )
        file_first = connector_data_response(
            file_ctx, _get_request({"p": "01", "nrOfHits": "2"})
        )
        self.assertEqual(
            file_first["data"]["results"],
            {"country": ["DE", "FR"], "value": ["10", "20"]},
        )
        file_ctx.file.data = b"country,value\nDE,999\nFR,20\nES,30\n"
        file_second = connector_data_response(
            file_ctx, _get_request({"p": "1", "nrOfHits": "2"})
        )
        self.assertEqual(file_second["data"], file_first["data"])


class TestCacheIdentitySeparation(ConnectorDataSeamBase):
    """Verify normalised cache identity stays separate from verbatim echoed payload."""

    def test_get_and_post_with_same_allowed_content_share_cache_entry(self):
        ctx = _discodata_provider(parameters=["country", "year"])
        fake = FakeDiscodata(rows=[{"country": "DE", "year": "2024"}])

        with patch(ADAPTER_POST, side_effect=fake):
            get_resp = connector_data_response(
                ctx, _get_request({"country": "DE", "year": "2024"})
            )
            post_resp = connector_data_response(
                ctx, _post_request(body={"form": {"year": "2024", "country": "DE"}})
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(get_resp["data"], post_resp["data"])
        self.assertEqual(
            post_resp["payload"]["form"],
            {"year": "2024", "country": "DE", "db_version": "latest"},
        )

        file_ctx = _file_provider(b"country,value\nDE,10\nFR,20\n")
        file_get = connector_data_response(file_ctx, _get_request({"country": "DE"}))
        file_ctx.file.data = b"country,value\nDE,999\nFR,20\n"
        file_post = connector_data_response(
            file_ctx, _post_request(body={"form": {"country": "DE"}})
        )

        self.assertEqual(
            file_get["data"]["results"], {"country": ["DE"], "value": ["10"]}
        )
        self.assertEqual(file_post["data"], file_get["data"])

    def test_in_list_in_two_orders_shares_cache_and_keeps_sql_and_echo_verbatim(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}, {"country": "FR"}])

        with patch(ADAPTER_POST, side_effect=fake):
            post_first = connector_data_response(
                ctx, _post_request(body={"form": {"country[in]": ["FR", "DE"]}})
            )
            post_second = connector_data_response(
                ctx, _post_request(body={"form": {"country[in]": ["DE", "FR"]}})
            )
            get_first = connector_data_response(
                ctx, _get_request({"country[in]": "FR,DE"})
            )
            get_second = connector_data_response(
                ctx, _get_request({"country[in]": "DE,FR"})
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertIn("country IN ('FR', 'DE')", fake.calls[0][1]["query"])
        self.assertEqual(
            post_first["payload"]["form"],
            {"country[in]": ["FR", "DE"], "db_version": "latest"},
        )
        self.assertEqual(
            post_second["payload"]["form"],
            {"country[in]": ["DE", "FR"], "db_version": "latest"},
        )
        self.assertEqual(
            get_first["payload"]["form"],
            {"country[in]": "FR,DE", "db_version": "latest"},
        )
        self.assertEqual(
            get_second["payload"]["form"],
            {"country[in]": "DE,FR", "db_version": "latest"},
        )
        self.assertEqual(post_second["data"], post_first["data"])
        self.assertEqual(get_second["data"], post_first["data"])

    def test_data_query_row_order_normalised_while_row_values_keep_order(self):
        ctx = _discodata_provider(parameters=["country", "year"])
        fake = FakeDiscodata(rows=[{"country": "DE", "year": "2024"}])
        row_a = {
            "i": "country",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "DE",
        }
        row_b = {
            "i": "year",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "2024",
        }

        with patch(ADAPTER_POST, side_effect=fake):
            first = connector_data_response(
                ctx, _post_request(body={"data_query": [row_b, row_a]})
            )
            second = connector_data_response(
                ctx, _post_request(body={"data_query": [row_a, row_b]})
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(first["payload"]["data_query"], [row_b, row_a])
        self.assertEqual(second["payload"]["data_query"], [row_a, row_b])
        self.assertEqual(second["data"], first["data"])

        list_ctx = _discodata_provider(path="/site/dq-list", parameters=["country"])
        list_fake = FakeDiscodata(rows=[{"country": "DE"}, {"country": "FR"}])
        with patch(ADAPTER_POST, side_effect=list_fake):
            list_first = connector_data_response(
                list_ctx,
                _post_request(
                    body={
                        "data_query": [
                            {
                                "i": "country",
                                "o": "eea.api.dataconnector.queryparser._contains",
                                "v": ["FR", "DE"],
                            }
                        ]
                    }
                ),
            )
            list_second = connector_data_response(
                list_ctx,
                _post_request(
                    body={
                        "data_query": [
                            {
                                "i": "country",
                                "o": "eea.api.dataconnector.queryparser._contains",
                                "v": ["DE", "FR"],
                            }
                        ]
                    }
                ),
            )

        self.assertEqual(len(list_fake.calls), 2)
        self.assertEqual(list_first["payload"]["data_query"][0]["v"], ["FR", "DE"])
        self.assertEqual(list_second["payload"]["data_query"][0]["v"], ["DE", "FR"])

    def test_non_set_operator_list_keeps_order_in_cache_key(self):
        ctx = _discodata_provider(path="/site/non-set-list", parameters=["year"])
        fake = FakeDiscodata(rows=[])

        with patch(ADAPTER_POST, side_effect=fake):
            first = connector_data_response(
                ctx, _post_request(body={"form": {"year[gte]": [2020, 2024]}})
            )
            second = connector_data_response(
                ctx, _post_request(body={"form": {"year[gte]": [2024, 2020]}})
            )

        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(
            first["payload"]["form"],
            {"year[gte]": [2020, 2024], "db_version": "latest"},
        )
        self.assertEqual(
            second["payload"]["form"],
            {"year[gte]": [2024, 2020], "db_version": "latest"},
        )

    def test_mixed_type_list_values_sort_by_json_repr_without_error(self):
        ctx = _discodata_provider(parameters=["code"])
        fake = FakeDiscodata(rows=[{"code": "b"}, {"code": 1}])

        with patch(ADAPTER_POST, side_effect=fake):
            first = connector_data_response(
                ctx, _post_request(body={"form": {"code": ["b", 1]}})
            )
            second = connector_data_response(
                ctx, _post_request(body={"form": {"code": [1, "b"]}})
            )

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(
            first["payload"]["form"], {"code": ["b", 1], "db_version": "latest"}
        )
        self.assertEqual(
            second["payload"]["form"], {"code": [1, "b"], "db_version": "latest"}
        )
        self.assertEqual(second["data"], first["data"])

    def test_whitespace_empty_and_filter_types_are_not_normalised(self):
        ws_ctx = _discodata_provider(path="/site/ws", parameters=["country"])
        ws_fake = FakeDiscodata(rows=[{"country": "DE"}])
        with patch(ADAPTER_POST, side_effect=ws_fake):
            connector_data_response(ws_ctx, _get_request({"country": "DE"}))
            connector_data_response(ws_ctx, _get_request({"country": " DE "}))

        self.assertEqual(len(ws_fake.calls), 2)
        self.assertIn("country = 'DE'", ws_fake.calls[0][1]["query"])
        self.assertIn("country = ' DE '", ws_fake.calls[1][1]["query"])

        empty_ctx = _discodata_provider(path="/site/empty-val", parameters=["country"])
        empty_fake = FakeDiscodata(rows=[{"country": "DE"}])
        with patch(ADAPTER_POST, side_effect=empty_fake):
            connector_data_response(empty_ctx, _get_request())
            connector_data_response(empty_ctx, _get_request({"country": ""}))

        self.assertEqual(len(empty_fake.calls), 2)
        self.assertNotIn("WHERE", empty_fake.calls[0][1]["query"])
        self.assertIn("country = ''", empty_fake.calls[1][1]["query"])

        type_ctx = _discodata_provider(path="/site/val-type", parameters=["year"])
        type_fake = FakeDiscodata(rows=[{"year": "2024"}, {"year": 2024}])
        with patch(ADAPTER_POST, side_effect=type_fake):
            connector_data_response(
                type_ctx, _post_request(body={"form": {"year": "2024"}})
            )
            connector_data_response(
                type_ctx, _post_request(body={"form": {"year": 2024}})
            )

        self.assertEqual(len(type_fake.calls), 2)
        self.assertIn("year = '2024'", type_fake.calls[0][1]["query"])
        self.assertIn("year = 2024", type_fake.calls[1][1]["query"])


class TestDroppedNameLogging(ConnectorDataSeamBase):
    """Verify WARN on result-column drops and DEBUG on other drops."""

    def test_warns_once_per_provider_and_name_when_dropped_filter_matches_column(
        self,
    ):
        ctx_a = _discodata_provider(path="/site/provider-a", parameters=["country"])
        ctx_b = _discodata_provider(path="/site/provider-b", parameters=["country"])
        fake = FakeDiscodata(
            rows=[
                {"country": "DE", "region": "North"},
                {"country": "DE", "region": "South"},
            ]
        )

        with patch(ADAPTER_POST, side_effect=fake):
            with self.assertLogs(
                "eea.api.dataconnector.payload", level="DEBUG"
            ) as logs_a:
                connector_data_response(ctx_a, _get_request({"region": "North"}))
                connector_data_response(ctx_a, _get_request({"region": "South"}))
            with self.assertLogs(
                "eea.api.dataconnector.payload", level="DEBUG"
            ) as logs_b:
                connector_data_response(ctx_b, _get_request({"region": "North"}))

        warns_a = [r for r in logs_a.records if r.levelno == logging.WARNING]
        warns_b = [r for r in logs_b.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warns_a), 1)
        self.assertEqual(
            warns_a[0].getMessage(),
            "connector-data dropped undeclared filter region "
            "matching a result column on /site/provider-a",
        )
        self.assertEqual(len(warns_b), 1)
        self.assertEqual(
            warns_b[0].getMessage(),
            "connector-data dropped undeclared filter region "
            "matching a result column on /site/provider-b",
        )

    def test_warns_even_on_cache_hit_when_bare_request_populated_cache(self):
        ctx = _discodata_provider(path="/site/cached-warn", parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE", "region": "North"}])

        with patch(ADAPTER_POST, side_effect=fake):
            connector_data_response(ctx, _get_request())
            with self.assertLogs(
                "eea.api.dataconnector.payload", level="WARNING"
            ) as logs:
                connector_data_response(ctx, _get_request({"region": "North"}))

        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(
            logs.records[0].getMessage(),
            "connector-data dropped undeclared filter region "
            "matching a result column on /site/cached-warn",
        )

    def test_empty_parameters_provider_warns_when_dropped_name_matches_column(self):
        ctx = _discodata_provider(path="/site/empty-warn", parameters=[])
        fake = FakeDiscodata(rows=[{"country": "DE"}, {"country": "FR"}])

        with patch(ADAPTER_POST, side_effect=fake), self.assertLogs(
            "eea.api.dataconnector.payload", level="WARNING"
        ) as logs:
            connector_data_response(ctx, _get_request({"country": "DE"}))

        self.assertEqual(len(logs.records), 1)
        self.assertEqual(
            logs.records[0].getMessage(),
            "connector-data dropped undeclared filter country "
            "matching a result column on /site/empty-warn",
        )

    def test_dropped_body_data_query_row_matching_column_warns_and_junk_logs_debug(
        self,
    ):
        ctx = _discodata_provider(path="/site/dq-warn", parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE", "region": "North"}])
        rows = [
            {
                "i": "region",
                "o": "eea.api.dataconnector.queryparser._equal",
                "v": "North",
            },
            {
                "i": "junk",
                "o": "eea.api.dataconnector.queryparser._equal",
                "v": "1",
            },
        ]

        with patch(ADAPTER_POST, side_effect=fake), self.assertLogs(
            "eea.api.dataconnector.payload", level="DEBUG"
        ) as logs:
            connector_data_response(ctx, _post_request(body={"data_query": rows}))

        warns = [r for r in logs.records if r.levelno == logging.WARNING]
        debugs = [r for r in logs.records if r.levelno == logging.DEBUG]
        self.assertEqual(len(warns), 1)
        self.assertEqual(
            warns[0].getMessage(),
            "connector-data dropped undeclared filter region "
            "matching a result column on /site/dq-warn",
        )
        self.assertTrue(any("junk" in r.getMessage() for r in debugs))

    def test_junk_extra_conditions_and_file_drops_log_debug_only(self):
        ctx = _discodata_provider(path="/site/debug-only", parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])
        cond = [{"eq": ["status", {"literal": "active"}]}]

        with patch(ADAPTER_POST, side_effect=fake), self.assertLogs(
            "eea.api.dataconnector.payload", level="DEBUG"
        ) as discodata_logs:
            connector_data_response(
                ctx,
                _post_request(
                    form={"utm_source": "x"},
                    body={
                        "form": {
                            "country": "DE",
                            "cachebust": "1",
                            "extra_conditions": cond,
                        }
                    },
                ),
            )

        discodata_warns = [
            r for r in discodata_logs.records if r.levelno >= logging.WARNING
        ]
        discodata_debugs = "\n".join(
            r.getMessage() for r in discodata_logs.records if r.levelno == logging.DEBUG
        )
        self.assertEqual(discodata_warns, [])
        self.assertIn("cachebust", discodata_debugs)
        self.assertIn("extra_conditions", discodata_debugs)
        self.assertIn("utm_source", discodata_debugs)

        file_ctx = _file_provider(b"country,value\nDE,10\n", path="/site/file-debug")
        with self.assertLogs(
            "eea.api.dataconnector.payload", level="DEBUG"
        ) as file_logs:
            connector_data_response(
                file_ctx, _get_request({"country": "DE", "cachebust": "1"})
            )

        file_warns = [r for r in file_logs.records if r.levelno >= logging.WARNING]
        file_debugs = "\n".join(
            r.getMessage() for r in file_logs.records if r.levelno == logging.DEBUG
        )
        self.assertEqual(file_warns, [])
        self.assertIn("cachebust", file_debugs)


class TestDirectProviderStoredDataQuery(ConnectorDataSeamBase):
    """Pin behaviour change 7: direct provider views apply stored data_query."""

    STORED_DE_FILTER = (
        {
            "i": "country",
            "o": "eea.api.dataconnector.queryparser._equal",
            "v": "DE",
        },
    )

    def test_discodata_direct_provider_applies_stored_data_query(self):
        ctx = _discodata_provider(
            parameters=["t*country"],
            data_query=list(self.STORED_DE_FILTER),
        )
        fake = FakeDiscodata(
            rows=[
                {"country": "DE", "value": 10},
                {"country": "FR", "value": 20},
            ]
        )

        with patch(ADAPTER_POST, side_effect=fake):
            data = DataProviderForConnectors(ctx, _get_request()).provided_data

        self.assertEqual(len(fake.calls), 1)
        self.assertIn("t.country = 'DE'", fake.calls[0][1]["query"])
        self.assertEqual(data["results"], {"country": ["DE"], "value": [10]})

    def test_file_direct_provider_applies_stored_data_query(self):
        ctx = _file_provider(
            b"country,value\nDE,10\nFR,20\n",
            data_query=list(self.STORED_DE_FILTER),
        )

        data = DataProviderForFiles(ctx, _get_request()).provided_data

        self.assertEqual(data["results"], {"country": ["DE"], "value": ["10"]})


class TestEchoedDbVersion(ConnectorDataSeamBase):
    """Verify payload.form always echoes db_version without changing cache or SQL."""

    def test_file_provider_echoes_db_version_and_shares_cache(self):
        ctx = _file_provider(b"country,value\nDE,10\nFR,20\n", path="/site/file-echo")

        bare = connector_data_response(ctx, _get_request())
        # Mutate blob without changing revision to prove cache reuse across db_version.
        ctx.file.data = b"country,value\nDE,999\nFR,20\n"
        v2 = connector_data_response(ctx, _get_request({"db_version": "v2"}))
        ver_a = connector_data_response(ctx, _get_request({"db_version": "a"}))
        ver_b = connector_data_response(ctx, _get_request({"db_version": "b"}))
        post_override = connector_data_response(
            ctx,
            _post_request(
                form={"db_version": "v1"}, body={"form": {"db_version": "v3"}}
            ),
        )

        expected = {"country": ["DE", "FR"], "value": ["10", "20"]}
        self.assertEqual(bare["data"]["results"], expected)
        self.assertEqual(v2["data"]["results"], expected)
        self.assertEqual(ver_a["data"]["results"], expected)
        self.assertEqual(ver_b["data"]["results"], expected)
        self.assertEqual(post_override["data"]["results"], expected)
        self.assertEqual(bare["payload"]["form"], {"db_version": "latest"})
        self.assertEqual(v2["payload"]["form"], {"db_version": "v2"})
        self.assertEqual(ver_a["payload"]["form"], {"db_version": "a"})
        self.assertEqual(ver_b["payload"]["form"], {"db_version": "b"})
        self.assertEqual(post_override["payload"]["form"], {"db_version": "v3"})

    def test_file_provider_invalid_db_version_echoes_latest(self):
        ctx = _file_provider(
            b"country,value\nDE,10\nFR,20\n", path="/site/file-echo-invalid"
        )

        bare = connector_data_response(ctx, _get_request())
        ctx.file.data = b"country,value\nDE,999\nFR,20\n"
        invalid = connector_data_response(ctx, _get_request({"db_version": "a-b"}))

        self.assertEqual(invalid["data"], bare["data"])
        self.assertEqual(invalid["payload"]["form"], {"db_version": "latest"})

    def test_discodata_without_placeholder_echoes_db_version_and_shares_upstream_call(
        self,
    ):
        ctx = _discodata_provider(
            path="/site/disco-echo-no-placeholder",
            sql_query="SELECT * FROM tbl",
            parameters=["country"],
        )
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            ver_a = connector_data_response(
                ctx, _get_request({"country": "DE", "db_version": "v1"})
            )
            ver_b = connector_data_response(
                ctx, _get_request({"country": "DE", "db_version": "v2"})
            )
            omitted = connector_data_response(ctx, _get_request({"country": "DE"}))

        self.assertEqual(len(fake.calls), 1)
        upstream_sql = fake.calls[0][1]["query"]
        self.assertNotIn("v1", upstream_sql)
        self.assertNotIn("v2", upstream_sql)
        self.assertNotIn("latest", upstream_sql)
        self.assertEqual(
            ver_a["payload"]["form"], {"country": "DE", "db_version": "v1"}
        )
        self.assertEqual(
            ver_b["payload"]["form"], {"country": "DE", "db_version": "v2"}
        )
        self.assertEqual(
            omitted["payload"]["form"], {"country": "DE", "db_version": "latest"}
        )
        self.assertEqual(ver_b["data"], ver_a["data"])
        self.assertEqual(omitted["data"], ver_a["data"])


class TestImplicitVirtualIdParameter(ConnectorDataSeamBase):
    """Verify implicit virtual_id_parameter declaration, caching and requirement."""

    def _rows_by_id(self, sent):
        sql = sent.get("query", "")
        if "'1435'" in sql:
            return {"results": [{"id_eunis": "1435", "name": "Lynx"}]}
        if "'2000'" in sql:
            return {"results": [{"id_eunis": "2000", "name": "Wolf"}]}
        return {
            "results": [
                {"id_eunis": "1435", "name": "Lynx"},
                {"id_eunis": "2000", "name": "Wolf"},
            ]
        }

    def test_virtual_page_filters_and_caches_with_undeclared_virtual_id_parameter(self):
        parent = ProviderContext(path="/site/species")
        ctx_a = _discodata_provider(
            path="/site/species/1435",
            parameters=[],
            virtual_id_parameter="id_eunis",
            is_virtual=True,
            parent=parent,
        )
        ctx_b = _discodata_provider(
            path="/site/species/2000",
            parameters=[],
            virtual_id_parameter="id_eunis",
            is_virtual=True,
            parent=parent,
        )
        fake = FakeDiscodata(responder=self._rows_by_id)

        with patch(ADAPTER_POST, side_effect=fake):
            resp_a = connector_data_response(ctx_a, _get_request({"id_eunis": "1435"}))
            resp_b = connector_data_response(ctx_b, _get_request({"id_eunis": "2000"}))
            resp_a_cached = connector_data_response(
                ctx_a, _get_request({"id_eunis": "1435"})
            )

        self.assertEqual(len(fake.calls), 2)
        self.assertIn("id_eunis = '1435'", fake.calls[0][1]["query"])
        self.assertIn("id_eunis = '2000'", fake.calls[1][1]["query"])
        self.assertEqual(
            resp_a["data"]["results"], {"id_eunis": ["1435"], "name": ["Lynx"]}
        )
        self.assertEqual(
            resp_b["data"]["results"], {"id_eunis": ["2000"], "name": ["Wolf"]}
        )
        self.assertEqual(resp_a_cached["data"], resp_a["data"])

    def test_explicit_table_qualified_parameter_wins_over_implicit_virtual_id(self):
        parent = ProviderContext(path="/site/species")
        ctx = _discodata_provider(
            path="/site/species/1435",
            sql_query="SELECT s.* FROM species s",
            parameters=["s*id_eunis"],
            virtual_id_parameter="id_eunis",
            is_virtual=True,
            parent=parent,
        )
        fake = FakeDiscodata(responder=self._rows_by_id)

        with patch(ADAPTER_POST, side_effect=fake):
            connector_data_response(ctx, _get_request({"id_eunis": "1435"}))

        self.assertEqual(len(fake.calls), 1)
        self.assertIn("s.id_eunis = '1435'", fake.calls[0][1]["query"])

    def test_virtual_page_requires_virtual_id_parameter_while_container_keeps_it_optional(
        self,
    ):
        container = _discodata_provider(
            path="/site/species",
            parameters=[],
            virtual_id_parameter="id_eunis",
        )
        virtual = _discodata_provider(
            path="/site/species/1435",
            parameters=[],
            virtual_id_parameter="id_eunis",
            is_virtual=True,
            parent=container,
        )
        fake = FakeDiscodata(responder=self._rows_by_id)

        with patch(ADAPTER_POST, side_effect=fake):
            missing = connector_data_response(virtual, _get_request())
            container_bare = connector_data_response(container, _get_request())
            container_a = connector_data_response(
                container, _get_request({"id_eunis": "1435"})
            )
            container_b = connector_data_response(
                container, _get_request({"id_eunis": "2000"})
            )

        self.assertEqual(missing["data"]["results"], {})
        self.assertEqual(len(fake.calls), 3)
        self.assertNotIn("WHERE", fake.calls[0][1]["query"])
        self.assertEqual(
            container_bare["data"]["results"],
            {"id_eunis": ["1435", "2000"], "name": ["Lynx", "Wolf"]},
        )
        self.assertEqual(
            container_a["data"]["results"], {"id_eunis": ["1435"], "name": ["Lynx"]}
        )
        self.assertEqual(
            container_b["data"]["results"], {"id_eunis": ["2000"], "name": ["Wolf"]}
        )

    def test_unexpanded_connector_data_omits_data_placeholder(self):
        ctx = _discodata_provider(parameters=["country"])
        fake = FakeDiscodata(rows=[{"country": "DE"}])

        with patch(ADAPTER_POST, side_effect=fake):
            unexpanded = ConnectorData(ctx, _get_request({"country": "DE"}))(
                expand=False
            )["connector-data"]
            expanded = ConnectorData(ctx, _get_request({"country": "DE"}))(expand=True)[
                "connector-data"
            ]

        self.assertEqual(len(fake.calls), 1)
        self.assertNotIn("data", unexpanded)
        self.assertEqual(set(unexpanded.keys()), {"@id", "path", "payload"})
        self.assertEqual(expanded["data"]["results"], {"country": ["DE"]})

    def test_virtual_id_is_pinned_for_file_provider_requests(self):
        csv_blob = (
            b"book_id,title,genre\n"
            b"BK0001,Pride and Prejudice,Romance\n"
            b"BK0002,Moby-Dick,Adventure\n"
        )
        parent = ProviderContext(path="/site/books")
        stored_id = {
            "i": "book_id",
            "o": "plone.app.querystring.operation.string.is",
            "v": ["BK0001"],
        }
        ctx = _file_provider(
            csv_blob,
            path="/site/books/BK0001",
            data_query=[stored_id],
            virtual_id_parameter="book_id",
            is_virtual=True,
            parent=parent,
        )

        romance = connector_data_response(
            ctx,
            _post_request(
                body={
                    "data_query": [
                        {
                            "i": "genre",
                            "o": "plone.app.querystring.operation.string.is",
                            "v": ["Romance"],
                        }
                    ]
                }
            ),
        )
        adventure = connector_data_response(
            ctx,
            _post_request(
                body={
                    "data_query": [
                        {
                            "i": "genre",
                            "o": "plone.app.querystring.operation.string.is",
                            "v": ["Adventure"],
                        }
                    ]
                }
            ),
        )
        other_id = connector_data_response(
            ctx,
            _post_request(
                body={
                    "data_query": [
                        {
                            "i": "book_id",
                            "o": "plone.app.querystring.operation.string.is",
                            "v": ["BK0002"],
                        }
                    ]
                }
            ),
        )
        other_id_form = connector_data_response(
            ctx, _post_request(body={"form": {"book_id": "BK0002"}})
        )
        bare = connector_data_response(ctx, _post_request(body={}))

        self.assertEqual(
            romance["data"]["results"],
            {
                "book_id": ["BK0001"],
                "title": ["Pride and Prejudice"],
                "genre": ["Romance"],
            },
        )
        self.assertEqual(adventure["data"]["results"], {})
        self.assertEqual(other_id["data"]["results"], romance["data"]["results"])
        self.assertEqual(other_id_form["data"]["results"], romance["data"]["results"])
        self.assertEqual(bare["data"]["results"], romance["data"]["results"])

    def test_virtual_id_is_pinned_for_discodata_provider_requests(self):
        parent = ProviderContext(path="/site/books")
        stored_id = {
            "i": "book_id",
            "o": "plone.app.querystring.operation.string.is",
            "v": ["BK0001"],
        }
        ctx = _discodata_provider(
            path="/site/books/BK0001",
            parameters=["genre"],
            data_query=[stored_id],
            virtual_id_parameter="book_id",
            is_virtual=True,
            parent=parent,
        )

        def _responder(sent):
            sql = sent.get("query", "")
            rows = [
                {
                    "book_id": "BK0001",
                    "title": "Pride and Prejudice",
                    "genre": "Romance",
                },
                {"book_id": "BK0002", "title": "Moby-Dick", "genre": "Adventure"},
            ]
            if "'BK0001'" in sql:
                rows = [r for r in rows if r["book_id"] == "BK0001"]
            elif "'BK0002'" in sql:
                rows = [r for r in rows if r["book_id"] == "BK0002"]
            if "'Romance'" in sql:
                rows = [r for r in rows if r["genre"] == "Romance"]
            elif "'Adventure'" in sql:
                rows = [r for r in rows if r["genre"] == "Adventure"]
            return {"results": rows}

        fake = FakeDiscodata(responder=_responder)

        with patch(ADAPTER_POST, side_effect=fake):
            romance = connector_data_response(
                ctx,
                _post_request(
                    body={
                        "data_query": [
                            {
                                "i": "genre",
                                "o": "plone.app.querystring.operation.string.is",
                                "v": ["Romance"],
                            }
                        ]
                    }
                ),
            )
            adventure = connector_data_response(
                ctx,
                _post_request(
                    body={
                        "data_query": [
                            {
                                "i": "genre",
                                "o": "plone.app.querystring.operation.string.is",
                                "v": ["Adventure"],
                            }
                        ]
                    }
                ),
            )
            other_id = connector_data_response(
                ctx,
                _post_request(
                    body={
                        "data_query": [
                            {
                                "i": "book_id",
                                "o": "plone.app.querystring.operation.string.is",
                                "v": ["BK0002"],
                            }
                        ]
                    }
                ),
            )
            other_id_form = connector_data_response(
                ctx, _post_request(body={"form": {"book_id": "BK0002"}})
            )
            bare = connector_data_response(ctx, _post_request(body={}))

        self.assertEqual(
            romance["data"]["results"],
            {
                "book_id": ["BK0001"],
                "title": ["Pride and Prejudice"],
                "genre": ["Romance"],
            },
        )
        self.assertEqual(adventure["data"]["results"], {})
        self.assertEqual(other_id["data"]["results"], romance["data"]["results"])
        self.assertEqual(other_id_form["data"]["results"], romance["data"]["results"])
        self.assertEqual(bare["data"]["results"], romance["data"]["results"])
        # other_id, other_id_form and bare share the same cache entry.
        self.assertEqual(len(fake.calls), 3)
        for _, sent in fake.calls:
            self.assertIn("book_id = 'BK0001'", sent["query"])


class TestVirtualContainerStoredFilters(ConnectorDataSeamBase):
    """Verify stored filter merging and page-vs-endpoint rules for virtual contexts."""

    _BOOKS_CSV = (
        b"book_id,language,genre,title\n"
        b"BK0001,English,Romance,Pride and Prejudice\n"
        b"BK0002,French,Romance,Madame Bovary\n"
        b"BK0007,English,Adventure,Moby-Dick\n"
        b"BK0008,English,Romance,Emma\n"
    )
    _BOOKS_ROWS = (
        {
            "book_id": "BK0001",
            "language": "English",
            "genre": "Romance",
            "title": "Pride and Prejudice",
        },
        {
            "book_id": "BK0002",
            "language": "French",
            "genre": "Romance",
            "title": "Madame Bovary",
        },
        {
            "book_id": "BK0007",
            "language": "English",
            "genre": "Adventure",
            "title": "Moby-Dick",
        },
        {
            "book_id": "BK0008",
            "language": "English",
            "genre": "Romance",
            "title": "Emma",
        },
    )

    @staticmethod
    def _qrow(index, value):
        return {
            "i": index,
            "o": "plone.app.querystring.operation.string.is",
            "v": [value],
        }

    def _books_responder(self, sent):
        sql = sent.get("query", "")
        rows = list(self._BOOKS_ROWS)
        for col in ("book_id", "language", "genre"):
            for val in (
                "BK0001",
                "BK0002",
                "BK0007",
                "BK0008",
                "English",
                "French",
                "Romance",
                "Adventure",
            ):
                if f"{col} = '{val}'" in sql:
                    rows = [r for r in rows if r[col] == val]
        return {"results": rows}

    def test_csv_six_table_cells_page_defaults_and_payload_consistency(self):
        container_query = [
            self._qrow("book_id", "BK0001"),
            self._qrow("language", "English"),
        ]
        container = _file_provider(
            self._BOOKS_CSV,
            path="/site/books",
            data_query=container_query,
            virtual_id_parameter="book_id",
        )
        virtual_query = [
            self._qrow("language", "English"),
            self._qrow("book_id", "BK0001"),
        ]
        virtual = _file_provider(
            self._BOOKS_CSV,
            path="/site/books/BK0001",
            data_query=virtual_query,
            virtual_id_parameter="book_id",
            is_virtual=True,
            parent=container,
        )

        # Container endpoint: drops book_id default, keeps language=English preset.
        c_bare = connector_data_response(container, _get_request())
        c_romance = connector_data_response(
            container,
            _post_request(body={"data_query": [self._qrow("genre", "Romance")]}),
        )
        c_bk0007 = connector_data_response(
            container,
            _post_request(body={"data_query": [self._qrow("book_id", "BK0007")]}),
        )
        c_french = connector_data_response(
            container,
            _post_request(body={"data_query": [self._qrow("language", "French")]}),
        )
        self.assertEqual(
            c_bare["data"]["results"]["book_id"], ["BK0001", "BK0007", "BK0008"]
        )
        self.assertEqual(c_romance["data"]["results"]["book_id"], ["BK0001", "BK0008"])
        self.assertEqual(c_bk0007["data"]["results"]["book_id"], ["BK0007"])
        self.assertEqual(c_french["data"]["results"]["book_id"], ["BK0002"])

        # Virtual page endpoint: keeps preset AND pins book_id=BK0001.
        v_bare = connector_data_response(virtual, _get_request())
        v_romance = connector_data_response(
            virtual,
            _post_request(body={"data_query": [self._qrow("genre", "Romance")]}),
        )
        v_adventure = connector_data_response(
            virtual,
            _post_request(body={"data_query": [self._qrow("genre", "Adventure")]}),
        )
        v_bk0007 = connector_data_response(
            virtual,
            _post_request(body={"data_query": [self._qrow("book_id", "BK0007")]}),
        )
        self.assertEqual(v_bare["data"]["results"]["book_id"], ["BK0001"])
        self.assertEqual(v_romance["data"]["results"]["book_id"], ["BK0001"])
        self.assertEqual(v_adventure["data"]["results"], {})
        self.assertEqual(v_bk0007["data"]["results"]["book_id"], ["BK0001"])

        # Container page expansion keeps ID default; POST with page's data_query matches.
        c_page = ConnectorData(container, _get_request())(expand=True)["connector-data"]
        c_block = connector_data_response(
            container, _post_request(body={"data_query": container_query})
        )
        self.assertEqual(c_page["data"]["results"]["book_id"], ["BK0001"])
        self.assertEqual(c_block["payload"], c_page["payload"])
        self.assertEqual(c_block["data"], c_page["data"])

        # Virtual page expansion and POST with page's data_query match.
        v_page = ConnectorData(virtual, _get_request())(expand=True)["connector-data"]
        v_block = connector_data_response(
            virtual, _post_request(body={"data_query": virtual_query})
        )
        self.assertEqual(v_block["payload"], v_page["payload"])
        self.assertEqual(v_block["data"], v_page["data"])

    def test_discodata_six_table_cells_page_defaults_and_sql_where(self):
        container_query = [
            self._qrow("book_id", "BK0001"),
            self._qrow("language", "English"),
        ]
        container = _discodata_provider(
            path="/site/books",
            parameters=["language", "genre"],
            data_query=container_query,
            virtual_id_parameter="book_id",
        )
        virtual_query = [
            self._qrow("language", "English"),
            self._qrow("book_id", "BK0001"),
        ]
        virtual = _discodata_provider(
            path="/site/books/BK0001",
            parameters=["language", "genre"],
            data_query=virtual_query,
            virtual_id_parameter="book_id",
            is_virtual=True,
            parent=container,
        )
        fake = FakeDiscodata(responder=self._books_responder)

        with patch(ADAPTER_POST, side_effect=fake):
            c_bare = connector_data_response(container, _get_request())
            c_romance = connector_data_response(
                container,
                _post_request(body={"data_query": [self._qrow("genre", "Romance")]}),
            )
            c_bk0007 = connector_data_response(
                container,
                _post_request(body={"data_query": [self._qrow("book_id", "BK0007")]}),
            )
            v_bare = connector_data_response(virtual, _get_request())
            v_romance = connector_data_response(
                virtual,
                _post_request(body={"data_query": [self._qrow("genre", "Romance")]}),
            )
            v_bk0007 = connector_data_response(
                virtual,
                _post_request(body={"data_query": [self._qrow("book_id", "BK0007")]}),
            )
            c_page = ConnectorData(container, _get_request())(expand=True)[
                "connector-data"
            ]
            c_block = connector_data_response(
                container, _post_request(body={"data_query": container_query})
            )

        self.assertEqual(
            c_bare["data"]["results"]["book_id"], ["BK0001", "BK0007", "BK0008"]
        )
        self.assertNotIn("book_id", fake.calls[0][1]["query"])
        self.assertIn("language = 'English'", fake.calls[0][1]["query"])

        self.assertEqual(c_romance["data"]["results"]["book_id"], ["BK0001", "BK0008"])
        self.assertNotIn("book_id", fake.calls[1][1]["query"])
        self.assertIn("language = 'English'", fake.calls[1][1]["query"])
        self.assertIn("genre = 'Romance'", fake.calls[1][1]["query"])

        self.assertEqual(c_bk0007["data"]["results"]["book_id"], ["BK0007"])
        self.assertIn("book_id = 'BK0007'", fake.calls[2][1]["query"])
        self.assertIn("language = 'English'", fake.calls[2][1]["query"])

        self.assertEqual(v_bare["data"]["results"]["book_id"], ["BK0001"])
        self.assertIn("book_id = 'BK0001'", fake.calls[3][1]["query"])
        self.assertIn("language = 'English'", fake.calls[3][1]["query"])

        self.assertEqual(v_romance["data"]["results"]["book_id"], ["BK0001"])
        self.assertIn("book_id = 'BK0001'", fake.calls[4][1]["query"])
        self.assertIn("language = 'English'", fake.calls[4][1]["query"])
        self.assertIn("genre = 'Romance'", fake.calls[4][1]["query"])

        # v_bk0007 shares v_bare's cache entry; c_block shares c_page's cache entry.
        self.assertEqual(v_bk0007["data"], v_bare["data"])
        self.assertEqual(c_page["data"]["results"]["book_id"], ["BK0001"])
        self.assertEqual(c_block["payload"], c_page["payload"])
        self.assertEqual(c_block["data"], c_page["data"])
        self.assertEqual(len(fake.calls), 6)

    def test_non_virtual_connector_keeps_replace_semantics(self):
        ctx = _file_provider(
            self._BOOKS_CSV,
            path="/site/plain-books",
            data_query=[self._qrow("language", "English")],
        )
        # Non-virtual: sending genre=Romance replaces language=English instead of merging.
        resp = connector_data_response(
            ctx, _post_request(body={"data_query": [self._qrow("genre", "Romance")]})
        )
        self.assertEqual(
            resp["data"]["results"]["book_id"], ["BK0001", "BK0002", "BK0008"]
        )

    def test_numeric_vs_string_matching_for_virtual_page_int_column_and_edge_cases(
        self,
    ):
        from eea.api.dataconnector.queryfilter import _matches

        self.assertTrue(_matches(5, "5"))
        self.assertTrue(_matches("5", 5))
        self.assertTrue(_matches(5.0, "5"))
        self.assertTrue(_matches(5.5, "5.5"))
        self.assertFalse(_matches(5, "05"))
        self.assertFalse(_matches(5, "5.0"))
        self.assertFalse(_matches("05", 5))
        self.assertFalse(_matches("5.0", 5))
        self.assertFalse(_matches(True, 1))
        self.assertFalse(_matches(True, "1"))
        self.assertFalse(_matches(False, "0"))
        self.assertFalse(_matches(None, "None"))
        self.assertTrue(_matches(None, [None]))
        self.assertTrue(_matches(True, [True]))

        parent = ProviderContext(path="/site/species")
        virtual = _discodata_provider(
            path="/site/species/1435",
            data_query=[self._qrow("id_eunis", "1435")],
            virtual_id_parameter="id_eunis",
            is_virtual=True,
            parent=parent,
        )
        fake = FakeDiscodata(
            rows=[
                {"id_eunis": 1435, "name": "Lynx lynx"},
                {"id_eunis": 2000, "name": "Canis lupus"},
            ]
        )
        with patch(ADAPTER_POST, side_effect=fake):
            resp = connector_data_response(virtual, _get_request())

        self.assertEqual(
            resp["data"]["results"],
            {"id_eunis": [1435], "name": ["Lynx lynx"]},
        )

    def test_csv_virtual_page_with_missing_id_column_returns_empty_not_whole_file(self):
        parent = ProviderContext(path="/site/books")
        virtual = _file_provider(
            self._BOOKS_CSV,
            path="/site/books/BK0001",
            data_query=[self._qrow("missing_col", "BK0001")],
            virtual_id_parameter="missing_col",
            is_virtual=True,
            parent=parent,
        )
        resp = connector_data_response(virtual, _get_request())
        self.assertEqual(resp["data"]["results"], {})

    def test_dropped_pinned_id_override_is_logged(self):
        parent = ProviderContext(path="/site/books")
        virtual = _file_provider(
            self._BOOKS_CSV,
            path="/site/books/BK0001",
            data_query=[self._qrow("book_id", "BK0001")],
            virtual_id_parameter="book_id",
            is_virtual=True,
            parent=parent,
        )
        with self.assertLogs("eea.api.dataconnector.payload", level="DEBUG") as logs:
            connector_data_response(
                virtual,
                _post_request(body={"data_query": [self._qrow("book_id", "BK0007")]}),
            )
        self.assertTrue(
            any("book_id" in rec.getMessage() for rec in logs.records),
            logs.output,
        )

    def test_whitespace_and_multi_statement_sql_raise_value_error(self):
        fake = FakeDiscodata(rows=[{"country": "DE"}])
        for bad_sql in ("   ", "SELECT 1; SELECT 2"):
            ctx = _discodata_provider(path="/site/bad-sql", sql_query=bad_sql)
            with patch(ADAPTER_POST, side_effect=fake), self.assertRaises(ValueError):
                connector_data_response(ctx, _get_request())

        list_ctx = _discodata_provider(path="/site/list-sql", sql_query="SELECT 1")
        list_parse = patch(
            "eea.api.dataconnector.queryparser.getParsedSQLQuery",
            return_value=[{"select": 1}, {"select": 2}],
        )
        with patch(ADAPTER_POST, side_effect=fake), list_parse, self.assertRaises(
            ValueError
        ):
            connector_data_response(list_ctx, _get_request())

        self.assertEqual(fake.calls, [])


def test_suite():
    """Test suite."""
    return unittest.defaultTestLoader.loadTestsFromName(__name__)
