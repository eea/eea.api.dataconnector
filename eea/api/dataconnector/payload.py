"""Canonical connector request payload helpers."""

import re

FILTER_OPERATORS = (
    "gt",
    "gte",
    "lt",
    "lte",
    "eq",
    "ne",
    "in",
    "nin",
    "like",
    "not_like",
)
FILTER_TYPES = ("int", "float")

_OPS_PATTERN = "|".join(FILTER_OPERATORS)
_TYPES_PATTERN = "|".join(FILTER_TYPES)
_FILTER_KEY_RE = re.compile(
    rf"(?P<index>.+?)(?:\[(?P<op>{_OPS_PATTERN})\]|:(?P<type>{_TYPES_PATTERN}))*",
    re.DOTALL,
)


def parse_filter_key(expression):
    """Split a ``name[op]:type`` or ``name:type[op]`` key into ``(index, op, type)``."""
    match = _FILTER_KEY_RE.fullmatch(expression)
    if not match:
        return expression, None, None
    return match.group("index"), match.group("op"), match.group("type")


def canonical_form(query_form=None, body_form=None):
    """Return the effective connector form used for execution and caching.

    Body values override URL values. REST expansion controls belong to the
    content request and must not become connector parameters. An omitted
    database version has the same semantics as ``latest``.
    """
    form = dict(query_form or {})
    form.update(body_form or {})
    canonical = {
        key: value
        for key, value in form.items()
        if key != "expand" and not key.startswith("expand.")
    }
    canonical["db_version"] = canonical.get("db_version") or "latest"
    return canonical
