"""queryparser module"""

import re
from collections import namedtuple
from mo_sql_parsing import parse_sqlserver as parse
from plone.registry.interfaces import IRegistry
from plone.restapi.deserializer import json_body
from zope.component import getUtility
from zope.dottedname.resolve import resolve

from eea.api.dataconnector.filterkeys import (
    effective_parameters,
    effective_required_parameters,
    getParameters as getParameters,
    parse_filter_key,
)
from eea.api.dataconnector.payload import (
    CONTROL_KEYS,
    canonicalize_request,
    is_endpoint_request,
)

Row = namedtuple("Row", ["index", "values", "table", "collate"])
_DISCODATA_CONTROL_KEYS = CONTROL_KEYS | frozenset(("db_version",))


def _canonical_request(context, request):
    body = json_body(request)
    form, data_query, _ = canonicalize_request(
        context,
        request.form,
        body.get("form", {}),
        body.get("data_query"),
        is_endpoint=is_endpoint_request(request),
    )
    return form, data_query


def _filter_rows(form, excluded_keys=CONTROL_KEYS):
    return getDataQuery(
        {key: value for key, value in form.items() if key not in excluded_keys}
    )


def buildConditions(context, data_query, parameters=None):
    """Build mo-sql-parsing WHERE condition dicts for declared rows in ``data_query``."""
    parameters = effective_parameters(context) if parameters is None else parameters
    if not parameters or not data_query:
        return []
    reg = getUtility(IRegistry)
    collate = getattr(context, "collate", None)
    conditions = []
    for row in data_query:
        index = row.get("i", None)
        if index not in parameters:
            continue
        operator = row.get("o", None)
        value = row.get("v", None)
        table = parameters.get(index)
        function_path = operator
        if "eea.api.dataconnector.queryparser" not in operator:
            function_path = reg["%s.operation" % operator].replace(
                "plone.app.querystring", "eea.api.dataconnector"
            )
        parsed_row = Row(index=index, values=value, table=table, collate=collate)
        parser = resolve(function_path)
        condition = parser(parsed_row)
        if condition:
            if isinstance(condition, list):
                condition = {"and": condition}
            conditions.append(condition)
    return conditions


def require_parsed_sql(parsed):
    """Ensure parsed SQL is a non-empty dict (reject empty or multi-statement SQL)."""
    if not parsed or not isinstance(parsed, dict):
        raise ValueError("Connector has no usable sql_query")
    return parsed


def parseQuery(context, request):
    """parse query"""
    form, data_query = _canonical_request(context, request)
    parameters = effective_parameters(context)
    form_data_query = _filter_rows(form, _DISCODATA_CONTROL_KEYS)
    _data_query = mergeLists(data_query, form_data_query)
    db_version = form.get("db_version") or "latest"
    try:
        sql_parsed = getParsedSQLQuery(context, db_version)
    except Exception as err:
        raise ValueError(f"Could not parse connector SQL: {err}") from err
    sql_parsed = require_parsed_sql(sql_parsed)
    required_parameters = effective_required_parameters(context)
    # Get indexes
    __data_query = []
    __indexes = []

    for row in _data_query:
        _index = row.get("i")
        if not parameters:
            break
        if _index not in parameters:
            continue
        __data_query.append(row)
        __indexes.append(_index)

    # Check if required parameters exists in data_query
    if not hasRequiredParameters(required_parameters, __indexes):
        return None

    conditions = buildConditions(context, __data_query, parameters=parameters)

    return {
        "query": sql_parsed,
        "conditions": conditions,
        "form": form,
        "data_query": _data_query,
    }


# Helpers
def mergeLists(list_1, list_2):
    """merge lists"""
    new_list = list_1
    for item in list_2:
        if item not in new_list:
            new_list.append(item)
    return new_list


def combine(str_1, str_2):
    """combine two strings as table.param"""
    if str_1 and str_2:
        return "{}.{}".format(str_1, str_2)
    return str_2


def getParsedSQLQuery(context, db_version):
    """get parsed sql query"""
    sql = (getattr(context, "sql_query", None) or "").strip()
    if not sql:
        return None
    return parse(
        re.sub(
            r"\/\*[\s\S]*?\*\/",
            "",
            sql.replace("DB_VERSION", db_version),
        )
    )


def hasRequiredParameters(required_parameters, parameters):
    """check if required_parameters are satisfied"""
    if not required_parameters:
        return True
    for param in required_parameters:
        if param not in parameters:
            return False
    return True


def getValue(form, parameter):
    """get value from request form"""
    value = None
    field = parameter.get("i")
    op = parameter.get("o")
    op = op if op else ""
    composedParameter = field + op
    value = form.get(composedParameter)
    return value


def getDataQuery(form):
    """get data query"""
    data = []
    for expression in form:
        value = form.get(expression)
        index, op, data_type = parse_filter_key(expression)
        op = op or ("contains" if isinstance(value, list) else "equal")
        data.append(
            {
                "i": index,
                "o": "eea.api.dataconnector.queryparser._" + op,
                "v": convertValue(value, data_type),
            }
        )
    return data


def convertValue(value, dataType):
    """convert value to data type"""
    if dataType == "int":
        return int(value)
    if dataType == "float":
        return float(value)
    return value


def computeDataQuery(context, request):
    """compute data_query"""
    form, data_query = _canonical_request(context, request)
    form_data_query = _filter_rows(form)
    return form, mergeLists(data_query, form_data_query)


def getWhereStatement(row, op="eq"):
    """get where statement"""
    collate = row.collate
    index = combine(row.table, row.index)
    values = row.values
    if op in ["in", "nin"] and isinstance(row.values, str):
        values = row.values.split(",")
    isList = isinstance(values, list)
    isString = False
    value = None
    if op in ["in", "nin"] and isList:
        value = values
        if isinstance(values[0], str):
            isString = True
    elif isList and len(values) == 1:
        value = values[0]
        if isinstance(values[0], str):
            isString = True
    elif isinstance(values, str):
        value = values
        isString = True
    else:
        value = values
    if isString:
        if collate and op not in ["in", "nin"]:
            return {op: [index, {"collate": [{"literal": value}, collate]}]}
        return {op: [index, {"literal": value}]}
    return {op: [index, value]}


# Query operators


def _default(row, op="eq"):
    """defaupt where statement generator"""
    where_statement = getWhereStatement(row, op)
    if where_statement:
        return where_statement
    if isinstance(row.values, list):
        return [
            _default(
                Row(
                    index=row.index,
                    values=value,
                    table=row.table,
                    collate=row.collate,
                ),
                op,
            )
            for value in row.values
        ]
    return where_statement


# From query string


def _eq(row):
    """equal"""
    return _default(row)


def _ne(row):
    """not equal"""
    return _default(row, "ne")


def _like(row):
    """like"""
    return _default(row, "like")


def _not_like(row):
    """not like"""
    return _default(row, "not_like")


def _in(row):
    """in or contains"""
    return _contains(row)


def _nin(row):
    """not in"""
    return _contains(row, "nin")


def _gt(row):
    """greater than"""
    return _default(row, "gt")


def _gte(row):
    """greater than equal"""
    return _default(row, "gte")


def _lt(row):
    """lower than"""
    return _default(row, "lt")


def _lte(row):
    """lower than equal"""
    return _default(row, "lte")


# From data query


def _equal(row):
    """equal"""
    return _default(row)


def _contains(row, op="in"):
    """in or contains"""
    return getWhereStatement(row, op)


def _all(row):
    """all"""
    return _default(row)


def _intEqual(row):
    """int equal"""
    return _default(row)


def _isTrue(row):
    """boolean true"""
    index = combine(row.table, row.index)
    return {"eq": [index, True]}


def _isFalse(row):
    """boolean false"""
    index = combine(row.table, row.index)
    return {"eq": [index, False]}


# def _between(row):
#     To be defined


def _largerThan(row):
    """larger than"""
    return _default(row, "gt")


def _intLargerThan(row):
    """int larger than"""
    return _default(row, "gt")


def _lessThan(row):
    """less than"""
    return _default(row, "lt")


def _intLessThan(row):
    """int less than"""
    return _default(row, "lt")


# def _currentUser(row):
#     To be defined


# def _showInactive(row):
#     To be defined


# def _lessThanRelativeDate(row):
#     To be defined


# def _moreThanRelativeDate(row):
#     To be defined


# def _betweenDates(row):
#     To be defined


# def _today(row):
#     To be defined


# def _afterToday(row):
#     To be defined


# def _beforeToday(row):
#     To be defined


# def _beforeRelativeDate(row):
#     To be defined


# def _afterRelativeDate(row):
#     To be defined

# def _pathByRoot(root, row):
#     To be defined


# def _absolutePath(row):
#     To be defined


# def _navigationPath(row):
#     To be defined

# def _relativePath(row):
#     To be defined


# def _referenceIs(row):
#     To be defined
