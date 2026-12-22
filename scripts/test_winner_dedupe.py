#!/usr/bin/env python3
"""A winner TED repeats once per lot is one win, and placeholder values are no values.

In December 2026 one framework with 81 lots named Norrlands Brandservice 81
times, and every count of wins credited it 81 times for one contract: 4,063
award notices held 43,843 winner names for 15,694 winners.

Run: python3 scripts/test_winner_dedupe.py
"""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
from datetime import timedelta

os.environ["ADMIN_API_KEY"] = "k" * 64
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app import hubs, weekly  # noqa: E402
from app.db import connect, init_db, upsert_tender  # noqa: E402
from mcp_shared import aggregate_winners, plausible_value  # noqa: E402
from scraper.ted_awards import _extract_list, _map_record  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


print("The scraper")
nb = "Norrlands Brandservice & Brandredskap AB"
check("a winner repeated per lot is named once", _extract_list({"swe": [nb] * 81}) == [nb])
check("several winners keep their order", _extract_list({"swe": ["B", "A", "B", "C", "A"]}) == ["B", "A", "C"])
check("a single string", _extract_list({"eng": "X AB"}) == ["X AB"])
check("the list form as before", _extract_list([{"swe": "A"}, {"swe": "A"}, {"swe": "B"}]) == ["A", "B"])
rec = {"publication-number": "884560-2026", "title-proc": {"swe": "Brandsläckare och service"},
       "buyer-name": {"swe": ["Upphandlingskontoret"]}, "winner-name": {"swe": [nb] * 81},
       "publication-date": "2026-12-18+01:00"}
check("a mapped notice", _map_record(rec)["winner_name"] == [nb])

print("Stored notices are cleaned on start")
DB = tempfile.mktemp(suffix=".db")
init_db(DB)
conn = connect(DB)


def add(sid, winners, value=None, title="Brandsläckare och service", day="2026-12-18"):
    upsert_tender(conn, {"source_system": "ted_awards", "source_id": sid, "tender_url": "https://example.invalid",
                         "title": title, "authority": "Upphandlingskontoret", "cpv_codes": ["35111000"],
                         "deadline": None, "published_at": day, "description": "", "value": value,
                         "procedure": None, "contract_type": None, "document_type": None, "region": "Sverige",
                         "raw_json": "{}"})
    # As stored before the fix: written directly, repeats and all.
    conn.execute("UPDATE tenders SET winner_name = ? WHERE source_id = ?", (json.dumps(winners), sid))


add("1", [nb] * 81, value=16.0)
add("2", ["B AB", "A AB", "B AB", "C AB", "A AB"], value=3e6, title="Annat")
add("3", ["SWECO Sverige AB", "Sweco Sverige AB"], value=999999999.0, title="Tredje")
conn.commit()
conn.close()
init_db(DB)          # what a restart does
conn = connect(DB)
got = {sid: json.loads(w) for sid, w in conn.execute("SELECT source_id, winner_name FROM tenders")}
check("81 names become one", got["1"] == [nb], got["1"][:3])
check("order of first appearance kept", got["2"] == ["B AB", "A AB", "C AB"], got["2"])
check("spellings stay as written (merged when counted)", got["3"] == ["SWECO Sverige AB", "Sweco Sverige AB"])
init_db(DB)
check("a second start changes nothing", {sid: json.loads(w) for sid, w in conn.execute(
    "SELECT source_id, winner_name FROM tenders")} == got)

print("Counting wins")
conn.execute("UPDATE tenders SET winner_name = ? WHERE source_id = '1'", (json.dumps([nb] * 81),))
agg = aggregate_winners(conn)
check("one contract, one win, even if stored with repeats", agg["wins"][nb] == 1, agg["wins"][nb])
check("two spellings of Sweco on one notice: one win", sum(v for k, v in agg["wins"].items() if "weco" in k.lower()) == 1,
      agg["wins"])
check("a placeholder value is not shared out", nb not in agg["value_by_winner"]
      and not any("weco" in k.lower() for k in agg["value_by_winner"]), agg["value_by_winner"])
check("a real value is split between the winners", round(agg["value_by_winner"]["A AB"]) == 1_000_000,
      agg["value_by_winner"])

print("Placeholder values")
for v, ok in ((None, False), (0, False), (1, False), (16, False), (999, False), (999999999.0, False),
              (9999999.0, False), (99999999999999.0, False), (999000.0, True), (4_000_000.0, True), (1500, True)):
    check(f"{v!r}: {'a value' if ok else 'no value'}", plausible_value(v) == ok)

print("The week")
from datetime import date  # noqa: E402
r = weekly.report(conn, hubs.find("bransch", "bygg"), date(2026, 12, 14), today=date(2026, 12, 21))
conn.execute("UPDATE tenders SET cpv_codes = '[\"45000000\"]'")
conn.commit()
weekly._cache.clear()
r = weekly.report(conn, hubs.find("bransch", "bygg"), date(2026, 12, 14), today=date(2026, 12, 21))
a = {x["title"]: x for x in r["awards"]}
check("each winner once on the card", a["Brandsläckare och service"]["winners"] == ["Norrlands Brandservice & Brandredskap AB"],
      a["Brandsläckare och service"]["winners"])
check("Sweco once", a["Tredje"]["winners"] == ["SWECO Sverige AB"], a["Tredje"]["winners"])
check("the placeholder is no value", a["Tredje"]["value"] is None and a["Brandsläckare och service"]["value"] is None)
check("and the real one is", a["Annat"]["value"] == 3e6)
check("winners counted once a notice", {w["name"]: w["n"] for w in r["winners"]}.get(
    "Norrlands Brandservice & Brandredskap AB") == 1, r["winners"])
conn.close()

print()
print("FAIL" if failures else "OK")
sys.exit(1 if failures else 0)
