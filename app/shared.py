"""
One answer for the same question asked at the same time.

On 25 December 2026 five identical /api/tenders calls arrived in the same
second and each ran the same full-text search, four seconds apiece. Calls
with the same arguments, against the same data, now share one result: the
first runs the query, the others wait for it, and for TTL_S after it is
done the result is handed out again. The key includes when the data last
changed, so a sync is never hidden; logging, conduct and the 429 for a
repeated search stay per call, in the route.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Callable

TTL_S = 30.0
MAX_KEYS = 500


class _Flight:
    __slots__ = ("done", "value", "error", "at")

    def __init__(self):
        self.done = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None
        self.at = 0.0


class Shared:
    def __init__(self, ttl_s: float = TTL_S, max_keys: int = MAX_KEYS):
        self.ttl_s, self.max_keys = ttl_s, max_keys
        self._lock = threading.Lock()
        self._flights: "OrderedDict[Any, _Flight]" = OrderedDict()
        self.runs = self.shared = 0

    def get(self, key, build: Callable[[], Any]):
        now = time.monotonic()
        with self._lock:
            f = self._flights.get(key)
            if f is not None and f.done.is_set() and (f.error is not None or now - f.at > self.ttl_s):
                del self._flights[key]
                f = None
            mine = f is None
            if mine:
                f = self._flights[key] = _Flight()
                while len(self._flights) > self.max_keys:
                    self._flights.popitem(last=False)
                self.runs += 1
            else:
                self.shared += 1
        if not mine:
            f.done.wait()
            if f.error is not None:
                raise f.error
            return f.value
        try:
            f.value = build()
        except BaseException as exc:
            f.error = exc
            raise
        finally:
            f.at = time.monotonic()
            f.done.set()
        return f.value

    def reset(self) -> None:
        with self._lock:
            self._flights.clear()


TENDERS = Shared()
