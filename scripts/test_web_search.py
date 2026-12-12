#!/usr/bin/env python3
"""The web search helps where it used to stop.

- /api/suggest gives buyers, industries and counties while typing, as links.
- A search with no hits offers other words that do find open tenders, as MCP
  search_tenders already did (mcp_server._suggestions).
- A results page has a "Bevaka sökningen" button: its calendar feed.

Run: python3 scripts/test_web_search.py
"""
import os
import pathlib
import sys
import tempfile

os.environ["ADMIN_API_KEY"] = "k" * 64
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
import mcp_server  # noqa: E402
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
mcp_server.DB_PATH = DB
conn = connect(DB)
for i, (title, buyer) in enumerate([("Parkeringsövervakning", "Region Halland"),
                                    ("Städning av skolor", "Hallsbergs kommun")]):
    upsert_tender(conn, {"source_system": "mercell", "source_id": str(i), "tender_url": "https://example.invalid",
                         "title": title, "authority": buyer, "cpv_codes": ["98351000"],
                         "deadline": "2099-01-01", "published_at": "2026-11-01", "description": "",
                         "value": None, "procedure": None, "contract_type": None, "document_type": None,
                         "region": "Hallands län", "raw_json": "{}"})
conn.commit()
related.reset(conn)
conn.close()
H = {"user-agent": "Mozilla/5.0 (Macintosh) Safari/605"}

print("Suggestions while typing")
items = c.get("/api/suggest", params={"q": "hall"}).json()["items"]
labels = [i["label"] for i in items]
check("a buyer whose name contains it", "Region Halland" in labels, labels)
check("…and one where it starts the name comes first",
      labels.index("Hallsbergs kommun") < labels.index("Region Halland")
      if "Hallsbergs kommun" in labels and "Region Halland" in labels else False, labels)
check("a county", "Hallands län" in labels, labels)
check("a buyer without a page links to its tenders", any(i["url"] == "/browse?authority=Region+Halland" for i in items), items)
check("counties link to their hub", any(i["url"].startswith("/upphandlingar/lan/") for i in items))
check("one letter suggests nothing", c.get("/api/suggest", params={"q": "h"}).json()["items"] == [])
check("nothing matching, nothing suggested", c.get("/api/suggest", params={"q": "zzqx"}).json()["items"] == [])
r = c.get("/api/suggest", params={"q": "<script>"})
check("odd input is just a search", r.status_code == 200 and r.json()["items"] == [])

print("No hits")
# The web search is tolerant enough that a made-up zero-hit search with a
# working alternative is hard to build here. mcp_server._suggestions is the
# MCP search's own; this checks the page asks it and shows what it says.
asked = []
real = mcp_server._suggestions
mcp_server._suggestions = lambda conn, q, limit=4: asked.append(q) or [("parkeringsövervakning", 1)]
html = c.get("/browse", params={"q": "parking enforcement"}, headers=H).text
mcp_server._suggestions = real
check("the zero-hit search is what is asked about", asked == ["parking enforcement"], asked)
check("other words that do find something", "/browse?q=parkerings%C3%B6vervakning" in html,
      html[html.find('class="empty"'):][:900])
check("…with their count", "(1)" in html)
check("the real thing answers without error",
      c.get("/browse", params={"q": "parking enforcement"}, headers=H).status_code == 200)
check("and the search can be watched", "/kalender.ics?q=" in html)
html = c.get("/browse", params={"q": "zzqxyy"}, headers=H).text
check("no other word: just the advice", "Prova ett bredare" in html and "alt-searches" not in html)

print("Results")
html = c.get("/browse", params={"q": "städning"}, headers=H).text
check("a watch button on the results", "Bevaka sökningen" in html and "/kalender.ics?q=st%C3%A4dning" in html)
html = c.get("/browse", headers=H).text
check("…not without a search (nothing to watch but everything)", "Bevaka sökningen" not in html)
check("the search box has its suggestion list", 'id="suggest-list"' in html)

print()
print("FAIL" if failures else "OK")
sys.exit(1 if failures else 0)
