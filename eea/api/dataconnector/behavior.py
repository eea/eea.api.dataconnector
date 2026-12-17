"""behavior module"""

import csv
import logging

from Acquisition import aq_base
from plone.app.dexterity.behaviors.metadata import DCFieldProperty, MetadataBase
from plone.dexterity.interfaces import IDexterityContent
from zope.component import adapter
from zope.interface import implementer
from zope.publisher.interfaces.browser import IBrowserRequest

from eea.api.dataconnector.filterkeys import virtual_id_parameter
from eea.api.dataconnector.io_csv import iter_csv_rows
from eea.api.dataconnector.queryfilter import filteredData
from eea.api.dataconnector.queryparser import computeDataQuery
from eea.api.dataconnector.utils import parse_positive_int


from .interfaces import (
    IConnectorDataParameters,
    IDataConnector,
    IDataProvider,
    IMaps,
    IMapVisualization,
    ITableauVisualization,
    IFileDataProvider,
    IElasticConnector,
    IFigureNote,
)

logger = logging.getLogger(__name__)


@implementer(IDataConnector)
@adapter(IDexterityContent)
class DataConnector(MetadataBase):
    """Allow data connectivity to discodata

    See http://discomap.eea.europa.eu/App/SqlEndpoint/Browser.aspx
    """

    endpoint_url = DCFieldProperty(IDataConnector["endpoint_url"])
    sql_query = DCFieldProperty(IDataConnector["sql_query"])
    parameters = DCFieldProperty(IDataConnector["parameters"])
    required_parameters = DCFieldProperty(IDataConnector["required_parameters"])
    collate = DCFieldProperty(IDataConnector["collate"])
    readme = DCFieldProperty(IDataConnector["readme"])


def _row_to_dict(headers, row):
    """Map one CSV data row to a dict keyed by header column names."""
    return {
        (headers[idx] if idx < len(headers) else f"column_{idx + 1}"): cell
        for idx, cell in enumerate(row)
    }


@implementer(IDataProvider)
@adapter(IFileDataProvider, IBrowserRequest)
class DataProviderForFiles:
    """Behavior implementation for content types with a File primary field"""

    def __init__(self, context, request):
        self.context = context
        self.request = request

    def fileToJson(self, file):
        """Convert binary file data to JSON"""
        rows = iter_csv_rows(file)
        if rows is None:
            return None
        try:
            headers = next(rows, None)
            if headers is None:
                return []
            return [_row_to_dict(headers, row) for row in rows]
        except csv.Error:
            return None

    @property
    def provided_data(self):
        """provided data"""
        file = self.context.file
        if not file:
            return {"results": {}, "metadata": {}}

        data = self.fileToJson(file)
        if not data:
            return {"results": {}, "metadata": {}}

        form, data_query = computeDataQuery(self.context, self.request)
        if getattr(aq_base(self.context), "is_virtual", False):
            vparam = virtual_id_parameter(self.context)
            if vparam and (
                vparam not in data[0]
                or not any(
                    isinstance(row, dict) and row.get("i") == vparam
                    for row in data_query
                )
            ):
                return {"results": {}, "metadata": {}}

        page = parse_positive_int(form.get("p"))
        nr_of_hits = parse_positive_int(form.get("nrOfHits"))
        if page and nr_of_hits:
            data = data[(page - 1) * nr_of_hits : page * nr_of_hits]

        return {
            "results": filteredData(data, data_query),
            "metadata": {},
        }


@implementer(IDataProvider)
@adapter(IElasticConnector, IBrowserRequest)
class DataProviderForElasticCSVWidget:
    """Behavior implementation for CT with elastic_csv_widget field"""

    def __init__(self, context, request):
        self.context = context
        self.request = request

    @property
    def provided_data(self):
        """provided data"""

        widget = getattr(self.context, "elastic_csv_widget", None)

        data = widget["tableData"] if widget else {}

        return {
            "results": data,
            "metadata": {},  # Add metadata if needed
        }


class Maps(MetadataBase):
    """Standard Fise Metadata adaptor"""

    maps = DCFieldProperty(IMaps["maps"])


class MapViewVisualization(MetadataBase):
    """Standard ArcGIS Map View adaptor"""

    map_visualization_data = DCFieldProperty(
        IMapVisualization["map_visualization_data"]
    )


class TableauViewVisualization(MetadataBase):
    """Standard Tableau View adaptor"""

    tableau_visualization = DCFieldProperty(
        ITableauVisualization["tableau_visualization"]
    )


class ConnectorDataParameters(MetadataBase):
    """Provide predefined connector data for parameters"""

    data_query = DCFieldProperty(IConnectorDataParameters["data_query"])


class ElasticConnectorWidget(MetadataBase):
    """Build csv data from ES data"""

    elastic_csv_widget = DCFieldProperty(IElasticConnector["elastic_csv_widget"])


class FigureNoteField(MetadataBase):
    """Insert Figure Note field"""

    figure_note = DCFieldProperty(IFigureNote["figure_note"])
