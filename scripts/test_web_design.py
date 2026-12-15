#!/usr/bin/env python3
"""The December 2026 design pass: search on the start page, a compact header,
result cards in Swedish and in words.

Run: python3 scripts/test_web_design.py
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

failures = 0


def check(label, ok, detail=""):
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  — {detail}" if detail and not ok else ""))
    if not ok:
        failures += 1


DB = tempfile.mktemp(suffix=".db")
c = TestClient(m.create_app(DB), base_url="https://testserver")
conn = connect(DB)
for sid, src, title, deadline, value, cpv, doctype in [
        ("1", "mercell", "Ramavtal Tak", "2099-01-08T22:59:00Z", 5000000.0, ["45261000"], "Contract"),
        ("2", "lov", "Hemtjänst enligt LOV", None, None, [], "LOV")]:
    upsert_tender(conn, {"source_system": src, "source_id": sid, "tender_url": "https://example.invalid",
                         "title": title, "authority": "Växjö kommun", "cpv_codes": cpv, "deadline": deadline,
                         "published_at": "2026-11-30", "description": "", "value": value,
                         "procedure": "open", "contract_type": None, "document_type": doctype,
                         "region": "Kronobergs län", "raw_json": "{}"})
conn.commit()
conn.close()
H = {"user-agent": "Mozilla/5.0 (Macintosh) Safari/605"}

print("Start page")
html = c.get("/", headers=H).text
check("a search box that searches /browse", 'action="/browse"' in html and 'name="q"' in html)
check("…with suggestions while typing", 'data-suggest="hero-suggest"' in html and 'id="hero-suggest"' in html)
check("…and a label for screen readers", '<label for="hero-q"' in html)
js = c.get("/static/app.js").text
check("the suggestion script serves every search box", "input[data-suggest]" in js and "/api/suggest" in js)

print("Header")
head = html[html.find('<header class="site">'):html.find("</header>")]
check("the theme button sits beside the menu, not in it",
      head.find('id="theme-toggle"') > head.find("</nav>") > 0)

print("Result cards")
html = c.get("/browse", headers=H).text
start = html.find('class="tender-card"')
card = html[start:html.find("</a>", start)]
lov = html[html.find('href="/tenders/2"'):]
check("the deadline in Swedish words", "Sista anbudsdag: 8 januari 2099" in card, card[:1500])
check("…days left spelled out", "dagar kvar" in card and "d kvar<" not in card)
check("the value in kronor, without decimals", "5 000 000 kr" in card and "SEK" not in card)
check("what it is in words, not its CPV number", "Uppförande av taklag" in card and ">45261000<" not in card, card[:1500])
check("the source by name", ">Mercell<" in card and ">mercell<" not in card)
check("no internal labels", ">Contract<" not in card and ">open<" not in card)
check("LOV: ansökan löpande", "Ansökan löpande" in lov and ">Löpande<" in lov, lov[:800])

print("Search page filters")
html = c.get("/browse", params={"q": "tak"}, headers=H).text
check("the other filters fold under 'Fler filter'", 'id="filter-more"' in html and 'class="filter-rest"' in html)
check("…closed when none is set", 'aria-expanded="false"' in html[html.find('id="filter-more"') - 200:])
html = c.get("/browse", params={"q": "tak", "source": "mercell", "sort": "newest"}, headers=H).text
check("…open, with their number, when some are", 'class="filter-rest open"' in html and "Fler filter (2)" in html)
check("Enter searches from the search box (type=search)",
      'type="search" id="f-q"' in html and 'input[type="search"].filter-input' in html)

print()
print("FAIL" if failures else "OK")
sys.exit(1 if failures else 0)
