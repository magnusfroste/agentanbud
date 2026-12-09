#!/usr/bin/env python3
"""A tender page answers 'should I bid?' and offers the next step.

Most visitors arrive from a search engine at one tender page and leave
(about one page per visitor in December 2026). The page now opens with what
a supplier needs to decide, who won the buyer's last purchase in the same
CPV group (Upphandlingsmyndigheten's statistics), and the next steps: to the
notice and its documents, the last day in a calendar, the buyer's feed. The
two actions are counted, so /analytics can say whether the page helps.

Run: python3 scripts/test_tender_page.py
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
from app.insights import usage_summary  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


DB = tempfile.mktemp(suffix=".db")
c = TestClient(m.create_app(DB), base_url="https://testserver")
conn = connect(DB)
upsert_tender(conn, {"source_system": "mercell", "source_id": "1", "tender_url": "https://example.invalid/notice/1",
                     "title": "Städtjänster för förvaltningen", "authority": "Region Halland, HALMSTAD",
                     "cpv_codes": ["90910000"], "deadline": "2099-01-15T12:00:00Z", "published_at": "2026-11-01",
                     "description": "Lokalvård", "value": 2500000, "procedure": None, "contract_type": None,
                     "document_type": None, "region": None, "raw_json": "{}"})
conn.executemany(
    "INSERT INTO contracts (lot_id, supplier_key, supplier_name, procurement_id, title, buyer_name, buyer_key, cpv, "
    "published, year, kind) VALUES (?, ?, ?, ?, ?, 'REGION HALLAND', 'region halland', ?, ?, ?, 'Ramavtal')",
    [("L1", "5560000001", "STÄDBOLAGET AB", "P1", "Lokalvård 2022", "90911200", "2022-03-01", 2022),
     ("L1", "5560000002", "RENT OCH FINT AB", "P1", "Lokalvård 2022", "90911200", "2022-03-01", 2022),
     ("L2", "5560000003", "MÅLERI AB", "P2", "Målning 2023", "45442100", "2023-05-01", 2023)])
conn.commit()
tid = conn.execute("SELECT id FROM tenders").fetchone()[0]
conn.close()
related.reset(connect(DB))
H = {"user-agent": "Mozilla/5.0 (Macintosh) Safari/605", "cf-connecting-ip": "203.0.113.5"}

print("The page")
page = c.get(f"/tenders/{tid}", headers=H).text
check("it opens with 'I korthet': what, buyer, last day, value", "I korthet" in page and "2 500 000 kr" in page
      and "2099-01-15" in page, page[page.find("I korthet"):page.find("I korthet") + 600])
check("…and who got the contract last time in the same CPV group, not in another",
      "Förra gången" in page and "Städbolaget" in page and "Målning 2023" not in page)
check("…with the source of that figure", "Upphandlingsmyndigheten, kontrakterade anbud" in page)
check("the next steps: notice, calendar, the buyer's feed",
      f"/tenders/{tid}/till-annonsen" in page and f"/tenders/{tid}/kalender.ics" in page
      and "/kalender.ics?authority=Region%20Halland" in page, "")

print("\nThe next steps")
r = c.get(f"/tenders/{tid}/till-annonsen", headers=H, follow_redirects=False)
check("'Till annonsen' goes to the notice at its source", r.status_code == 302
      and r.headers["location"] == "https://example.invalid/notice/1", str(r.status_code))
r = c.get(f"/tenders/{tid}/kalender.ics", headers=H)
check("the calendar file has the last day, with a reminder", r.status_code == 200 and "BEGIN:VEVENT" in r.text
      and "TRIGGER:-P3D" in r.text and r.headers["content-type"].startswith("text/calendar"), r.text[:200])
check("an unknown tender is a 404 for both", c.get("/tenders/999999/till-annonsen", follow_redirects=False).status_code == 404
      and c.get("/tenders/999999/kalender.ics").status_code == 404)
c.get(f"/tenders/{tid}/till-annonsen", headers={"user-agent": "Googlebot/2.1"}, follow_redirects=False)

print("\nCounted")
# A crawler with a browser's name, following the links without running the page script.
fake = {"user-agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/120", "cf-connecting-ip": "198.51.100.9"}
c.get(f"/tenders/{tid}/till-annonsen", headers=fake, follow_redirects=False)
c.get(f"/tenders/{tid}/kalender.ics", headers=fake)
conn = connect(DB)
s = usage_summary(conn, days=1)
conn.close()
check("before the visitor's browser has run the page script, nothing is counted", not s["actions"], str(s["actions"]))
c.post("/api/seen", headers=H)
conn = connect(DB)
s = usage_summary(conn, days=1)
conn.close()
check("then each action once; the named crawler's and the scriptless one's not at all",
      s["actions"].get("source", {}).get("n") == 1 and s["actions"].get("calendar", {}).get("n") == 1, str(s["actions"]))
robots = c.get("/robots.txt").text
check("robots.txt keeps crawlers off the two action links",
      "Disallow: /tenders/*/till-annonsen" in robots and "Disallow: /tenders/*/kalender.ics" in robots)
check("…and the links say nofollow", 'rel="noopener nofollow"' in c.get(f"/tenders/{tid}", headers=H).text)
check("/analytics shows them", "Gick vidare till annonsen" in c.get("/analytics", headers={"user-agent": "curl/8"}).text)

print("\nRight after a start")
import time as _t  # noqa: E402
related.reset()
t0 = _t.monotonic()
r = c.get(f"/tenders/{tid}", headers=H)
took = _t.monotonic() - t0
check("the page is served at once, before the buyer data is built",
      r.status_code == 200 and "I korthet" in r.text, f"{r.status_code} {took:.2f}s")
for _ in range(100):
    if "Förra gången" in c.get(f"/tenders/{tid}", headers=H).text:
        break
    _t.sleep(0.05)
check("…and the extras are there a moment later", "Förra gången" in c.get(f"/tenders/{tid}", headers=H).text)

print("\nA buyer the sources write another way")
check("'Trafikverket Myndighet' is the registered TRAFIKVERKET",
      related.buyer_match_key("Trafikverket Myndighet") == related.buyer_match_key("TRAFIKVERKET"))
check("…but a name that is only 'Myndighet' stays itself", related.buyer_match_key("Myndighet") == "myndighet")
conn = connect(DB)
for sid, authority in (("t1", "Trafikverket Myndighet, BORLÄNGE"), ("t2", "Trafikverket Myndighet"),
                       ("t3", "Trafikverket")):
    upsert_tender(conn, {"source_system": "mercell", "source_id": sid, "tender_url": "https://example.invalid/t",
                         "title": "Frånskiljare 15 kV", "authority": authority, "cpv_codes": ["34940000"],
                         "deadline": "2099-01-15T12:00:00Z", "published_at": "2026-11-01", "description": "",
                         "value": None, "procedure": None, "contract_type": None, "document_type": None,
                         "region": None, "raw_json": "{}"})
conn.execute("INSERT INTO contracts (lot_id, supplier_key, supplier_name, procurement_id, title, buyer_name, "
             "buyer_key, cpv, published, year, kind) VALUES ('L9', '5560000009', 'JÄRNVÄGSDELAR AB', 'P9', "
             "'Järnvägsmateriel 2024', 'TRAFIKVERKET', 'trafikverket', '34940000', '2024-04-01', 2024, 'Kontrakt')")
conn.commit()
tv = conn.execute("SELECT id FROM tenders WHERE source_id = 't1'").fetchone()[0]
conn.close()
related.reset(connect(DB))
page = c.get(f"/tenders/{tv}", headers=H).text
check("its tender page shows the last purchase from the national statistics",
      "Förra gången" in page and "Järnvägsdelar" in page, page[page.find("I korthet"):page.find("I korthet") + 500])
conn = connect(DB)
conn.executemany("INSERT INTO contracts (lot_id, supplier_key, supplier_name, procurement_id, title, buyer_name, "
                 "buyer_key, cpv, published, year, kind) VALUES (?, ?, ?, ?, ?, 'TRAFIKVERKET', 'trafikverket', ?, ?, "
                 "?, 'Ramavtal')",
                 [("L10", "5560000010", "BATTERI AB", "P10", "Ventilreglerade batterier", "34928000", "2025-06-01", 2025),
                  ("L11", "5560000011", "BRYTARE AB", "P11", "Frånskiljare 2021", "31214110", "2021-02-01", 2021)])
conn.execute("UPDATE tenders SET cpv_codes = '[\"34940000\", \"31214110\"]' WHERE source_id = 't1'")
conn.commit()
conn.close()
related.reset(connect(DB))
page = c.get(f"/tenders/{tv}", headers=H).text
section = page[page.find('id="forra-gangen"'):page.find('id="forra-gangen"') + 1500]
check("the narrowest CPV class with history wins: the earlier disconnectors and rail material, "
      "not the newer batteries in the same group",
      "Frånskiljare 2021" in section and "Järnvägsmateriel 2024" in section and "batterier" not in section, section[:600])

print("\nOK" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
