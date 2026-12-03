"""utils"""

import math
from functools import wraps
from time import time
import logging

logger = logging.getLogger(__name__)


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
