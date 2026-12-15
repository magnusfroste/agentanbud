#!/usr/bin/env python3
"""A closed tender's page leads to what is open now, at the top.

307 of 384 visitors from Google in December 2026 landed on a closed notice or
an award. The page now opens with what they can bid on today: similar open
tenders, the buyer's and the industry's open ones, and watching the buyer.
An award without a deadline says "Tilldelad", not "Öppen".

Run: python3 scripts/test_closed_banner.py
"""
import os
import pathlib
import sys
import tempfile

os.environ["ADMIN_API_KEY"] = "k" * 64
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app import related  # noqa: E402
from app.db import connect, upsert_tender  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


DB = tempfile.mktemp(suffix=".db")
c = TestClient(m.create_app(DB), base_url="https://testserver")
conn = connect(DB)
rows = [("mercell", "1", "Städning av skolor 2024", "Hallsbergs kommun", "2024-03-01"),
        ("mercell", "2", "Städning av förskolor", "Hallsbergs kommun", "2099-01-01"),
        ("mercell", "3", "Fönsterputs", "Örebro kommun", "2099-02-01"),
        ("ted_awards", "4", "Städtjänster", "Hallsbergs kommun", None),
        ("mercell", "5", "Lokalvård", "Lindesbergs kommun", "2099-03-01"),
        ("ted", "6", "Lokalvård", "Lindesbergs kommun, LINDESBERG", "2099-03-01")]
for src, sid, title, buyer, deadline in rows:
    upsert_tender(conn, {"source_system": src, "source_id": sid, "tender_url": "https://example.invalid",
                         "title": title, "authority": buyer, "cpv_codes": ["90911200"],
                         "deadline": deadline, "published_at": "2024-01-01", "description": "",
                         "value": None, "procedure": None, "contract_type": None, "document_type": None,
                         "region": "Örebro län", "raw_json": "{}"})
conn.commit()
ids = {sid: i for i, sid in conn.execute("SELECT id, source_id FROM tenders")}
related.reset(conn)
conn.close()
H = {"user-agent": "Mozilla/5.0 (Macintosh) Safari/605"}


def page(sid):
    return c.get(f"/tenders/{ids[sid]}", headers=H).text


print("A closed notice")
html = page("1")
top = html[:html.find("I korthet")]
check("says it is closed, before the details", "Den här upphandlingen är stängd" in top)
check("lists open ones at the top", f'href="/tenders/{ids["2"]}"' in top, top[-1500:])
check("one notice on two sources is listed once", top.count(">Lokalvård<") == 1, top.count(">Lokalvård<"))
check("…not itself", f'href="/tenders/{ids["1"]}"' not in top)
check("the buyer's open ones", "1 öppna hos Hallsbergs kommun" in top, top[-1200:])
check("the industry's open ones", "/upphandlingar/bransch/stad" in top and "4 öppna inom Städ" in top, top[-1200:])
check("watch the buyer", "kalender.ics?authority=Hallsbergs%20kommun" in top)
check("…once on the page, not again further down", html.count("🔔 Bevaka köparen") == 1)

print("An award")
html = page("4")
top = html[:html.find("I korthet")]
check("says it is decided", "Den här upphandlingen är avgjord" in top)
check("its badge is 'Tilldelad', not 'Öppen'", "🏆 Tilldelad" in html and "✅ Öppen" not in html)

print("An open notice")
html = page("2")
check("no banner", "detail-open-now" not in html)
check("its own watch button stays", "🔔 Bevaka köparen" in html)

print()
print("FAIL" if failures else "OK")
sys.exit(1 if failures else 0)
