"""Per-read deadline propagated to async and threaded HTTP transports."""
from contextvars import ContextVar
import time

deadline = ContextVar("panel_read_deadline", default=None)


def remaining_timeout(configured):
    end = deadline.get()
    if end is None:
        return configured
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("panel read deadline elapsed")
    values = configured if isinstance(configured, tuple) else (configured,)
    return min(remaining, *(float(value) for value in values))
