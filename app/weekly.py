"""
Veckan i branschen: what happened in one industry in one week.

A list of open tenders shows the market today. This shows what changed:
new notices and how many compared with the weeks before, the largest, the
most active buyers, the contracts awarded and to whom, and the prior
information notices that say what is coming. Every week gets a page with a
fixed address (/veckan/2026-v51/stad) that never changes once the week is
over, so the archive grows by itself and is the history nobody else keeps.

Computed from the tenders table, not stored: a past week is the notices
published in it, which do not change, so a finished week reads the same
every time and is cached. The week runs Monday to Sunday (ISO weeks,
Swedish custom), by publication date.

From ARCHIVE_START every source is complete (Mercell since late June 2026,
by September every week; TED since December 2025); earlier weeks would
undercount and are not offered.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from app import hubs, seo

ARCHIVE_START = date(2026, 8, 31)   # Monday of week 36, 2026
NEW_SOURCES = ("mercell", "ted", "kommersannons", "lov")
TREND_WEEKS = 8                      # the average a week is compared with
LIST_LIMIT = 30
MIN_FOR_SITEMAP = 3                  # a sector-week with fewer new notices is thin

_WEEK_RE = re.compile(r"(\d{4})-v(\d{1,2})")
_cache: dict = {}
_cache_lock = threading.Lock()


# ---- Weeks ----

def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


def today_utc() -> date:
    return datetime.now(timezone.utc).date()


def slug(monday: date) -> str:
    y, w, _ = monday.isocalendar()
    return f"{y}-v{w:02d}"


def parse(s: str) -> Optional[date]:
    """'2026-v51' → that Monday; None for anything else."""
    m = _WEEK_RE.fullmatch(s or "")
    if not m:
        return None
    try:
        return date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
    except ValueError:
        return None


def latest_complete(today: Optional[date] = None) -> date:
    return monday_of(today or today_utc()) - timedelta(days=7)


def available(monday: date, today: Optional[date] = None) -> bool:
    """A week we have a page for: in the archive and begun."""
    return ARCHIVE_START <= monday <= monday_of(today or today_utc())


def weeks(today: Optional[date] = None) -> list[date]:
    """Finished weeks in the archive, newest first."""
    out, m = [], latest_complete(today)
    while m >= ARCHIVE_START:
        out.append(m)
        m -= timedelta(days=7)
    return out


def label(monday: date) -> str:
    """'vecka 51, 14–20 december 2026'."""
    sun = monday + timedelta(days=6)
    m = seo._MONTHS
    if monday.month == sun.month:
        span = f"{monday.day}–{sun.day} {m[sun.month - 1]} {sun.year}"
    elif monday.year == sun.year:
        span = f"{monday.day} {m[monday.month - 1]}–{sun.day} {m[sun.month - 1]} {sun.year}"
    else:
        span = f"{monday.day} {m[monday.month - 1]} {monday.year}–{sun.day} {m[sun.month - 1]} {sun.year}"
    return f"vecka {monday.isocalendar()[1]}, {span}"


# ---- Data ----

def _codes(raw) -> list[str]:
    try:
        v = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except ValueError:
        return []
    return [str(c) for c in v if c] if isinstance(v, list) else []


def in_sector(codes: list[str], hub) -> bool:
    return any(c.startswith(p) for c in codes for p in hub.match)


def _key(r: dict) -> tuple:
    """One procurement announced on two sources (Mercell and TED) is one."""
    title = " ".join((r["title"] or "").casefold().split())
    from app import related
    return title, related.buyer_match_key(seo._buyer(r["authority"]))


def _week_rows(conn, start: date, end: date) -> list[dict]:
    """Everything published in [start, end), with the fields the pages use."""
    rows = conn.execute(
        "SELECT id, source_system, title, authority, cpv_codes, deadline, published_at, value, "
        "winner_name, region FROM tenders WHERE substr(published_at, 1, 10) >= ? "
        "AND substr(published_at, 1, 10) < ? ORDER BY published_at, id",
        (start.isoformat(), end.isoformat())).fetchall()
    from mcp_shared import plausible_value
    out = []
    for r in rows:
        d = dict(r)
        d["codes"] = _codes(d.pop("cpv_codes"))
        if not plausible_value(d["value"]):
            d["value"] = None       # placeholders would top "the largest"
        out.append(d)
    return out


def _db(conn) -> str:
    """Which database: the cache must not mix two (tests open several)."""
    try:
        return conn.execute("PRAGMA database_list").fetchone()[2] or ""
    except Exception:
        return ""


ONGOING_TTL_S = 600                  # the week in progress is read again after this


def _rows(conn, monday: date, today: Optional[date] = None) -> list[dict]:
    """One week's rows; a finished week is read once and kept, the week in
    progress for ten minutes (new notices arrive with the morning sync)."""
    import time
    finished = monday < monday_of(today or today_utc())
    key = ("rows", _db(conn), monday)
    with _cache_lock:
        hit = _cache.get(key)
    if hit is not None and (finished or time.monotonic() - hit[0] < ONGOING_TTL_S):
        return hit[1]
    rows = _week_rows(conn, monday, monday + timedelta(days=7))
    with _cache_lock:
        if len(_cache) > 400:
            _cache.clear()
        _cache[key] = (time.monotonic(), rows)
    return rows


def _new(rows: list[dict], hub=None) -> list[dict]:
    """New calls for bids, the same procurement on two sources once."""
    seen: dict = {}
    out: list = []
    for r in rows:
        if r["source_system"] not in NEW_SOURCES:
            continue
        if hub is not None and not in_sector(r["codes"], hub):
            continue
        k = _key(r)
        if k[0] and k in seen:
            # Keep the first, but take a value the other source has.
            first = seen[k]
            if first["value"] is None and r["value"] is not None:
                out[out.index(first)] = seen[k] = {**first, "value": r["value"]}
            continue
        seen[k] = r
        out.append(r)
    return out


def _of(rows: list[dict], source: str, hub=None) -> list[dict]:
    return [r for r in rows if r["source_system"] == source
            and (hub is None or in_sector(r["codes"], hub))]


def _winners(r: dict) -> list[str]:
    """Each winner once, spellings of one company merged (mcp_shared)."""
    from mcp_shared import canonical_supplier, pretty_company
    try:
        names = json.loads(r["winner_name"] or "[]")
    except ValueError:
        names = []
    if not isinstance(names, list):
        return []
    out: dict = {}
    for n in names:
        if n and canonical_supplier(n) not in out:
            out[canonical_supplier(n)] = pretty_company(n)
    return list(out.values())


def _display_buyer(authority) -> str:
    """'Trafikverket Myndighet, BORLÄNGE' → 'Trafikverket'."""
    return re.sub(r"(\S)\s+[Mm]yndighet$", r"\1", seo._buyer(authority)) or authority or "—"


def _item(r: dict) -> dict:
    return {"id": r["id"], "title": r["title"] or "(utan titel)",
            "buyer": _display_buyer(r["authority"]),
            "value": r["value"], "deadline_text": seo._swedish_date(r["deadline"]),
            "published_text": seo._swedish_date((r["published_at"] or "")[:10]),
            "source": r["source_system"], "winners": _winners(r) if r["winner_name"] else []}


def _by_value(items: list[dict]) -> list[dict]:
    """Largest first; those without a value after, in publication order."""
    return sorted(items, key=lambda r: (r["value"] is None, -(r["value"] or 0)))


def _top_buyers(rows: list[dict], n: int = 5, conn=None) -> list[dict]:
    """Most notices that week. One buyer written two ways ("Trafikverket
    Myndighet" on TED, "Trafikverket" on Mercell) is one; linked to its
    buyer page when the page exists."""
    from app import related
    counts: dict = {}
    names: dict = {}
    for r in rows:
        b = seo._buyer(r["authority"])
        if not b:
            continue
        k = related.buyer_match_key(b)
        counts[k] = counts.get(k, 0) + 1
        names.setdefault(k, _display_buyer(b))
    snap = related._snapshot(conn, wait=False) if conn is not None else None
    by_match = getattr(snap, "by_match", {}) if snap is not None else {}
    buyers = getattr(snap, "buyers", {}) if snap is not None else {}
    out = []
    for k, c in sorted(counts.items(), key=lambda kv: (-kv[1], names[kv[0]]))[:n]:
        b = buyers.get(by_match.get(k)) if by_match.get(k) else None
        out.append({"name": names[k], "n": c, "slug": (b or {}).get("slug")})
    return out


def _top_winners(awards: list[dict], n: int = 5) -> list[dict]:
    from mcp_shared import canonical_supplier
    counts: dict = {}
    names: dict = {}
    for r in awards:
        for w in _winners(r):
            k = canonical_supplier(w)
            counts[k] = counts.get(k, 0) + 1
            names.setdefault(k, w)
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], names[kv[0]]))
    return [{"name": names[k], "n": c} for k, c in ranked[:n]]


def _trend(conn, hub, monday: date, today: Optional[date]) -> dict:
    """New notices the week before, and on average over the weeks before
    it (only weeks in the archive count)."""
    counts = []
    for i in range(1, TREND_WEEKS + 1):
        m = monday - timedelta(days=7 * i)
        if m < ARCHIVE_START:
            break
        counts.append(len(_new(_rows(conn, m, today), hub)))
    prev = counts[0] if counts else None
    avg = round(sum(counts) / len(counts), 1) if counts else None
    return {"prev": prev, "avg": avg, "weeks": len(counts)}


def report(conn, hub, monday: date, today: Optional[date] = None) -> dict:
    """One industry, one week: everything the page shows. A finished week's
    is worked out once (the RSS for all industries asks for 48 at a time)."""
    today = today or today_utc()
    finished = monday < monday_of(today)
    key = ("report", _db(conn), monday, hub.slug, monday_of(today))
    if finished:
        with _cache_lock:
            hit = _cache.get(key)
        if hit is not None:
            return {**hit[1]}
    r = _report(conn, hub, monday, today)
    if finished:
        with _cache_lock:
            _cache[key] = (0, r)
    return {**r}


def _report(conn, hub, monday: date, today: date) -> dict:
    rows = _rows(conn, monday, today)
    new = _new(rows, hub)
    awards = _of(rows, "ted_awards", hub)
    pins = _of(rows, "ted_pin", hub)
    values = [r["value"] for r in new if r["value"]]
    award_values = [r["value"] for r in awards if r["value"]]
    return {
        "hub": hub, "monday": monday, "week": slug(monday), "label": label(monday),
        "ongoing": monday == monday_of(today),
        "n_new": len(new), "trend": _trend(conn, hub, monday, today),
        "value_sum": sum(values), "value_n": len(values),
        "new": [_item(r) for r in _by_value(new)[:LIST_LIMIT]],
        "buyers": _top_buyers(new, conn=conn),
        "n_awards": len(awards), "award_value_sum": sum(award_values),
        "awards": [_item(r) for r in _by_value(awards)[:LIST_LIMIT]],
        "winners": _top_winners(awards),
        "pins": [_item(r) for r in pins[:LIST_LIMIT]], "n_pins": len(pins),
        "prev_week": slug(monday - timedelta(days=7)) if monday - timedelta(days=7) >= ARCHIVE_START else None,
        "next_week": slug(monday + timedelta(days=7)) if monday + timedelta(days=7) <= monday_of(today) else None,
    }


def overview(conn, monday: date, today: Optional[date] = None) -> list[dict]:
    """Every industry that week, most new notices first."""
    today = today or today_utc()
    rows = _rows(conn, monday, today)
    prev_m = monday - timedelta(days=7)
    prev_rows = _rows(conn, prev_m, today) if prev_m >= ARCHIVE_START else None
    out = []
    for hub in hubs.SECTORS:
        new = _new(rows, hub)
        top = _by_value(new)[:1]
        out.append({"hub": hub, "n_new": len(new),
                    "prev": len(_new(prev_rows, hub)) if prev_rows is not None else None,
                    "n_awards": len(_of(rows, "ted_awards", hub)),
                    "top": _item(top[0]) if top else None})
    out.sort(key=lambda x: (-x["n_new"], x["hub"].name))
    return out


def totals(conn, monday: date, today: Optional[date] = None) -> dict:
    rows = _rows(conn, monday, today)
    return {"n_new": len(_new(rows)), "n_awards": len(_of(rows, "ted_awards")),
            "n_pins": len(_of(rows, "ted_pin"))}


# ---- Words ----

def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _kr(v: float) -> str:
    if v >= 1e9:
        return f"{v / 1e9:.1f}".replace(".", ",") + " miljarder kronor"
    if v >= 1e6:
        return f"{v / 1e6:.0f} miljoner kronor"
    return f"{v:,.0f}".replace(",", " ") + " kronor"


def change_text(n: int, prev: Optional[int]) -> str:
    if prev is None:
        return ""
    d = n - prev
    if d == 0:
        return "lika många som veckan innan"
    return f"{abs(d)} {'fler' if d > 0 else 'färre'} än veckan innan"


def text(r: dict) -> str:
    """The paragraph on top, which is also the page description: facts only."""
    hub = r["hub"]
    week = r["label"].split(",")[0]
    n_text = _n(r["n_new"], "ny upphandling", "nya upphandlingar")
    if not r["n_new"] and not r["n_awards"]:
        return (f"Hittills under {week} har inga nya upphandlingar publicerats {hub.phrase}." if r["ongoing"]
                else f"{week.capitalize()} publicerades inga nya upphandlingar {hub.phrase}.")
    if r["ongoing"]:
        parts = [f"Hittills under {week} har {n_text} publicerats {hub.phrase}"]
    else:
        parts = [f"{week.capitalize()} publicerades {n_text} {hub.phrase}"]
    ch = change_text(r["n_new"], r["trend"]["prev"]) if not r["ongoing"] else ""
    parts[0] += f", {ch}." if ch else "."
    t = r["trend"]
    if not r["ongoing"] and t["avg"] is not None and t["weeks"] >= 4:
        parts.append(f"Snittet de {t['weeks']} veckorna före var {round(t['avg'])}.")
    if r["new"] and r["new"][0]["value"]:
        top = r["new"][0]
        parts.append(f"Störst: {top['title']} från {top['buyer']}, uppskattat värde {_kr(top['value'])}.")
    if r["buyers"] and r["buyers"][0]["n"] > 1:
        parts.append("Flest annonser: " + ", ".join(f"{b['name']} ({b['n']})"
                                                     for b in r["buyers"][:3] if b["n"] > 1) + ".")
    if r["n_awards"]:
        s = f"{_n(r['n_awards'], 'avtal', 'avtal')} tilldelades"
        if r["winners"] and r["winners"][0]["n"] > 1:
            s += ", oftast till " + ", ".join(f"{w['name']} ({w['n']})" for w in r["winners"][:3] if w["n"] > 1)
        elif r["winners"] and r["n_awards"] <= 2:
            names = [w["name"] for w in r["winners"][:4]]
            s += " till " + (names[0] if len(names) == 1 else ", ".join(names[:-1]) + " och " + names[-1])
        parts.append(s + ".")
    if r["n_pins"]:
        parts.append(f"{_n(r['n_pins'], 'förhandsannons', 'förhandsannonser')} berättar vad som kommer.")
    return " ".join(parts)


def sitemap_paths(conn, today: Optional[date] = None) -> list[str]:
    """Finished weeks: the overview, and each industry with enough in it."""
    out = []
    for m in weeks(today):
        out.append(f"/veckan/{slug(m)}")
        rows = _rows(conn, m, today)
        for hub in hubs.SECTORS:
            if len(_new(rows, hub)) >= MIN_FOR_SITEMAP:
                out.append(f"/veckan/{slug(m)}/{hub.slug}")
    return out
