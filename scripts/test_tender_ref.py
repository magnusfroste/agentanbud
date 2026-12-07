#!/usr/bin/env python3
"""A search for "#700562", the number a tender's page shows, finds that tender.

Someone searched the web search box for '#700562' seven times (27 November,
4 December) and got nothing. Now the web search goes to the tender's page,
the REST API answers with that one tender and MCP search_tenders answers as
get_tender does. A bare number stays a search: '784615' is a CPV code.

Run: python3 scripts/test_tender_ref.py
"""
import asyncio
import os
import pathlib
import sys
import tempfile

os.environ["ADMIN_API_KEY"] = "k" * 64
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
import mcp_server  # noqa: E402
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
upsert_tender(conn, {"source_system": "mercell", "source_id": "1", "tender_url": "https://example.invalid",
                     "title": "Parkeringsövervakning 784615", "authority": "Region Halland",
                     "cpv_codes": ["98351000"], "deadline": "2099-01-01", "published_at": "2026-11-01",
                     "description": "", "value": None, "procedure": None, "contract_type": None,
                     "document_type": None, "region": None, "raw_json": "{}"})
conn.commit()
tid = conn.execute("SELECT id FROM tenders").fetchone()[0]
conn.close()
H = {"user-agent": "Mozilla/5.0 (Macintosh) Safari/605"}

print("On the web")
r = c.get("/browse", params={"q": f"#{tid}"}, headers=H, follow_redirects=False)
check("'#id' goes to the tender's page", r.status_code == 303 and r.headers["location"] == f"/tenders/{tid}",
      f"{r.status_code} {r.headers.get('location')}")
r = c.get("/browse", params={"q": f"  # {tid} "}, headers=H, follow_redirects=False)
check("…with spaces around it too", r.status_code == 303)
r = c.get("/browse", params={"q": "#999999"}, headers=H, follow_redirects=False)
check("an id that does not exist is an ordinary search", r.status_code == 200)
conn = connect(DB)
logged = conn.execute("SELECT json_extract(meta, '$.results') FROM usage_log WHERE query = ?",
                      (f"#{tid}",)).fetchone()
conn.close()
check("…and the jump is logged as a search that found something, not as unmet demand",
      logged is not None and logged[0] == 1, str(logged))

print("\nREST")
j = c.get("/api/tenders", params={"q": f"#{tid}"}).json()
check("'#id' answers with that one tender", j["total"] == 1 and j["items"][0]["id"] == tid, str(j)[:200])
j = c.get("/api/tenders", params={"q": "784615"}).json()
check("a bare number is still a search (it is also a CPV code)", j["total"] == 1, str(j)[:200])

print("\nMCP")
conn = connect(DB)
text = asyncio.run(mcp_server._search_tenders_uncached(conn, {"query": f"#{tid}"}))[0].text
conn.close()
check("search_tenders '#id' answers with the tender", "Parkeringsövervakning" in text, text[:200])

print("\nReferences from other databases")
conn = connect(DB)
for sys_, sid, url in [("ted", "3341-2026", "https://ted.europa.eu/en/notice/-/detail/3341-2026"),
                       ("mercell", "11227741", "https://app.mercell.com/tender/1341438007/utbildningssystem"),
                       ("kommersannons", "73474", "https://www.kommersannons.se/elite/notice/NoticeOverview.aspx?ProcurementId=73474")]:
    upsert_tender(conn, {"source_system": sys_, "source_id": sid, "tender_url": url, "title": f"Från {sys_}",
                         "authority": "Region Halland", "cpv_codes": ["72000000"], "deadline": "2099-01-01",
                         "published_at": "2026-11-01", "description": "", "value": None, "procedure": None,
                         "contract_type": None, "document_type": None, "region": None, "raw_json": "{}"})
conn.commit()
ids = {r[0]: r[1] for r in conn.execute("SELECT source_system, id FROM tenders")}
conn.close()
for label, q, want in [("a TED publication number", "3341-2026", "ted"),
                       ("a TED link", "https://ted.europa.eu/en/notice/-/detail/3341-2026/html", "ted"),
                       ("a Mercell link, by the number in its address", "app.mercell.com/tender/1341438007/x", "mercell"),
                       ("a KommersAnnons link", "https://www.kommersannons.se/elite/notice/NoticeOverview.aspx?ProcurementId=73474", "kommersannons")]:
    r = c.get("/browse", params={"q": q}, headers=H, follow_redirects=False)
    check(f"{label} goes to our copy", r.status_code == 303 and r.headers["location"] == f"/tenders/{ids[want]}",
          f"{r.status_code} {r.headers.get('location')}")
check("a reference we do not have is an ordinary search",
      c.get("/browse", params={"q": "9999-2026"}, headers=H, follow_redirects=False).status_code == 200)

print("\nOK" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
