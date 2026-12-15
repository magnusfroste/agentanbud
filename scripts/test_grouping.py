#!/usr/bin/env python3
"""Near-identical notices on a results page become one card (app/grouping.py).

Run: python3 scripts/test_grouping.py
"""
import os
import pathlib
import sys
import tempfile

os.environ["ADMIN_API_KEY"] = "k" * 64
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as m  # noqa: E402
from app.db import connect, upsert_tender  # noqa: E402
from app.grouping import group_similar  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


AH = "Akademiska Hus Aktiebolag, Göteborg"
D = "2027-01-08T22:59:00Z"


def t(i, title, buyer=AH, deadline=D):
    return {"id": i, "title": title, "authority": buyer, "deadline": deadline}


print("The rule")
page = [t(1, "Ramavtal Tak och plåtarbeten Lund Alnarp"), t(2, "Ramavtal Tak och plåtarbeten Karlstad"),
        t(3, "Städning av skolor", "Uddevalla kommun"), t(4, "Ramavtal Tak och plåtarbeten -Luleå"),
        t(5, "Ramavtal Tak och plåtarbeten Gävle", "Akademiska Hus Aktiebolag, GÖTEBORG")]
out = group_similar(page)
check("five notices become two cards", [x["id"] for x in out] == [1, 3], [x["id"] for x in out])
check("the others are links under the first, in page order",
      [s["id"] for s in out[0]["siblings"]] == [2, 4, 5])
check("labelled by what tells them apart", [s["label"] for s in out[0]["siblings"]] == ["Karlstad", "Luleå", "Gävle"],
      [s["label"] for s in out[0]["siblings"]])
check("a lone notice is untouched", "siblings" not in out[1])
check("another deadline is another card",
      len(group_similar([t(1, "Ramavtal Tak och plåtarbeten Lund"),
                         t(2, "Ramavtal Tak och plåtarbeten Umeå", deadline="2027-02-01T22:59:00Z")])) == 2)
check("another buyer is another card",
      len(group_similar([t(1, "Ramavtal Tak och plåtarbeten Lund"),
                         t(2, "Ramavtal Tak och plåtarbeten Lund", buyer="Region Skåne")])) == 2)
check("two words in common are not enough",
      len(group_similar([t(1, "Ramavtal städtjänster"), t(2, "Ramavtal städmaterial och papper")])) == 2)
check("a shared start that is a small part of long titles is not enough",
      len(group_similar([t(1, "Upphandling av ramavtal för konsulttjänster inom IT-säkerhet och nätverk"),
                         t(2, "Upphandling av ramavtal för möbler till skolor och förskolor i kommunen")])) == 2)
check("no deadline, no grouping", len(group_similar([t(1, "Ramavtal Tak och plåt A", deadline=None),
                                                     t(2, "Ramavtal Tak och plåt B", deadline=None)])) == 2)

print("On the page")
DB = tempfile.mktemp(suffix=".db")
c = TestClient(m.create_app(DB), base_url="https://testserver")
conn = connect(DB)
for i, town in enumerate(["Lund Alnarp", "Karlstad", "Uppsala"]):
    upsert_tender(conn, {"source_system": "mercell", "source_id": str(i), "tender_url": "https://example.invalid",
                         "title": f"Ramavtal Tak och plåtarbeten {town}", "authority": AH, "cpv_codes": ["45261000"],
                         "deadline": "2099-01-08T22:59:00Z", "published_at": "2026-11-30", "description": "",
                         "value": None, "procedure": None, "contract_type": None, "document_type": None,
                         "region": "Skåne län", "raw_json": "{}"})
conn.commit()
ids = [r[0] for r in conn.execute("SELECT id FROM tenders ORDER BY id")]
conn.close()
html = c.get("/browse", params={"q": "plåtarbeten"}, headers={"user-agent": "Mozilla/5.0 Safari/605"}).text
check("one card", html.count('class="tender-card"') == 1, html.count('class="tender-card"'))
check("the count says all three", "3 träffar" in html)
check("the others under it, linked", f'href="/tenders/{ids[1]}">Karlstad</a>' in html
      and f'href="/tenders/{ids[2]}">Uppsala</a>' in html and "+2 liknande" in html)

print()
print("FAIL" if failures else "OK")
sys.exit(1 if failures else 0)
