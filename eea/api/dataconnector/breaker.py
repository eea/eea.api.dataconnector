"""Circuit breakers for the shared Discodata service.

All connectors post to the same Discodata host, so a single service-level
breaker would let one slow statement fail every other connector. Failures are
therefore tracked at two levels: per endpoint and per statement.

An expired circuit lets one request through to check the upstream while the
others keep failing fast. The probe is held only for the duration of that call
and is released even when the call never reaches Discodata, so a connection
failure cannot leave a statement failing fast behind it.
"""

import logging
import os
from contextlib import contextmanager
from hashlib import sha1
from threading import Lock
from time import monotonic

from eea.api.dataconnector.exceptions import BadGateway, GatewayTimeout
from eea.api.dataconnector.utils import parse_non_negative_float

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN = 15.0
PROBE_TIMEOUT = 120.0

_endpoint_circuits = {}
_query_circuits = {}
_lock = Lock()


def _cooldown():
    """Return the configured cooldown in seconds, zero when disabled."""
    return parse_non_negative_float(
        os.environ.get("DISCODATA_CIRCUIT_COOLDOWN"), DEFAULT_COOLDOWN
    )


def _query_key(endpoint_url, identity):
    """Return the store key of one statement and its paging."""
    digest = sha1((identity or "").encode("utf-8")).hexdigest()[:12]
    return f"{endpoint_url}|{digest}"


def _query_label(endpoint_url):
    return f"{endpoint_url} query"


def _open_for(store, key):
    """Return ``(remaining, error, probing)`` while a circuit must fail fast."""
    entry = store.get(key)
    if entry is None:
        return 0.0, None, False
    deadline, error, probe = entry
    until = deadline if probe is None else probe[1]
    remaining = until - monotonic()
    if remaining <= 0:
        return 0.0, None, False
    return remaining, error, probe is not None


def _open_message(label, remaining, probing):
    if probing:
        return f"Discodata probe in flight on {label}, retry shortly"
    return f"Discodata circuit open for {label}, retry in {remaining:.1f}s"


def _claim(store, key, token):
    """Mark the probe of an expired circuit as in flight."""
    entry = store.get(key)
    if entry is None:
        return
    deadline, error, _ = entry
    store[key] = (deadline, error, (token, monotonic() + PROBE_TIMEOUT))


def _release(token, endpoint_url, key):
    """Clear the probe slots this call claimed, when they are still its own."""
    for store, store_key in (
        (_endpoint_circuits, endpoint_url),
        (_query_circuits, key),
    ):
        entry = store.get(store_key)
        if entry is not None and entry[2] is not None and entry[2][0] is token:
            store.pop(store_key, None)


def _dead(entry, now):
    """Return True when no request can still be waiting on this entry."""
    return entry[0] <= now and (entry[2] is None or entry[2][1] <= now)


def _trip(store, key, label, error):
    """Open one circuit for a cooldown and log the transition once."""
    cooldown = _cooldown()
    if cooldown <= 0:
        return
    with _lock:
        now = monotonic()
        for expired in [k for k, entry in store.items() if _dead(entry, now)]:
            store.pop(expired, None)
        entry = store.get(key)
        if entry is None or _dead(entry, now):
            logger.error("Discodata circuit opened for %s for %.1fs", label, cooldown)
        store[key] = (now + cooldown, error, None)


@contextmanager
def guard(endpoint_url, identity):
    """Fail fast while a circuit is open and hold the half-open probe.

    One request at a time may probe an expired circuit. The probe is dropped
    when the call ends, so a connection failure or an unexpected error cannot
    keep the statement failing fast without a request behind it.
    """
    key = _query_key(endpoint_url, identity)
    token = object()
    with _lock:
        for store, store_key, label in (
            (_endpoint_circuits, endpoint_url, endpoint_url),
            (_query_circuits, key, _query_label(endpoint_url)),
        ):
            remaining, error, probing = _open_for(store, store_key)
            if remaining:
                raise error(_open_message(label, remaining, probing))
        _claim(_endpoint_circuits, endpoint_url, token)
        _claim(_query_circuits, key, token)
    try:
        yield
    finally:
        with _lock:
            _release(token, endpoint_url, key)


def trip_endpoint(endpoint_url, error=BadGateway):
    """Open the circuit of one endpoint for a cooldown."""
    _trip(_endpoint_circuits, endpoint_url, endpoint_url, error)


def trip_query(endpoint_url, identity, error=GatewayTimeout):
    """Open the circuit of one statement for a cooldown."""
    key = _query_key(endpoint_url, identity)
    _trip(_query_circuits, key, _query_label(endpoint_url), error)


def _close(store, key, label):
    with _lock:
        closed = store.pop(key, None) is not None
    if closed:
        logger.info("Discodata circuit closed for %s", label)


def record_endpoint(endpoint_url):
    """Close the endpoint circuit: the failure was not the connection."""
    _close(_endpoint_circuits, endpoint_url, endpoint_url)


def record_success(endpoint_url, identity):
    """Close the circuit of this statement after a non-5xx answer."""
    _close(
        _query_circuits,
        _query_key(endpoint_url, identity),
        _query_label(endpoint_url),
    )


def reset():
    """Clear both stores. Only for tests."""
    with _lock:
        _endpoint_circuits.clear()
        _query_circuits.clear()
