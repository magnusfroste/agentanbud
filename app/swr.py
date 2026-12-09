"""
A value built from the database, served without making a visitor wait.

The buyer, supplier and renewal pages read large structures built from the
whole database (app/related.py, app/suppliers.py, app/renewals.py). Each
cache used to be rebuilt in the request that found it missing or out of
date, and every request arriving meanwhile did the same: after a start on 9
December a dozen page views waited 9 to 22 seconds and finished in the same
second, and for an hour the night before page views averaged 37 seconds.

Here, per database:

  * one build at a time (single flight);
  * a value that exists is always served at once; when the database has
    moved on (its version differs) or the value is older than max_age_s, a
    new one is built in a background thread and replaces it when done;
  * only when nothing has been built yet does a request wait, and then for
    the one build in progress, never a build of its own; a caller that can
    do without (the extras on a tender page) asks with wait=False and gets
    None at once instead.

reset() forgets everything (the tests change data and look again at once).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

LOG = logging.getLogger(__name__)


class _Entry:
    __slots__ = ("value", "version", "built")

    def __init__(self, value, version, built):
        self.value, self.version, self.built = value, version, built


class Cached:
    def __init__(self, name: str, build: Callable[[Any], Any], version: Callable[[Any], Any],
                 max_age_s: Optional[float] = None, min_rebuild_s: float = 0.0):
        self.name = name
        self._build = build
        self._version = version
        self.max_age_s = max_age_s
        self.min_rebuild_s = min_rebuild_s
        self._lock = threading.Lock()
        self._items: dict[str, _Entry] = {}
        self._building: dict[str, threading.Event] = {}
        self.builds = 0

    @staticmethod
    def _path(conn) -> str:
        return conn.execute("PRAGMA database_list").fetchone()[2]

    def _run(self, path: str, conn=None) -> None:
        """Build and store; conn is the caller's, or one of our own in a thread."""
        own = conn is None
        try:
            if own:
                from app.db import connect
                conn = connect(path)
            version = self._version(conn)
            value = self._build(conn)
            with self._lock:
                self._items[path] = _Entry(value, version, time.monotonic())
                self.builds += 1
        except Exception:
            LOG.exception("%s: build failed", self.name)
        finally:
            if own and conn is not None:
                conn.close()
            with self._lock:
                ev = self._building.pop(path, None)
            if ev:
                ev.set()

    def _start(self, path: str) -> Optional[threading.Event]:
        """Mark a build as running; None when one already is."""
        with self._lock:
            if path in self._building:
                return None
            ev = self._building[path] = threading.Event()
            return ev

    def get(self, conn, wait: bool = True):
        """The value. With wait=False and nothing built yet, None at once
        (the build is started if it is not running): for extras a page can
        show without, so no visitor waits for them after a start."""
        path = self._path(conn)
        with self._lock:
            entry = self._items.get(path)
            running = self._building.get(path)
        if entry is not None:
            age = time.monotonic() - entry.built
            stale = (self.max_age_s is not None and age >= self.max_age_s)
            if not stale and age >= self.min_rebuild_s:
                try:
                    stale = self._version(conn) != entry.version
                except Exception:
                    stale = False
            if stale and self._start(path):
                threading.Thread(target=self._run, args=(path,), daemon=True,
                                 name=f"{self.name}-rebuild").start()
            return entry.value
        # Nothing built yet: wait for the build in progress, or be it.
        if not wait:
            if running is None and self._start(path):
                threading.Thread(target=self._run, args=(path,), daemon=True,
                                 name=f"{self.name}-build").start()
            return None
        if running is None and self._start(path):
            self._run(path, conn)
        else:
            ev = running or self._building.get(path)
            if ev:
                ev.wait(timeout=120)
        with self._lock:
            entry = self._items.get(path)
        if entry is None:            # the build failed: try once in this request
            self._run(path, conn)
            with self._lock:
                entry = self._items.get(path)
        return entry.value if entry else None

    def warm(self, path: str) -> threading.Thread:
        """Build in the background after a start."""
        ev = self._start(path)
        t = threading.Thread(target=self._run if ev else (lambda p: None), args=(path,),
                             daemon=True, name=f"{self.name}-warm")
        t.start()
        return t

    def reset(self) -> None:
        with self._lock:
            self._items.clear()
