#!/usr/bin/env python3
"""/dashboard rendered once per sync and day, and served from memory.

It aggregated every tender on each visit (3-7 s on the server, December
2026). These cases check that a second visit is the stored page, that a new
sync is rendered in the background while the old page is served, and that
the new page then replaces it.

Run: python3 scripts/test_dashboard_cache.py
"""
import os
import pathlib
import sys
import tempfile
import time

os.environ["ADMIN_API_KEY"] = "k" * 64
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app.db import connect, log_sync, upsert_tender  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


DB = tempfile.mktemp(suffix=".db")
c = TestClient(m.create_app(DB), base_url="https://testserver")


def add(sid):
    conn = connect(DB)
    upsert_tender(conn, {"source_system": "mercell", "source_id": sid, "tender_url": "https://example.invalid",
                         "title": f"Upphandling {sid}", "authority": "Region Halland", "cpv_codes": ["72000000"],
                         "deadline": "2099-01-01", "published_at": "2026-11-01", "description": "", "value": None,
                         "procedure": None, "contract_type": None, "document_type": None, "region": None,
                         "raw_json": "{}"})
    conn.commit()
    conn.close()


def sync(minutes):
    conn = connect(DB)
    log_sync(conn, "mercell", "ok", 1, "test")
    conn.execute("UPDATE sync_log SET run_at = datetime('now', ?) WHERE id = (SELECT MAX(id) FROM sync_log)",
                 (f"+{minutes} minutes",))
    conn.commit()
    conn.close()


add("1")
sync(0)
first = c.get("/dashboard")
check("the first visit renders the page", first.status_code == 200)
add("2")                                    # new data, no new sync yet
check("before the next sync, the stored page is served as it was", c.get("/dashboard").text == first.text)
sync(1)
stale = c.get("/dashboard").text
check("right after a sync, the old page is still served at once", stale == first.text)
for _ in range(100):
    if c.get("/dashboard").text != first.text:
        break
    time.sleep(0.05)
check("…and the new one, rendered in the background, replaces it", c.get("/dashboard").text != first.text)

print("\nOK" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
