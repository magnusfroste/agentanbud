"""SQLite helpers — connection, schema bootstrap, upsert, log writer."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

LOG = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).parent / "schema.sql"


def resolve_db_path(requested: str | Path) -> Path:
    """Return the actual DB path to use.

    The app's DB lives in a Docker volume and the filename should never
    change across project renames — it's just ``application.db``.

    If somehow the configured file doesn't exist but a legacy name is
    present in the same directory, use that instead. This is a one-way
    safety net for users migrating from older installs.
    """
    p = Path(requested)
    if p.exists():
        return p
    # Legacy fallback chain (only consulted if the configured file is missing)
    for legacy_name in ("opentender.db", "agentanbud.db", "upphandling.db"):
        legacy = p.parent / legacy_name
        if legacy.exists():
            LOG.info("DB %s missing, using legacy %s", p, legacy)
            return legacy
    return p


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a connection with Row factory + WAL mode for safe concurrent reads."""
    p = resolve_db_path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    # WAL lets FastAPI readers run concurrently with the scraper writer.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path: str | Path) -> None:
    """Create schema if missing. Idempotent."""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


def _migrate(conn: sqlite3.Connection) -> None:
    """Apply idempotent column migrations to an existing tenders table.

    CREATE TABLE IF NOT EXISTS never adds columns to a table that already
    exists, so new columns are added here via ALTER TABLE guarded by a
    PRAGMA check. Cheap enough to run on every init_db().
    """
    for table, column, ddl in (
        ("tenders", "winner_name", "TEXT"),
        ("tenders", "buyer_city", "TEXT"),
        ("tenders", "buyer_type", "TEXT"),
        ("posts", "image_url", "TEXT"),
        ("learned_terms", "reviewed", "INTEGER DEFAULT 0"),
    ):
        try:
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.OperationalError:
            continue                      # table not created yet
        if cols and column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            LOG.info("migrated: added %s.%s column", table, column)
            if (table, column) == ("learned_terms", "reviewed"):
                # A status set by hand moved updated_at past created_at; the
                # night job writes both at once. Those decisions stay put.
                conn.execute("UPDATE learned_terms SET reviewed = 1 WHERE updated_at != created_at")

    _dedupe_winners(conn)
    _unescape_amp(conn)
    _backfill_fts(conn)


def _dedupe_winners(conn: sqlite3.Connection) -> None:
    """Award notices stored before the TED scraper deduped winners name one
    per lot: 4,063 notices held 43,843 names for 15,694 winners (Dec 2026),
    so 28,000 wins were counted that never happened. Keep each name once, in
    the order first seen. Idempotent: a clean list never matches."""
    try:
        n = conn.execute(
            "UPDATE tenders SET winner_name = (SELECT json_group_array(value) FROM "
            "(SELECT value, MIN(key) AS k FROM json_each(tenders.winner_name) GROUP BY value ORDER BY k)) "
            "WHERE source_system = 'ted_awards' AND winner_name LIKE '[%' "
            "AND json_array_length(winner_name) > "
            "(SELECT COUNT(DISTINCT value) FROM json_each(tenders.winner_name))").rowcount
    except sqlite3.OperationalError as exc:
        if "no such" in str(exc):
            return
        raise
    if n:
        conn.commit()
        LOG.info("migrated: deduped the winners of %d award notices", n)


def _unescape_amp(conn: sqlite3.Connection) -> None:
    """Rows stored before upsert_tender unescaped TED's "&amp;" (see there).
    Idempotent: a fixed row never matches again."""
    n = 0
    for col in ("title", "authority", "winner_name"):
        try:
            n += conn.execute(f"UPDATE tenders SET {col} = replace({col}, '&amp;', '&') "
                              f"WHERE {col} LIKE '%&amp;%'").rowcount
        except sqlite3.OperationalError as exc:
            if "no such" in str(exc):
                return
            raise
    if n:
        conn.commit()
        LOG.info("migrated: unescaped &amp; in %d fields", n)


def _backfill_fts(conn: sqlite3.Connection) -> None:
    """Populate tenders_fts for a database that already had rows.

    The triggers only index rows written after they exist, so an existing
    install would otherwise have an empty index and every search would fall
    back to LIKE. Runs once: after the first backfill the counts match and
    this is a single cheap COUNT on later startups.
    """
    try:
        total = conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]
        # NOT `COUNT(*) FROM tenders_fts` — an external-content FTS table
        # reports its content table's row count, so that number looks correct
        # even when nothing is indexed. The docsize shadow table holds one row
        # per genuinely indexed document, which is what we need to compare.
        indexed = conn.execute("SELECT COUNT(*) FROM tenders_fts_docsize").fetchone()[0]
    except sqlite3.Error as exc:
        LOG.warning("FTS unavailable, search falls back to LIKE: %s", exc)
        return
    if total and indexed < total:
        conn.execute("INSERT INTO tenders_fts(tenders_fts) VALUES ('rebuild')")
        LOG.info("migrated: built tenders_fts index over %d tenders "
                 "(was %d indexed)", total, indexed)


def upsert_tender(conn: sqlite3.Connection, t: dict) -> None:
    """Insert or replace a tender keyed on (source_system, source_id)."""
    # Normalise CPV list to JSON string
    if "cpv_codes" in t and not isinstance(t["cpv_codes"], str):
        t["cpv_codes"] = json.dumps(t["cpv_codes"], ensure_ascii=False)
    # winner_name is optional (only ted_awards sets it); normalise list→JSON
    wn = t.get("winner_name")
    if wn is not None and not isinstance(wn, str):
        wn = json.dumps(wn, ensure_ascii=False)
    # TED escapes "&" once too often in some notices: "Ernst &amp; Young",
    # which then counts as a supplier of its own. "&amp;" is the only entity
    # seen (Dec 2026).
    if wn:
        wn = wn.replace("&amp;", "&")
    t = {**t, **{k: t[k].replace("&amp;", "&") for k in ("title", "authority")
                 if isinstance(t.get(k), str) and "&amp;" in t[k]}}
    # Only the TED scrapers set buyer_city; default it so the other sources
    # keep working without knowing about the column.
    # buyer_type is derived, never supplied: computing it here means every
    # writer gets it, and the column can be filtered in SQL rather than each
    # caller re-deriving it in Python.
    from app.buyer_class import classify
    city = t.get("buyer_city") or None
    t = {**t, "winner_name": wn, "buyer_city": city,
         "buyer_type": classify(t.get("authority") or "", city)}
    conn.execute(
        """
        INSERT INTO tenders (
            source_system, source_id, tender_url, title, authority,
            cpv_codes, deadline, published_at, description, value,
            procedure, contract_type, document_type, region, winner_name, buyer_city,
            buyer_type, raw_json
        ) VALUES (
            :source_system, :source_id, :tender_url, :title, :authority,
            :cpv_codes, :deadline, :published_at, :description, :value,
            :procedure, :contract_type, :document_type, :region, :winner_name, :buyer_city,
            :buyer_type, :raw_json
        )
        ON CONFLICT(source_system, source_id) DO UPDATE SET
            tender_url=excluded.tender_url,
            title=excluded.title,
            authority=excluded.authority,
            cpv_codes=excluded.cpv_codes,
            deadline=excluded.deadline,
            published_at=excluded.published_at,
            description=excluded.description,
            value=excluded.value,
            procedure=excluded.procedure,
            contract_type=excluded.contract_type,
            document_type=excluded.document_type,
            region=excluded.region,
            winner_name=excluded.winner_name,
            buyer_city=excluded.buyer_city,
            buyer_type=excluded.buyer_type,
            raw_json=excluded.raw_json,
            fetched_at=CURRENT_TIMESTAMP
        """,
        t,
    )


def log_sync(conn: sqlite3.Connection, source: str, status: str, count: int, message: str = "") -> None:
    """Record a sync run for the dashboard's recent-runs view."""
    conn.execute(
        "INSERT INTO sync_log (source, status, count, message) VALUES (?, ?, ?, ?)",
        (source, status, count, message[:500]),
    )
    conn.commit()


def upsert_knowledge(conn: sqlite3.Connection, k: dict) -> None:
    """Insert or replace a knowledge item keyed on (source_system, source_id).

    Same pattern as upsert_tender: stable unique key, replace on conflict.
    Used for sustainability criteria and Q&A portal data.
    """
    if "tags" in k and not isinstance(k["tags"], str):
        k["tags"] = json.dumps(k["tags"], ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO knowledge (
            source_system, source_id, url, title, category, subcategory,
            tags, excerpt, body, raw_json
        ) VALUES (
            :source_system, :source_id, :url, :title, :category, :subcategory,
            :tags, :excerpt, :body, :raw_json
        )
        ON CONFLICT(source_system, source_id) DO UPDATE SET
            url=excluded.url,
            title=excluded.title,
            category=excluded.category,
            subcategory=excluded.subcategory,
            tags=excluded.tags,
            excerpt=excluded.excerpt,
            body=excluded.body,
            raw_json=excluded.raw_json,
            fetched_at=CURRENT_TIMESTAMP
        """,
        k,
    )


def log_usage(
    conn: sqlite3.Connection,
    channel: str,
    action: str,
    query: Optional[str] = None,
    meta: Optional[dict] = None,
) -> None:
    """Record one usage event for the /analytics page.

    Best-effort: callers should not let a logging failure break the
    request they're instrumenting.
    """
    conn.execute(
        "INSERT INTO usage_log (channel, action, query, meta) VALUES (?, ?, ?, ?)",
        (channel, action, query, json.dumps(meta, ensure_ascii=False) if meta else None),
    )
    conn.commit()


def bump_daily_counter(conn: sqlite3.Connection, kind: str, day: Optional[str] = None,
                       also: tuple[str, ...] = ()) -> None:
    """Increment an aggregated daily counter (one row per day+kind), and the
    counters in `also`, in one commit.

    Used for high-volume, low-information events — crawler pageviews — so a
    bot storm costs one UPDATE per day instead of one INSERT per request.
    """
    d = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn.executemany(
        "INSERT INTO daily_counters (day, kind, n) VALUES (?, ?, 1) "
        "ON CONFLICT(day, kind) DO UPDATE SET n = n + 1",
        [(d, k) for k in (kind, *also)],
    )
    conn.commit()


def prune_logs(conn: sqlite3.Connection, days: int = 30, counter_days: int = 400) -> None:
    """Cap the append-only log tables to a retention window so they can't grow
    without bound. Reclaims disk with VACUUM when a lot was deleted.

    daily_counters is kept much longer — it's one tiny row per day, so a
    year-plus of history costs nothing.

    Runs from the daily orchestrator, NOT at app startup: a DELETE+VACUUM can
    hold the write lock long enough to fail a container health check.
    Best-effort — a missing table (fresh DB) is skipped quietly.
    """
    def _delete(sql: str, params: tuple) -> int:
        try:
            return conn.execute(sql, params).rowcount or 0
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return 0          # fresh DB, nothing to prune
            raise

    try:
        cutoff = f"-{int(days)} days"
        deleted = _delete(
            "DELETE FROM usage_log WHERE created_at < DATE('now', ?)", (cutoff,))
        deleted += _delete(
            "DELETE FROM post_events WHERE created_at < DATE('now', ?)", (cutoff,))
        _delete("DELETE FROM browser_js WHERE day < DATE('now', ?)", (cutoff,))
        _delete("DELETE FROM browser_wave WHERE day < DATE('now', ?)", (cutoff,))
        _delete("DELETE FROM daily_counters WHERE day < DATE('now', ?)",
                (f"-{int(counter_days)} days",))
        conn.commit()
        if deleted > 1000:
            # SQLite keeps freed pages unless vacuumed; must run outside a
            # transaction, so commit above then VACUUM on its own.
            try:
                conn.execute("VACUUM")
                LOG.info("prune_logs: deleted %d rows, vacuumed", deleted)
            except Exception:
                LOG.warning("prune_logs: VACUUM skipped", exc_info=True)
    except Exception:
        LOG.exception("prune_logs failed")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----- Blog helpers ---------------------------------------------------------

import re as _re


def slugify(text: str) -> str:
    """Make a URL-safe slug from a title. Swedish å/ä/ö → a/a/o."""
    s = (text or "").strip().lower()
    for a, b in (("å", "a"), ("ä", "a"), ("ö", "o"), ("é", "e"), ("ü", "u")):
        s = s.replace(a, b)
    s = _re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:80] or "inlagg"


def safe_image_url(url: Optional[str]) -> Optional[str]:
    """Accept only plain https:// image URLs.

    The value ends up in an <img src>, so anything else (javascript:, data:,
    protocol-relative, http://) is rejected rather than sanitised — an agent
    with the admin key shouldn't be able to inject a scheme-based payload or
    mixed content. Returns None when unusable, so the post just has no image.
    """
    u = (url or "").strip()
    if not u:
        return None
    if not u.lower().startswith("https://"):
        LOG.info("rejected image_url (not https): %.80s", u)
        return None
    if any(c in u for c in ('"', "'", "<", ">", " ")):
        LOG.info("rejected image_url (unsafe characters): %.80s", u)
        return None
    return u[:2000]


def unique_slug(conn: sqlite3.Connection, base: str, exclude_id: int | None = None) -> str:
    """Return `base`, or base-2, base-3… if taken by another post."""
    slug = base
    n = 1
    while True:
        row = conn.execute("SELECT id FROM posts WHERE slug = ?", (slug,)).fetchone()
        if not row or (exclude_id is not None and row[0] == exclude_id):
            return slug
        n += 1
        slug = f"{base}-{n}"


def create_post(conn: sqlite3.Connection, p: dict) -> dict:
    """Insert a new blog post. Returns {id, slug}."""
    tags = p.get("tags")
    if tags is not None and not isinstance(tags, str):
        tags = json.dumps(tags, ensure_ascii=False)
    base = p.get("slug") or slugify(p.get("title", ""))
    slug = unique_slug(conn, slugify(base))
    cur = conn.execute(
        """
        INSERT INTO posts (slug, title, summary, body_md, tags, image_url,
                           author, status, published_at, updated_at)
        VALUES (:slug, :title, :summary, :body_md, :tags, :image_url, :author, :status,
                CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """,
        {
            "slug": slug,
            "title": p.get("title") or "(utan titel)",
            "summary": p.get("summary"),
            "body_md": p.get("body_md") or "",
            "tags": tags,
            "image_url": safe_image_url(p.get("image_url")),
            "author": p.get("author") or "Agentanbud AI",
            "status": p.get("status") or "published",
        },
    )
    conn.commit()
    return {"id": cur.lastrowid, "slug": slug}


def update_post(conn: sqlite3.Connection, slug: str, fields: dict) -> bool:
    """Update mutable fields of a post by slug. Returns True if a row changed."""
    row = conn.execute("SELECT id FROM posts WHERE slug = ?", (slug,)).fetchone()
    if not row:
        return False
    allowed = {"title", "summary", "body_md", "status"}
    sets, params = [], []
    for k in allowed:
        if k in fields and fields[k] is not None:
            sets.append(f"{k} = ?")
            params.append(fields[k])
    if "image_url" in fields:
        # "" clears the image; anything else must pass the https check
        sets.append("image_url = ?")
        params.append(safe_image_url(fields["image_url"]))
    if "tags" in fields and fields["tags"] is not None:
        tags = fields["tags"]
        sets.append("tags = ?")
        params.append(tags if isinstance(tags, str) else json.dumps(tags, ensure_ascii=False))
    if not sets:
        return False
    sets.append("updated_at = CURRENT_TIMESTAMP")
    params.append(row[0])
    conn.execute(f"UPDATE posts SET {', '.join(sets)} WHERE id = ?", params)
    conn.commit()
    return True


def record_post_event(conn: sqlite3.Connection, slug: str, kind: str) -> bool:
    """Log a privacy-preserving engagement event ('view' | 'read')."""
    if kind not in ("view", "read"):
        return False
    row = conn.execute("SELECT id FROM posts WHERE slug = ?", (slug,)).fetchone()
    if not row:
        return False
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn.execute(
        "INSERT INTO post_events (post_id, kind, day) VALUES (?, ?, ?)",
        (row[0], kind, day),
    )
    conn.commit()
    return True
