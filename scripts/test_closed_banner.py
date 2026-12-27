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
        ("ted", "6", "Lokalvård", "Lindesbergs kommun, LINDESBERG", "2099-03-01"),
        ("mercell", "7", "Konstverk till rådhuset", "Ensamma stiftelsen", "2024-03-01")]
for src, sid, title, buyer, deadline in rows:
    upsert_tender(conn, {"source_system": src, "source_id": sid, "tender_url": "https://example.invalid",
                         "title": title, "authority": buyer, "cpv_codes": ["92311000" if sid == "7" else "90911200"],
                         "deadline": deadline, "published_at": "2024-01-01", "description": "",
                         "value": None, "procedure": None, "contract_type": None, "document_type": None,
                         "region": "Gotlands län" if sid == "7" else "Örebro län", "raw_json": "{}"})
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
check("no watch or browse link in it (never clicked)", 'data-banner="watch"' not in top and 'data-banner="browse"' not in top)
check("the watch button stays further down, once", html.count("🔔 Bevaka köparen") == 1
      and "kalender.ics?authority=Hallsbergs%20kommun" in html)

print("An award")
html = page("4")
top = html[:html.find("I korthet")]
check("says it is decided", "Den här upphandlingen är avgjord" in top)
check("its badge is 'Tilldelad', not 'Öppen'", "🏆 Tilldelad" in html and "✅ Öppen" not in html)

print("Closed, with nothing open like it")
html = page("7")
check("no banner, no empty one", "detail-open-now" not in html and "Sök bland alla öppna" not in html)
check("but the watch button", "🔔 Bevaka köparen" in html)

print("An open notice")
html = page("2")
check("no banner", "detail-open-now" not in html)
check("its own watch button stays", "🔔 Bevaka köparen" in html)

print("Banner links are counted")
html = page("1")
banner = html[html.find("detail-open-now"):html.find("I korthet")]
check("the banner names its tender", f'data-banner-tid="{ids["1"]}"' in banner)
check("each link says what it is", 'data-banner="similar"' in banner and 'data-banner="buyer"' in banner)
check("the page script sends it", "data-banner-tid" in c.get("/static/app.js").text)
for k in ("similar", "buyer", "bogus"):
    r = c.post(f"/api/tenders/{ids['1']}/banner?k={k}", headers=H)
    check(f"{k}: 204", r.status_code == 204, r.status_code)
c.post(f"/api/tenders/{ids['1']}/banner?k=similar", headers={"user-agent": "Googlebot/2.1"})
conn = connect(DB)
got = sorted(r[0] for r in conn.execute(
    "SELECT action FROM usage_log WHERE action LIKE 'click:banner-%' AND query = ?", (str(ids["1"]),)))
conn.close()
check("logged by kind, on the closed tender; unknown kinds and crawlers not",
      got == ["click:banner-buyer", "click:banner-similar"], got)

print()
print("FAIL" if failures else "OK")
sys.exit(1 if failures else 0)
