"""
TED EU Contract Award Notices (CAN) — "who won what".

Uses the same TED v3 Search API as ted.py, but filters to the Contract
Award Notice types (can-standard, can-social).

These notices answer a different question than open tenders: instead of
"what can I bid on?", they answer "who won the last contract, and at what
price?" — market intelligence for small businesses.

Winner fields (winner-name, winner-country, result-value-lot) come back
populated in the search index for these types: verified ~86% of SWE awards
carry a winner-name and ~82% a decision date.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Iterator, Optional

import httpx

from app.db import connect, init_db, log_sync, upsert_tender

LOG = logging.getLogger(__name__)

API_URL = "https://api.ted.europa.eu/v3/notices/search"
DEFAULT_USER_AGENT = "agentanbud/0.1"
DEFAULT_LOOKBACK_DAYS = 90  # awards are published after the decision; give wider window
DEFAULT_LIMIT = 100
MAX_PAGES = 100

# eForms notice-type values for Contract Award Notices. The old code
# filtered on notice-subtype = "16".."19", which the TED expert-search
# silently treats as cn-standard (open tenders) — so this source used to be
# 100% duplicates of `ted` with zero winner data. notice-type is the correct
# field. can-standard = standard/sectoral awards, can-social = social/other
# services. (can-desg design-contest results exist but are ~0 for SE.)
CAN_NOTICE_TYPES = ["can-standard", "can-social"]

# Fields we want from award notices (all verified working against the API)
TED_AWARD_FIELDS = [
    "buyer-city",
    "publication-number",
    "publication-date",
    "notice-title",
    "buyer-name",
    "organisation-country-buyer",
    "classification-cpv",
    "deadline-receipt-tender-date-lot",
    "winner-name",
    "winner-country",
    "winner-identifier",
    "result-value-lot",
    "result-value-cur-lot",
    "winner-decision-date",
    "procedure-type",
    "cvd-contract-type-lot",
    "place-of-performance-country-proc",
    "title-proc",
    # How long the contract runs (eForms), for app/renewals.py: an end date,
    # or a start (or signing) date and a duration, and how often and how long
    # it may be renewed ("Förlängning är 12 månader"). About two in three
    # Swedish award notices carry an end date or a duration (August 2026).
    "contract-duration-start-date-lot",
    "contract-duration-end-date-lot",
    "duration-period-value-lot",
    "duration-period-unit-lot",
    "contract-conclusion-date",
    "renewal-maximum-lot",
    "renewal-description-lot",
    # Whether it is a framework agreement, and works, services or supplies:
    # a building contract that ends is not bought again; a framework is.
    "framework-agreement-lot",
    "contract-nature-main-proc",
]

# Award notices in eForms, the only ones notice-type finds, go back to the
# autumn of 2023 (256 Swedish ones that year, 8,666 in 2024). Each run also
# fetches one window further back than the lookback, until this date, so
# the contracts' end dates go back as far as TED has them.
BACKFILL_FLOOR = "20230901"
BACKFILL_WINDOW_DAYS = 90


def _user_agent() -> str:
    return os.environ.get("USER_AGENT", DEFAULT_USER_AGENT)


def _extract_swedish(field_val) -> str:
    if isinstance(field_val, dict):
        return _extract_swedish(field_val.get("swe") or field_val.get("eng") or next(iter(field_val.values()), ""))
    if isinstance(field_val, list):
        return _extract_swedish(field_val[0]) if field_val else ""
    return str(field_val or "")


def _extract_list(field_val) -> list:
    """Extract a deduped list of strings from TED's multi-format fields."""
    if not field_val:
        return []
    if isinstance(field_val, dict):
        # {"swe": [...]} repeats a winner once per lot: one framework with 81
        # lots named Norrlands Brandservice 81 times (Dec 2026), and every
        # count of wins credited it 81 times for one contract.
        for lang in ("swe", "eng"):
            vals = field_val.get(lang)
            if vals:
                vals = [vals] if isinstance(vals, str) else vals
                return list(dict.fromkeys(str(v).strip() for v in vals if v and str(v).strip()))
        return []
    if isinstance(field_val, list):
        seen, result = set(), []
        for item in field_val:
            s = _extract_swedish(item)
            if s and s not in seen:
                seen.add(s)
                result.append(s)
        return result
    return [str(field_val)]


def _extract_value(rec: dict) -> Optional[float]:
    v = rec.get("result-value-lot")
    if isinstance(v, list):
        v = v[0] if v else None
    if v is None:
        return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


def _extract_deadline(val) -> Optional[str]:
    if isinstance(val, list):
        return val[0] if val else None
    return val



def _extract_city(rec: dict) -> Optional[str]:
    """Buyer's registered city, title-cased.

    TED returns it as a list, sometimes as a language dict, and with
    inconsistent casing — STOCKHOLM and Stockholm are the same place and must
    not become two rows in any per-city aggregate. Title-casing normalises
    that without touching the characters themselves.

    This is where the *buyer* sits, which is not where the work happens: a
    national agency procures nationwide from one head office, so Trafikverket
    makes Borlänge look like Sweden's third-largest procurement town. Anything
    built on this field has to say whose location it is showing.
    """
    val = rec.get("buyer-city")
    # TED nests these arbitrarily: a city comes back as {"mul": ["GÄLLIVARE"]},
    # a dict whose value is a list. Unwrapping list-then-dict once left the
    # inner list in place and silently produced None for every notice, so keep
    # unwrapping until a string falls out.
    for _ in range(6):
        if isinstance(val, list):
            val = val[0] if val else None
        elif isinstance(val, dict):
            val = val.get("swe") or val.get("eng") or next(iter(val.values()), None)
        else:
            break
    if not isinstance(val, str) or not val.strip():
        return None
    return val.strip().title()


def _map_record(rec: dict) -> dict:
    """Translate one TED Award notice to a tenders row."""
    pub_no = str(rec.get("publication-number", ""))
    title = _extract_swedish(rec.get("notice-title") or rec.get("title-proc"))
    if " – " in title:
        parts = title.split(" – ", 2)
        if len(parts) >= 3:
            title = parts[-1]

    winner = _extract_list(rec.get("winner-name"))
    winner_str = ", ".join(winner[:3]) if winner else ""

    desc_parts = []
    if winner_str:
        desc_parts.append(f"Tilldelat till: {winner_str}")
    winner_country = _extract_list(rec.get("winner-country"))
    if winner_country:
        desc_parts.append(f"Vinnarland: {', '.join(winner_country[:2])}")
    decision = _extract_deadline(rec.get("winner-decision-date"))
    if decision:
        desc_parts.append(f"Beslutsdatum: {decision}")
    description = " | ".join(desc_parts)

    return {
        "source_system": "ted_awards",
        "source_id": pub_no,
        "tender_url": f"https://ted.europa.eu/en/notice/-/detail/{pub_no}",
        "title": title.strip(),
        "authority": _extract_swedish(rec.get("buyer-name")).strip(),
        "cpv_codes": json.dumps(_extract_list(rec.get("classification-cpv")), ensure_ascii=False),
        "deadline": _extract_deadline(rec.get("deadline-receipt-tender-date-lot")),
        "published_at": rec.get("publication-date"),
        "description": description,
        "value": _extract_value(rec),
        "procedure": rec.get("procedure-type"),
        "contract_type": _extract_swedish(rec.get("cvd-contract-type-lot")),
        "document_type": "Contract Award Notice",
        "buyer_city": _extract_city(rec),
        "region": "Sverige",
        "winner_name": winner,  # deduped list; upsert serialises to JSON
        "raw_json": json.dumps(rec, ensure_ascii=False),
    }


def _build_type_query() -> str:
    """Build OR clause for CAN notice types."""
    parts = [f'notice-type = "{t}"' for t in CAN_NOTICE_TYPES]
    return "(" + " OR ".join(parts) + ")"


def _fetch_page(query: str, fields: list, limit: int, page: int) -> dict:
    body = {
        "query": query,
        "fields": fields,
        "limit": limit,
        "page": page,
    }
    ua = _user_agent()
    for attempt in range(3):
        r = httpx.post(API_URL, json=body,
                       headers={"User-Agent": ua, "Accept": "application/json"},
                       timeout=30)
        if r.status_code == 429:
            retry_after = int(r.headers.get("Retry-After", "30"))
            LOG.warning("ted_awards 429, sleeping %ds", retry_after)
            time.sleep(retry_after)
            continue
        r.raise_for_status()
        return r.json()
    raise Exception("TED rate-limited after 3 retries")


def walk_notices(
    *,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    limit: int = DEFAULT_LIMIT,
    max_pages: int = MAX_PAGES,
    since: Optional[str] = None,
    until: Optional[str] = None,
) -> Iterator[dict]:
    """Award notices published from `since` (YYYYMMDD; default: lookback_days
    ago) up to and including `until`, if given."""
    cutoff = since or (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y%m%d")
    query = f"buyer-country = SWE AND publication-date >= {cutoff} AND {_build_type_query()}"
    if until:
        query += f" AND publication-date <= {until}"

    for page in range(1, max_pages + 1):
        try:
            data = _fetch_page(query, TED_AWARD_FIELDS, limit, page)
        except Exception as exc:
            LOG.warning("ted_awards page %d fetch failed: %s", page, exc)
            return
        notices = data.get("notices", [])
        if not notices:
            LOG.info("ted_awards page %d empty, stopping", page)
            return
        for rec in notices:
            yield rec
        total = data.get("totalNoticeCount", 0)
        if page * limit >= total:
            LOG.info("ted_awards reached total %d at page %d", total, page)
            return
        time.sleep(0.3)


def _store(conn, records) -> int:
    written = 0
    for rec in records:
        try:
            upsert_tender(conn, _map_record(rec))
            written += 1
            conn.commit()
        except Exception as exc:
            LOG.warning("ted_awards record %r failed: %s", rec.get("publication-number"), exc)
    return written


def _backfill(conn, lookback_days: int) -> str:
    """One window further back than the oldest fetched, until BACKFILL_FLOOR.
    The window's start is stored once it has been fetched, so a failed run
    tries the same window again."""
    row = conn.execute("SELECT value FROM source_state WHERE source = 'ted_awards_backfill'").fetchone()
    oldest = row[0] if row else (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y%m%d")
    if oldest <= BACKFILL_FLOOR:
        return "historik klar"
    end = datetime.strptime(oldest, "%Y%m%d") - timedelta(days=1)
    start = max(end - timedelta(days=BACKFILL_WINDOW_DAYS - 1), datetime.strptime(BACKFILL_FLOOR, "%Y%m%d"))
    since, until = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    n = _store(conn, walk_notices(since=since, until=until))
    conn.execute("INSERT INTO source_state (source, value, updated_at) VALUES ('ted_awards_backfill', ?, "
                 "CURRENT_TIMESTAMP) ON CONFLICT(source) DO UPDATE SET value = excluded.value, "
                 "updated_at = excluded.updated_at", (since,))
    conn.commit()
    return f"historik {since}–{until}: {n}"


def run(db_path: str, lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> int:
    init_db(db_path)
    conn = connect(db_path)
    written = 0
    try:
        written = _store(conn, walk_notices(lookback_days=lookback_days))
        conn.commit()
        try:
            history = _backfill(conn, lookback_days)
        except Exception as exc:          # the history can wait a day; the latest cannot
            LOG.warning("ted_awards backfill failed: %s", exc)
            history = f"historik misslyckades: {exc}"
        log_sync(conn, source="ted_awards", status="ok", count=written,
                 message=f"lookback {lookback_days}d, types {CAN_NOTICE_TYPES}; {history}")
        LOG.info("ted_awards: wrote/updated %d award notices (lookback %dd)", written, lookback_days)
        return written
    except Exception as exc:
        conn.rollback()
        log_sync(conn, source="ted_awards", status="error", count=written, message=str(exc))
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    run(os.environ.get("DB_PATH", "/data/application.db"))
