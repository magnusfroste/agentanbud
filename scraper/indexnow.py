"""
Tell search engines what changed tonight, through IndexNow.

Google reads the sitemap; Bing, Yandex, Seznam, Naver and the others that
share IndexNow are told directly instead. On 4 December 2026 a search engine
other than Google had no page of agentanbud.se, while the nightly sync adds a
few hundred tender pages that only Google would find.

After the sync this step sends the pages that are new since the last run:
every tender page added since then (by id), the blog posts published or
changed since then, and the start and search pages, whose content moved. One
POST to api.indexnow.org, which passes it on to every participating engine.

The key that proves the site is ours is INDEXNOW_KEY, or one generated on the
first run and kept in source_state; /indexnow.txt serves it (app/main.py).
SCRAPE_INDEXNOW=false turns this off.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
from typing import Optional

import httpx

from app.db import connect, init_db, log_sync

LOG = logging.getLogger(__name__)
SOURCE = "indexnow"
ENDPOINT = "https://api.indexnow.org/indexnow"
SITE = "https://www.agentanbud.se"
HOST = "www.agentanbud.se"
KEY_FILE = "/indexnow.txt"
MAX_URLS = 10_000            # per request, the protocol's limit
FIRST_RUN_DAYS = 2           # with no watermark yet, the last two days' tenders
ALWAYS = ("/", "/browse", "/upphandlingar")


def key(conn) -> str:
    """The site's IndexNow key: INDEXNOW_KEY, or one made once and kept."""
    k = os.environ.get("INDEXNOW_KEY", "").strip()
    if k:
        return k
    row = conn.execute("SELECT value FROM source_state WHERE source = 'indexnow_key'").fetchone()
    if row and row[0]:
        return row[0]
    k = secrets.token_hex(16)
    conn.execute("INSERT OR IGNORE INTO source_state (source, value) VALUES ('indexnow_key', ?)", (k,))
    conn.commit()
    return conn.execute("SELECT value FROM source_state WHERE source = 'indexnow_key'").fetchone()[0]


def _state(conn) -> dict:
    row = conn.execute("SELECT value FROM source_state WHERE source = ?", (SOURCE,)).fetchone()
    try:
        return json.loads(row[0]) if row and row[0] else {}
    except ValueError:
        return {}


def changed(conn) -> tuple[list[str], dict]:
    """(URLs to send, the state to keep once they are sent)."""
    st = _state(conn)
    last_id = st.get("last_id")
    if last_id is None:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM tenders WHERE published_at >= date('now', ?) ORDER BY id",
            (f"-{FIRST_RUN_DAYS} days",))]
    else:
        ids = [r[0] for r in conn.execute("SELECT id FROM tenders WHERE id > ? ORDER BY id", (last_id,))]
    since = st.get("posts_since") or "1970-01-01"
    posts = [r[0] for r in conn.execute(
        "SELECT slug FROM posts WHERE status = 'published' AND COALESCE(updated_at, published_at) > ?",
        (since,))]
    top = conn.execute("SELECT MAX(id) FROM tenders").fetchone()[0] or 0
    now = conn.execute("SELECT datetime('now')").fetchone()[0]
    urls = [f"{SITE}{p}" for p in ALWAYS] if (ids or posts) else []
    urls += [f"{SITE}/blogg/{s}" for s in posts]
    urls += [f"{SITE}/tenders/{i}" for i in ids]
    return urls, {"last_id": max(top, last_id or 0), "posts_since": now}


def run(db_path: str, client: Optional[httpx.Client] = None) -> int:
    init_db(db_path)
    conn = connect(db_path)
    try:
        urls, new_state = changed(conn)
        if not urls:
            log_sync(conn, SOURCE, "ok", 0, "inget nytt att anmäla")
            return 0
        k = key(conn)
        own = client is None
        client = client or httpx.Client(timeout=httpx.Timeout(30.0))
        sent, failed = 0, []
        try:
            for i in range(0, len(urls), MAX_URLS):
                batch = urls[i:i + MAX_URLS]
                body = {"host": HOST, "key": k, "keyLocation": SITE + KEY_FILE, "urlList": batch}
                try:
                    r = client.post(ENDPOINT, json=body,
                                    headers={"Content-Type": "application/json; charset=utf-8"})
                except httpx.HTTPError as exc:
                    failed.append(type(exc).__name__)
                    continue
                if r.status_code in (200, 202):
                    sent += len(batch)
                else:
                    failed.append(str(r.status_code))
        finally:
            if own:
                client.close()
        if not failed:
            conn.execute("INSERT INTO source_state (source, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) "
                         "ON CONFLICT(source) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP",
                         (SOURCE, json.dumps(new_state)))
        log_sync(conn, SOURCE, "ok" if not failed else "error", sent,
                 f"{sent} adresser anmälda till IndexNow"
                 + (f"; fel: {', '.join(failed)} (skickas igen nästa natt)" if failed else ""))
        conn.commit()
        return sent
    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level="INFO")
    print(run(os.environ.get("DB_PATH", "/data/application.db")))
