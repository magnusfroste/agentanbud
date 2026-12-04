#!/usr/bin/env python3
"""IndexNow after the nightly sync, and the start page served from memory.

IndexNow (scraper/indexnow.py) tells Bing and the other engines that share it
about the tender pages added since the last run. The engine is a mock here:
no network. The start page (app/main.py) is rendered once per sync, post or
day instead of on every request.

Run: python3 scripts/test_indexnow.py
"""
import json
import os
import pathlib
import sys
import tempfile
from datetime import date

os.environ["ADMIN_API_KEY"] = "k" * 64
os.environ.pop("INDEXNOW_KEY", None)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app.db import connect, log_sync, upsert_tender  # noqa: E402
from scraper import indexnow  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


DB = tempfile.mktemp(suffix=".db")
c = TestClient(m.create_app(DB), base_url="https://testserver")
today = date.today().isoformat()


def add(sid, title, published=today):
    conn = connect(DB)
    upsert_tender(conn, {"source_system": "mercell", "source_id": sid, "tender_url": "https://example.invalid",
                         "title": title, "authority": "Region Halland", "cpv_codes": ["72000000"],
                         "deadline": "2099-01-01", "published_at": published, "description": "", "value": None,
                         "procedure": None, "contract_type": None, "document_type": None, "region": None,
                         "raw_json": "{}"})
    conn.commit()
    tid = conn.execute("SELECT id FROM tenders WHERE source_id = ?", (sid,)).fetchone()[0]
    conn.close()
    return tid


old = add("1", "Gammal upphandling", "2020-01-01")
new = add("2", "Ny upphandling")

sent = []
status = {"code": 200}


def handler(request):
    sent.append(json.loads(request.content))
    return httpx.Response(status["code"])


client = httpx.Client(transport=httpx.MockTransport(handler))

print("The key")
key = c.get("/indexnow.txt").text
check("/indexnow.txt serves a key", len(key) >= 8 and key.isalnum(), key)
check("…the same one every time", c.get("/indexnow.txt").text == key)

print("\nFirst night")
n = indexnow.run(DB, client=client)
body = sent[-1]
check("the new tender page is sent, the old one not",
      f"{indexnow.SITE}/tenders/{new}" in body["urlList"] and f"{indexnow.SITE}/tenders/{old}" not in body["urlList"],
      str(body["urlList"]))
check("…with the start page, the host, the key and where the key is",
      f"{indexnow.SITE}/" in body["urlList"] and body["host"] == indexnow.HOST and body["key"] == key
      and body["keyLocation"] == indexnow.SITE + "/indexnow.txt", str(body)[:300])
check("…and the count is returned", n == len(body["urlList"]), str(n))

print("\nThe next nights")
sent.clear()
check("nothing new: nothing is sent", indexnow.run(DB, client=client) == 0 and not sent)
newer = add("3", "Ännu nyare upphandling")
indexnow.run(DB, client=client)
check("a tender added since: only it, and the start pages",
      [u for u in sent[-1]["urlList"] if "/tenders/" in u] == [f"{indexnow.SITE}/tenders/{newer}"], str(sent[-1]))
status["code"] = 500
newest = add("4", "Den nyaste")
indexnow.run(DB, client=client)
status["code"] = 200
sent.clear()
indexnow.run(DB, client=client)
check("a refused night is sent again the next night",
      sent and f"{indexnow.SITE}/tenders/{newest}" in sent[-1]["urlList"], str(sent))
conn = connect(DB)
last = conn.execute("SELECT status, message FROM sync_log WHERE source = 'indexnow' ORDER BY id DESC LIMIT 1").fetchone()
conn.close()
check("…and the sync log says what was sent", last["status"] == "ok" and "IndexNow" in last["message"], str(dict(last)))

print("\nThe start page from memory")
first = c.get("/").text
again = c.get("/").text
check("the same page twice is the same page", first == again)
add("5", "Upphandling efter synken")
conn = connect(DB)
before = conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]
log_sync(conn, "mercell", "ok", 1, "next sync")
conn.execute("UPDATE sync_log SET run_at = datetime('now', '+1 minute') WHERE id = (SELECT MAX(id) FROM sync_log)")
conn.commit()
conn.close()
after_sync = c.get("/").text
check("a new sync renders it again, with the new count",
      after_sync != first and (f"{before:,}".replace(",", " ") in after_sync or str(before) in after_sync),
      f"{before}")
conn = connect(DB)
views = {r[0]: r[1] for r in conn.execute("SELECT query, COUNT(*) FROM usage_log WHERE action = 'view' GROUP BY query")}
conn.close()
check("a visit to the cached page is still a page view; the key file is not", views.get("/", 0) >= 3
      and "/indexnow.txt" not in views, str(views))

print("\nOK" if not failures else f"\n{failures} FAILED")
sys.exit(1 if failures else 0)
