#!/usr/bin/env python3
"""Signals (app/signals.py): what changed for a buyer or an industry in 30 days.

Run: python3 scripts/test_signals.py
"""
import json
import os
import pathlib
import sys
import tempfile
from datetime import timedelta

os.environ["ADMIN_API_KEY"] = "k" * 64
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app import hubs, related, signals  # noqa: E402
from app.db import connect, init_db, upsert_tender  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


TODAY = signals._today()
DB = tempfile.mktemp(suffix=".db")
c = TestClient(m.create_app(DB), base_url="https://testserver")
conn = connect(DB)
n = 0


def add(src, title, buyer, days_ago, cpv=("34144210",), value=None, winners=None):
    """A notice published days_ago; returns its id."""
    global n
    n += 1
    day = TODAY - timedelta(days=days_ago)
    upsert_tender(conn, {"source_system": src, "source_id": str(n), "tender_url": "https://example.invalid",
                         "title": title, "authority": buyer, "cpv_codes": list(cpv),
                         "deadline": (TODAY + timedelta(days=30)).isoformat() + "T22:59:00Z",
                         "published_at": day.isoformat(), "description": "", "value": value,
                         "procedure": None, "contract_type": None, "document_type": None,
                         "region": "Skåne län", "raw_json": "{}", "winner_name": winners})
    return conn.execute("SELECT id FROM tenders WHERE source_system = ? AND source_id = ?", (src, str(n))).fetchone()[0]


# Svalövs kommun: a fire engine two years ago, a tanker now, same supplier.
old = add("ted_awards", "Tankbil räddningstjänsten 2024", "Svalövs kommun", 700, winners=["Floby Rescue AB"])
# Nearer, the same category and one word in common, but another vehicle.
add("ted_awards", "Släckbil till räddningstjänsten", "Svalövs kommun", 400, winners=["Brand AB"])
add("ted_awards", "Tankbil till räddningstjänsten", "Svalövs kommun", 3, value=4.5e6, winners=["FLOBY RESCUE AB"])
add("ted_awards", "Tankbil till räddningstjänsten", "Svalövs kommun", 2, value=4.5e6,
    winners=["Floby Rescue AB"])                                    # republished: once
# Same category, no word in common: not "last time".
add("ted_awards", "Hydraulslangar", "Svalövs kommun", 5, winners=["Slang AB"])
# A word in common but a lot of the same round (40 days): not "last time" either.
add("ted_awards", "Räddningsfordon lätt", "Lunds kommun", 60, winners=["A Fordon AB"])
add("ted_awards", "Räddningsfordon tung", "Lunds kommun", 20, winners=["B Fordon AB"], value=999999999.0)
for i in range(5):                                                  # enough for a buyer page
    add("mercell", f"Skolmat {i}", "Svalövs kommun", 300 + i, cpv=("15000000",))
add("ted_pin", "Kommande brandbilar", "Svalövs kommun", 10)
add("ted_pin", "Gammal förhandsannons", "Svalövs kommun", 45)        # outside the window
# Cleaning: Höörs kommun new in the industry, Eslövs kommun not, a builder
# with one cleaning code not.
add("mercell", "Städning skolor", "Eslövs kommun", 400, cpv=("90911200",))
add("mercell", "Städning förskolor", "Eslövs kommun", 4, cpv=("90911200",))
new_id = add("mercell", "Lokalvård", "Höörs kommun, HÖÖR", 6, cpv=("90911200",))
add("mercell", "Ombyggnad skola", "Byggbolaget AB", 7, cpv=("45000000", "90911200"))
add("ted", "Ernst &amp; Young-utbildning", "Revision &amp; Co", 3, cpv=("79212000",))
conn.commit()
related.reset(conn)
signals.reset()

print("A buyer")
s = signals.for_buyer(conn, "Svalövs kommun")
aw = {x["title"]: x for x in s["lists"]["award"]}
check("each award once, the republished one too", s["totals"]["award"] == 2, s["totals"])
t = aw.get("Tankbil till räddningstjänsten")
check("the newest copy is shown", t is not None and t["winners"] == ["Floby Rescue AB"], t)
check("last time: the tanker of two years ago, not last year's fire engine", t and t["prev"] and t["prev"]["id"] == old, t and t["prev"])
check("by the same supplier, spellings merged", t and t["same"] is True)
check("the value in kronor", t and t["value_text"] == "4 miljoner kronor", t and t["value_text"])
check("a word in common is needed, not only the category", aw["Hydraulslangar"]["prev"] is None)
check("the prior information notice inside the window", [x["title"] for x in s["lists"]["pin"]] == ["Kommande brandbilar"])
check("and a summary", s["summary"] == "2 tilldelningar och 1 förhandsannons.", s["summary"])
lund = signals.for_buyer(conn, "Lunds kommun")["lists"]["award"]
check("an earlier lot of the same round is not last time", lund and lund[0]["prev"] is None, lund)
check("a placeholder value is no value", lund and lund[0]["value_text"] is None)
check("a buyer with nothing is empty", signals.for_buyer(conn, "Ingen kommun")["count"] == 0)

print("An industry")
stad = hubs.find("bransch", "stad")
s = signals.for_sector(conn, stad)
new = [x["buyer"] for x in s["lists"]["new"]]
check("a first notice in the industry is a new buyer", new == ["Höörs kommun"], new)
check("linked to the notice", s["lists"]["new"][0]["id"] == new_id)
check("the industry's awards only", s["totals"]["award"] == 0, s["totals"])
renewal = [{"open_id": new_id, "open_title": "Lokalvård", "title": "Lokalvård 2022", "buyer": "Höörs kommun",
            "buyer_slug": None, "published_text": "mars 2022", "suppliers": 2,
            "incumbents": [{"name": "Städ AB", "slug": None}]}, {"open_id": None, "title": "x"}]
s = signals.for_sector(conn, stad, renewal)
check("an expected framework out now is a signal", [x["title"] for x in s["lists"]["renewal"]] == ["Lokalvård"]
      and s["lists"]["renewal"][0]["incumbents"][0]["name"] == "Städ AB", s["lists"]["renewal"])
check("summary names it", s["summary"].startswith("1 väntat avtal ute igen"), s["summary"])

print("Pages")
h = c.get("/upphandlingar/bransch/stad").text
check("the industry page shows them", "Vad som hänt inom städ" in h and "Ny köpare" in h and "Höörs kommun" in h, h[:0])
slug = related._snapshot(conn).buyers[related._snapshot(conn).by_match["svalövs kommun"]]["slug"]
h = c.get(f"/kopare/{slug}").text
check("the buyer page shows them", "Vad som hänt hos Svalövs kommun" in h and "Tankbil till räddningstjänsten" in h, slug)
check("with last time", "Samma leverantör som förra gången" in h and "Floby Rescue AB" in h)
check("no signals, no section", "Vad som hänt" not in c.get("/upphandlingar/bransch/it").text)

print("MCP: what_changed")
import asyncio  # noqa: E402
import mcp_server  # noqa: E402


def wc(**a):
    return asyncio.run(mcp_server._what_changed(conn, a))[0].text


t = wc(authority="Svalövs kommun", days=30)
check("a buyer's month", "hos Svalövs kommun" in t and "Tankbil till räddningstjänsten" in t
      and "samma leverantör igen" in t and "Kommande brandbilar" in t, t)
check("days narrows it", "Kommande brandbilar" not in wc(authority="Svalövs kommun", days=7))
check("an unknown buyer is said so", "Hittar ingen köpare" in wc(authority="Ingen kommun"))
t = wc(sector="stad", days=30)
check("an industry by slug", "inom städ" in t and "Nya köpare i branschen" in t and "Höörs kommun" in t, t)
check("or by name", "Höörs kommun" in wc(sector="Städ och fastighetsservice", days=30))
check("an unknown industry lists the real ones", "Okänd bransch" in wc(sector="rymd") and "stad" in wc(sector="rymd"))
check("a CPV prefix", "inom CPV 9091" in wc(cpv="9091", days=30) and "Höörs kommun" in wc(cpv="9091", days=30))
check("a buyer within an industry", "Tankbil" not in wc(authority="Svalövs kommun", sector="stad", days=30))
t = wc(days=30)
check("the whole country", "i hela Sverige" in t and "Nya köpare (första annonsen hos oss)" in t, t)
check("nothing new says so", "Inget nytt" in wc(sector="juridik", days=30))
check("limit caps each kind", wc(authority="Svalövs kommun", days=30, limit=1).count("→") == 1)
r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
check("listed over HTTP", "what_changed" in [x["name"] for x in r["result"]["tools"]])

print("TED's &amp;")
r0 = tuple(conn.execute("SELECT title, authority FROM tenders WHERE source_system = 'ted'").fetchone())
check("unescaped when stored", r0
      == ("Ernst & Young-utbildning", "Revision & Co"), r0)
conn.execute("UPDATE tenders SET title = 'A &amp; B', winner_name = ? WHERE id = ?",
             (json.dumps(["X &amp; Y AB"]), old))
conn.commit()
init_db(DB)
row = conn.execute("SELECT title, winner_name FROM tenders WHERE id = ?", (old,)).fetchone()
check("and in rows stored before", row[0] == "A & B" and json.loads(row[1]) == ["X & Y AB"], tuple(row))
conn.close()

print()
print("FAIL" if failures else "OK")
sys.exit(1 if failures else 0)
