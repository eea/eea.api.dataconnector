"""Provider type detection, cache revisions, and CSV header cache."""

from Acquisition import aq_base

from eea.api.dataconnector.interfaces import (
    IConnectorDataProvider,
    IFileDataProvider,
)
from eea.api.dataconnector.io_csv import read_csv_headers
from eea.api.dataconnector.utils import BoundedCache

_ZODB_INITIAL_SERIAL = b"\x00" * 8
_FILE_HEADER_CACHE_MAX = 512
_file_header_cache = BoundedCache(_FILE_HEADER_CACHE_MAX)


def provider_kind(context):
    """Return ``'file'``, ``'connector'``, or ``None`` for context."""
    has_file = getattr(aq_base(context), "file", None) is not None
    is_file = IFileDataProvider.providedBy(context)
    is_connector = IConnectorDataProvider.providedBy(context)
    if is_file and has_file:
        return "file"
    if is_connector:
        return "connector"
    if is_file:
        return "file"
    return None


def _format_serial(serial):
    """Format a ZODB ``_p_serial`` value, ignoring the uncommitted sentinel."""
    if not serial or serial == _ZODB_INITIAL_SERIAL:
        return ""
    try:
        return serial.hex()
    except AttributeError:
        return str(serial)


def context_cache_revision(context):
    """Return a stable revision that changes when provider content is edited."""
    raw = aq_base(context)
    serial = _format_serial(getattr(raw, "_p_serial", None))
    modified = getattr(raw, "modified", None)
    if callable(modified):
        modified = modified()
    modified_str = "" if modified is None else str(modified)
    return ":".join(value for value in (serial, modified_str) if value)


def reset_file_header_cache():
    _file_header_cache.clear()


def _file_header_cache_key(context):
    revision = context_cache_revision(context)
    if not revision:
        return None
    return "/".join(context.getPhysicalPath()), revision


def file_headers(context):
    file_obj = getattr(aq_base(context), "file", None)
    if file_obj is None:
        return frozenset()

    cache_key = _file_header_cache_key(context)
    if cache_key is None:
        return frozenset(read_csv_headers(file_obj))

    cached = _file_header_cache.get(cache_key)
    if cached is not None:
        return cached

    headers = frozenset(read_csv_headers(file_obj))
    _file_header_cache.put(cache_key, headers)
    return headers
