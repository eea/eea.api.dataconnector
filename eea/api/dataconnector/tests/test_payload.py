"""Tests for canonical connector request payloads."""

import unittest
from types import SimpleNamespace

from zope.interface import alsoProvides

from eea.api.dataconnector.interfaces import IConnectorDataProvider
from eea.api.dataconnector.payload import canonicalize_request


def _discodata_context(parameters=None, sql_query="SELECT * FROM tbl"):
    ctx = SimpleNamespace(parameters=list(parameters or []), sql_query=sql_query)
    alsoProvides(ctx, IConnectorDataProvider)
    return ctx


class TestCanonicalForm(unittest.TestCase):
    """Tests for canonicalize_request."""

    def test_excludes_rest_expansion_parameters(self):
        ctx = _discodata_context(
            parameters=["facilityLocalId", "expander"],
            sql_query="SELECT * FROM db.DB_VERSION.tbl",
        )
        form, data_query, _ = canonicalize_request(
            ctx,
            {
                "expand": "",
                "expand.navigation.depth": "3",
                "facilityLocalId": "5000671",
                "expander": "preserved",
            },
        )
        self.assertEqual(
            form,
            {
                "facilityLocalId": "5000671",
                "expander": "preserved",
                "db_version": "latest",
            },
        )
        self.assertEqual(data_query, [])

    def test_body_values_override_url_values(self):
        ctx = _discodata_context(
            parameters=["facilityLocalId"],
            sql_query="SELECT * FROM db.DB_VERSION.tbl",
        )
        form, data_query, _ = canonicalize_request(
            ctx,
            {"facilityLocalId": "old", "db_version": "v1"},
            {
                "facilityLocalId": "new",
                "db_version": "v2",
                "expand": "navigation",
            },
        )
        self.assertEqual(form, {"facilityLocalId": "new", "db_version": "v2"})
        self.assertEqual(data_query, [])

    def test_omitted_and_empty_db_version_mean_latest_when_placeholder_present(self):
        ctx = _discodata_context(sql_query="SELECT * FROM db.DB_VERSION.tbl")
        self.assertEqual(canonicalize_request(ctx, {})[0], {"db_version": "latest"})
        self.assertEqual(
            canonicalize_request(ctx, {"db_version": ""})[0],
            {"db_version": "latest"},
        )
