#!/usr/bin/env python3
"""Veckan i branschen (app/weekly.py): what happened in one industry in one week.

Run: python3 scripts/test_weekly.py
"""
import os
import pathlib
import sys
import tempfile
from datetime import date, timedelta

os.environ["ADMIN_API_KEY"] = "k" * 64
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app import hubs, weekly  # noqa: E402
from app.db import connect, upsert_tender  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


print("Weeks")
check("a week is named by ISO year and number", weekly.slug(date(2026, 12, 14)) == "2026-v51")
check("and read back to its Monday", weekly.parse("2026-v51") == date(2026, 12, 14))
check("week 1 of 2027 starts in 2027", weekly.parse("2027-v01") == date(2027, 1, 4))
check("nonsense is no week", weekly.parse("2026-v54") is None and weekly.parse("abc") is None)
check("the last finished week", weekly.latest_complete(date(2026, 12, 21)) == date(2026, 12, 14)
      and weekly.latest_complete(date(2026, 12, 27)) == date(2026, 12, 14))
check("label in Swedish", weekly.label(date(2026, 12, 14)) == "vecka 51, 14–20 december 2026",
      weekly.label(date(2026, 12, 14)))
check("label across a new year", weekly.label(date(2026, 12, 28)) == "vecka 53, 28 december 2026–3 januari 2027",
      weekly.label(date(2026, 12, 28)))
check("nothing before the archive starts", not weekly.available(date(2026, 8, 24), date(2026, 12, 21))
      and weekly.available(date(2026, 8, 31), date(2026, 12, 21)))
check("nor in the future", not weekly.available(date(2026, 12, 28), date(2026, 12, 21)))

LAST = weekly.latest_complete()
PREV = LAST - timedelta(days=7)
DB = tempfile.mktemp(suffix=".db")
c = TestClient(m.create_app(DB), base_url="https://testserver")
conn = connect(DB)
n = 0


def add(src, title, buyer, day, cpv="90911200", value=None, winners=None):
    global n
    n += 1
    upsert_tender(conn, {"source_system": src, "source_id": str(n), "tender_url": "https://example.invalid",
                         "title": title, "authority": buyer, "cpv_codes": [cpv],
                         "deadline": (day + timedelta(days=30)).isoformat() + "T22:59:00Z",
                         "published_at": day.isoformat(), "description": "", "value": value,
                         "procedure": None, "contract_type": None, "document_type": None,
                         "region": "Örebro län", "raw_json": "{}"})
    if winners:
        conn.execute("UPDATE tenders SET winner_name = ? WHERE source_system = ? AND source_id = ?",
                     ('["' + '","'.join(winners) + '"]', src, str(n)))


add("mercell", "Städning av skolor", "Örebro kommun", LAST + timedelta(days=1), value=None)
add("ted", "Städning av skolor", "Örebro kommun, ÖREBRO", LAST + timedelta(days=2), value=12e6)
add("mercell", "Lokalvård förskolor", "Örebro kommun", LAST + timedelta(days=3))
add("mercell", "Fönsterputs", "Region Örebro län", LAST + timedelta(days=6))
add("mercell", "Konsulter IT", "Region Örebro län", LAST + timedelta(days=2), cpv="72000000")
add("ted_awards", "Städtjänster", "Hallsbergs kommun", LAST + timedelta(days=4), value=3e6,
    winners=["ISS FACILITY SERVICES AB", "Samhall AB"])
add("ted_pin", "Kommande städupphandling", "Kumla kommun", LAST + timedelta(days=5))
add("mercell", "Städ i bibliotek", "Örebro kommun", PREV + timedelta(days=1))
add("mercell", "Städning, ny vecka", "Örebro kommun", LAST + timedelta(days=7))   # the week after
conn.commit()

stad = hubs.find("bransch", "stad")
r = weekly.report(conn, stad, LAST)
print("One industry, one week")
check("new notices, the same one on Mercell and TED once", r["n_new"] == 3, r["n_new"])
check("other industries and other weeks left out",
      all(t["title"] not in ("Konsulter IT", "Städ i bibliotek", "Städning, ny vecka") for t in r["new"]))
check("largest first", r["new"][0]["value"] == 12e6, r["new"][0])
check("compared with the week before", r["trend"]["prev"] == 1, r["trend"])
check("the most active buyer", r["buyers"][0]["name"] == "Örebro kommun" and r["buyers"][0]["n"] == 2, r["buyers"])
check("awards and who won", r["n_awards"] == 1 and r["awards"][0]["winners"] == ["ISS Facility Services AB", "Samhall AB"],
      r["awards"])
check("prior information notices", r["n_pins"] == 1)
t = weekly.text(r)
check("the summary says it in words", "publicerades 3 nya upphandlingar inom städ och fastighetsservice, 2 fler än veckan innan" in t
      and "Flest annonser: Örebro kommun (2)" in t and "1 avtal tilldelades till ISS Facility Services AB och Samhall AB" in t, t)
conn.close()

print("Pages")
W = weekly.slug(LAST)
h = c.get(f"/veckan/{W}/stad")
check("the week's page", h.status_code == 200 and "Veckan inom städ och fastighetsservice" in h.text
      and "Städning av skolor" in h.text and "ISS Facility Services AB" in h.text, h.status_code)
check("links to the week before", f"/veckan/{weekly.slug(PREV)}/stad" in h.text)
check("and its own RSS", "/upphandlingar/bransch/stad/veckan.xml" in h.text)
o = c.get("/veckan")
check("the overview: the last finished week", o.status_code == 200 and f"/veckan/{W}/stad" in o.text, o.status_code)
check("canonical to the week's own address", f'rel="canonical" href="https://www.agentanbud.se/veckan/{W}"' in o.text)
check("an industry with nothing is listed too", "/veckan/" + W + "/juridik" in o.text)
check("unknown week or industry: 404", c.get("/veckan/2026-v54").status_code == 404
      and c.get(f"/veckan/{W}/finns-inte").status_code == 404 and c.get("/veckan/2020-v10").status_code == 404)
check("week 5 written short goes to its address",
      c.get(f"/veckan/{LAST.isocalendar()[0]}-v{LAST.isocalendar()[1]}/stad", follow_redirects=False).status_code
      in (200, 301))
f = c.get("/upphandlingar/bransch/stad/veckan.xml")
check("RSS per industry", f.status_code == 200 and "<item>" in f.text and f"/veckan/{W}/stad" in f.text, f.status_code)
check("RSS for all", c.get("/veckan/feed.xml").status_code == 200)
check("county feeds have no week", c.get("/upphandlingar/lan/orebro/veckan.xml").status_code == 404)
check("the industry page links to its week", f"/veckan/{W}/stad" in c.get("/upphandlingar/bransch/stad").text)
check("in the menu", 'href="/veckan"' in c.get("/").text)
sm = "".join(c.get(f"/sitemap-{i}.xml").text for i in (1,))
check("in the sitemap: the overview and industries with enough", f"/veckan/{W}</loc>" in sm
      and f"/veckan/{W}/stad</loc>" in sm and f"/veckan/{W}/juridik</loc>" not in sm)

print()
print("FAIL" if failures else "OK")
sys.exit(1 if failures else 0)
