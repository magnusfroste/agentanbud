#!/usr/bin/env python3
"""app/swr.py: a value built from the database, served without making a visitor wait.

After a start on 9 December a dozen page views waited 9-22 s for the buyer,
supplier and renewal data to be built, each request building its own copy.
These cases pin what replaced that: one build at a time, the old value
served at once while a new one is built, and a wait only when nothing has
been built yet, then for the one build in progress.

Run: python3 scripts/test_swr.py
"""
import pathlib
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app import swr  # noqa: E402
from app.db import connect, init_db  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


DB = tempfile.mktemp(suffix=".db")
init_db(DB)
state = {"version": 1, "builds": 0, "fail": False}


def build(conn):
    state["builds"] += 1
    if state["fail"]:
        raise RuntimeError("boom")
    time.sleep(0.3)                     # a build that takes a while
    return f"value v{state['version']}"


cache = swr.Cached("test", build, lambda conn: state["version"])

print("Nothing built yet: one build, everyone waits for it")
results = []


def visit():
    c = connect(DB)
    try:
        results.append(cache.get(c))
    finally:
        c.close()


threads = [threading.Thread(target=visit) for _ in range(8)]
for t in threads:
    t.start()
for t in threads:
    t.join()
check("eight requests at once build it once", state["builds"] == 1, str(state["builds"]))
check("…and all get it", results == ["value v1"] * 8, str(results))

print("\nThe data moves on: the old value at once, a new one in the background")
state["version"] = 2
conn = connect(DB)
t0 = time.monotonic()
first = cache.get(conn)
took = time.monotonic() - t0
check("the request gets the old value without waiting for the build", first == "value v1" and took < 0.1,
      f"{first} in {took:.3f}s")
again = [cache.get(conn) for _ in range(5)]
time.sleep(0.1)                         # let the background build start
check("…and so do the requests during the build, which is started once",
      again == ["value v1"] * 5 and state["builds"] == 2, f"{again} {state['builds']}")
for _ in range(100):
    if cache.get(conn) == "value v2":
        break
    time.sleep(0.02)
check("then the new value replaces it", cache.get(conn) == "value v2")

print("\nA failed rebuild keeps the old value")
state["version"], state["fail"] = 3, True
check("the old value is still served", cache.get(conn) == "value v2")
time.sleep(0.2)
check("…after the background build failed too", cache.get(conn) == "value v2")
state["fail"] = False

print("\nwarm() after a start, then reset()")
time.sleep(0.5)                         # let the last background build finish
cache.reset()
cache.warm(DB).join()
n = state["builds"]
check("a warm build serves the first request without another build", cache.get(conn) == "value v3"
      and state["builds"] == n, str(state["builds"]))
conn.close()

print("\nA caller that can do without: no wait at all")
time.sleep(0.5)
cache.reset()
n = state["builds"]
t0 = time.monotonic()
none = cache.get(conn := connect(DB), wait=False)
took = time.monotonic() - t0
check("nothing built yet: None at once, not a wait", none is None and took < 0.1, f"{none} {took:.3f}s")
for _ in range(100):
    if cache.get(conn, wait=False) is not None:
        break
    time.sleep(0.02)
check("…and the build it started is there a moment later, built once",
      cache.get(conn, wait=False) == "value v3" and state["builds"] == n + 1, str(state["builds"]))
conn.close()

print("\nOK" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
