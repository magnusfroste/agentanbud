#!/usr/bin/env python3
"""The same /api/tenders call at the same time runs its query once.

Run: python3 scripts/test_shared.py
"""
import os
import pathlib
import sys
import tempfile
import threading
import time

os.environ["ADMIN_API_KEY"] = "k" * 64
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app import shared  # noqa: E402
from app.db import connect, upsert_tender  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'PASS' if ok else 'FAIL'}  {label}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


print("Shared")
s = shared.Shared(ttl_s=0.5)
calls = []


def slow():
    calls.append(1)
    time.sleep(0.3)
    return len(calls)


got = []
ts = [threading.Thread(target=lambda: got.append(s.get("k", slow))) for _ in range(5)]
[t.start() for t in ts]
[t.join() for t in ts]
check("five at once, one run", len(calls) == 1 and got == [1] * 5, (calls, got))
check("again soon after: the same answer", s.get("k", slow) == 1 and len(calls) == 1)
time.sleep(0.6)
check("after the TTL: run again", s.get("k", slow) == 2)
check("another key runs its own", s.get("other", slow) == 3)


def boom():
    raise ValueError("x")


for _ in range(2):
    try:
        s.get("bad", boom)
        check("an error is raised", False)
    except ValueError:
        pass
check("an error is not kept", s.runs == 5, s.runs)
small = shared.Shared(max_keys=2)
for k in "abc":
    small.get(k, lambda: k)
check("at most max_keys kept", len(small._flights) == 2)

print("\n/api/tenders")
DB = tempfile.mktemp(suffix=".db")
c = TestClient(m.create_app(DB))
conn = connect(DB)
for i in range(3):
    upsert_tender(conn, {"source_system": "mercell", "source_id": str(i), "tender_url": "https://example.invalid",
                         "title": f"Städning {i}", "authority": "Lunds kommun", "cpv_codes": ["90911200"],
                         "deadline": "2099-01-01", "published_at": "2026-12-01", "description": "",
                         "value": None, "procedure": None, "contract_type": None, "document_type": None,
                         "region": "Skåne län", "raw_json": "{}"})
conn.commit()
runs = shared.TENDERS.runs
a = c.get("/api/tenders?q=städning").json()
b = c.get("/api/tenders?q=städning").json()
check("the second call is served the first one's result", shared.TENDERS.runs == runs + 1 and a["items"] == b["items"]
      and a["total"] == 3, (shared.TENDERS.runs - runs, a["total"]))
upsert_tender(conn, {"source_system": "mercell", "source_id": "9", "tender_url": "https://example.invalid",
                     "title": "Städning ny", "authority": "Lunds kommun", "cpv_codes": ["90911200"],
                     "deadline": "2099-01-01", "published_at": "2026-12-02", "description": "",
                     "value": None, "procedure": None, "contract_type": None, "document_type": None,
                     "region": "Skåne län", "raw_json": "{}"})
conn.commit()
conn.close()
check("a new notice is seen at once", c.get("/api/tenders?q=städning").json()["total"] == 4)
check("other filters, own result", c.get("/api/tenders?q=städning&page_size=1").json()["items"].__len__() == 1)

print("\nOK" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
