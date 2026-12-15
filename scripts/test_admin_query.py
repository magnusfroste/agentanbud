#!/usr/bin/env python3
"""/api/admin/query can no longer stop the site.

On 14 December 2026 a few heavy analysis queries ran on the event loop: every
other request waited and the watchdog restarted the app. Now the query runs in
a worker thread and is cut off after ADMIN_QUERY_MAX_S.

Run: python3 scripts/test_admin_query.py
"""
import asyncio
import os
import pathlib
import sys
import tempfile
import time

KEY = "k" * 64
os.environ["ADMIN_API_KEY"] = KEY
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


m.ADMIN_QUERY_MAX_S = 1
DB = tempfile.mktemp(suffix=".db")
app = m.create_app(DB)
H = {"x-admin-key": KEY}
SLOW = {"sql": "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT COUNT(*) FROM n"}

with TestClient(app, base_url="https://testserver") as c:
    print("Ordinary queries")
    r = c.post("/api/admin/query", json={"sql": "SELECT 1 AS one"}, headers=H)
    check("answered", r.status_code == 200 and r.json()["rows"] == [[1]], r.text)
    r = c.post("/api/admin/query", json={"sql": "SELECT nope FROM tenders"}, headers=H)
    check("a bad one says why", r.status_code == 400 and "query failed" in r.text, r.text)
    print("A query that would never end")
    t = time.monotonic()
    r = c.post("/api/admin/query", json=SLOW, headers=H)
    took = time.monotonic() - t
    check("is stopped", r.status_code == 400 and "stopped after 1 s" in r.text, r.text)
    check("…after about the limit", took < 5, f"{took:.1f} s")


async def meanwhile():
    """The site keeps answering while a slow query runs."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as ac:
        # Timed from the start: on the event loop the slow query blocks even
        # this sleep, which then wakes only when the query ends.
        t = time.monotonic()
        slow = asyncio.create_task(ac.post("/api/admin/query", json=SLOW, headers=H))
        await asyncio.sleep(0.2)
        r = await ac.get("/api/stats")
        quick = time.monotonic() - t
        await slow
        return r.status_code, quick

print("Meanwhile")
status, quick = asyncio.run(meanwhile())
check("other requests are answered at once", status == 200 and quick < 0.8, f"{status} in {quick:.2f} s")

print()
print("FAIL" if failures else "OK")
sys.exit(1 if failures else 0)
