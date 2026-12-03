"""utils"""

from collections import OrderedDict
from functools import wraps
import logging
import math
from threading import Lock
from time import time

logger = logging.getLogger(__name__)


class BoundedCache:
    """Thread-safe bounded LRU cache."""

    def __init__(self, maxsize):
        self.maxsize = maxsize
        self._items = OrderedDict()
        self._lock = Lock()

    def _evict(self):
        while len(self._items) > self.maxsize:
            self._items.popitem(last=False)

    def get(self, key):
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key, value):
        with self._lock:
            self._items[key] = value
            self._items.move_to_end(key)
            self._evict()

    def add_once(self, key):
        with self._lock:
            if key in self._items:
                return False
            self._items[key] = True
            self._evict()
            return True

    def clear(self):
        with self._lock:
            self._items.clear()


def parse_float(value, default):
    """Return value as a finite float, or default if it is not one."""
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return number


def parse_positive_float(value, default):
    """Return value as a positive finite float, or default if it is not one."""
    number = parse_float(value, default)
    return number if number > 0 else default


def parse_non_negative_float(value, default):
    """Return value as a finite float of at least zero, or default."""
    number = parse_float(value, default)
    return number if number >= 0 else default


def _as_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def parse_positive_int(value):
    """Return value as a positive int, or None when it is not one."""
    number = _as_int(value)
    return number if number is not None and number > 0 else None


def timing(f):
    """timing"""

    @wraps(f)
    def wrap(*args, **kw):
        """wrap"""
        ts = time()
        result = f(*args, **kw)
        te = time()
        logger.warning(
            "func:%r args:[%r, %r] took: %2.4f sec",
            f.__name__,
            args,
            kw,
            te - ts,
        )

        return result

    return wrap
