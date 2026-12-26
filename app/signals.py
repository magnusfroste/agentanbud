"""
Signals: what has changed for one buyer or one industry in the last 30 days.

A list of open tenders is the market today; the weekly pages (app/weekly.py)
are one week at a time. Signals are the events in between worth acting on:

- renewal  a framework we expected to be tendered again is out now, and who
           holds it (app/renewals.py)
- award    a contract was awarded, and who won the buyer's previous award in
           the same kind of purchase (main CPV category and a word of the
           title in common) half a year or more before
- pin      a prior information notice: a buyer says what is coming
- new      (industries) a buyer advertising in the industry for the first
           time in our data (awards from September 2023, notices from
           December 2025)

Computed from the tenders table: one slim pass over all rows, cached for
CACHE_TTL_S, so a page asks the cache and not the database.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from app import seo

WINDOW_DAYS = 30
PREV_GAP_DAYS = 180                    # "last time" is an earlier round, not a lot of this one
CACHE_TTL_S = 1800
PER_KIND = {"renewal": 3, "award": 5, "pin": 3, "new": 3}
SINCE_TEXT = "september 2023"          # the oldest award notice we hold

_cache: dict = {}
_building: set = set()
_lock = threading.Lock()


def _today() -> date:
    return datetime.now(timezone.utc).date()


def _codes(raw) -> list[str]:
    try:
        v = json.loads(raw or "[]")
    except ValueError:
        return []
    return [str(c) for c in v if c] if isinstance(v, list) else []


def _db(conn) -> str:
    try:
        return conn.execute("PRAGMA database_list").fetchone()[2] or str(id(conn))
    except Exception:
        return str(id(conn))


class _Index:
    """Every notice, slim, grouped by buyer (related.buyer_match_key)."""

    def __init__(self, conn):
        from app.related import buyer_match_key
        from mcp_shared import plausible_value
        self.by_buyer: dict = {}
        self.rows: list = []
        self.by_id: dict = {}
        self.first: dict = {}             # industry → each buyer's first notice in it
        for r in conn.execute(
                "SELECT id, source_system, title, authority, cpv_codes, substr(published_at, 1, 10) AS d, "
                "winner_name, value FROM tenders WHERE published_at IS NOT NULL AND published_at != ''"):
            name = seo._buyer(r["authority"])
            if not name:
                continue
            x = {"id": r["id"], "source": r["source_system"], "title": (r["title"] or "").strip(),
                 "buyer": name, "key": buyer_match_key(name), "codes": _codes(r["cpv_codes"]),
                 "d": r["d"], "winner_name": r["winner_name"],
                 "value": r["value"] if plausible_value(r["value"]) else None}
            self.rows.append(x)
            self.by_id[x["id"]] = x
            self.by_buyer.setdefault(x["key"], []).append(x)
        for v in self.by_buyer.values():
            v.sort(key=lambda x: x["d"])


def _index(conn) -> _Index:
    """The cached index. Once one exists a request never builds: an old one
    is served while a thread builds the next (0.6 s on the production data)."""
    key = _db(conn)
    with _lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
            return hit[1]
        if hit:
            if key not in _building and key.startswith("/"):
                _building.add(key)
                threading.Thread(target=_rebuild, args=(key,), daemon=True).start()
                return hit[1]
            if key in _building:
                return hit[1]
        idx = _Index(conn)
        _cache[key] = (time.monotonic(), idx)
        return idx


def _rebuild(path: str) -> None:
    from app.db import connect
    try:
        conn = connect(path)
        try:
            idx = _Index(conn)
        finally:
            conn.close()
        with _lock:
            _cache[path] = (time.monotonic(), idx)
    except Exception:                       # the old index stays; next request tries again
        import logging
        logging.getLogger(__name__).exception("signals index rebuild failed")
    finally:
        with _lock:
            _building.discard(path)


def reset() -> None:
    with _lock:
        _cache.clear()


# ---- Pieces ----

def _date_text(d: str) -> str:
    try:
        x = date.fromisoformat(d)
    except (TypeError, ValueError):
        return d or ""
    return f"{x.day} {seo._MONTHS[x.month - 1]}"


def _month_text(d: str) -> str:
    try:
        x = date.fromisoformat(d)
    except (TypeError, ValueError):
        return d or ""
    return f"{seo._MONTHS[x.month - 1]} {x.year}"


def _cls(codes) -> Optional[str]:
    """The CPV category of the main code: '90911200' → '90911'."""
    c = codes[0] if codes else ""
    return c[:5] if len(c) >= 5 else None


def _cls_label(cls: str) -> str:
    from app.related import cpv_label
    return cpv_label(cls + "000") or f"CPV {cls}"


def _winners(x: dict) -> list[str]:
    from app.weekly import _winners
    return _winners(x)


def _buyer_slug(conn, key: str) -> Optional[str]:
    from app import related
    snap = related._snapshot(conn, wait=False)
    if snap is None:
        return None
    k = getattr(snap, "by_match", {}).get(key)
    return (snap.buyers.get(k) or {}).get("slug") if k else None


def _display_buyer(name: str) -> str:
    from app.weekly import _display_buyer
    return _display_buyer(name)


def _award(idx: _Index, x: dict) -> Optional[dict]:
    winners = _winners(x)
    if not winners:
        return None
    from mcp_shared import canonical_supplier
    from app.renewals import _purchase_stems, same_purchase
    cls = _cls(x["codes"])
    stems = _purchase_stems(x["title"], x["buyer"])
    title = " ".join(x["title"].casefold().split())
    prev = None
    # The buyer's latest award at least PREV_GAP_DAYS earlier (a lot of the
    # same round or a republished correction is not "last time") with the
    # same main CPV category and a title that names the same purchase
    # (renewals.same_purchase, the rule for "out again"). The category alone
    # matched hydraulic hoses to a refuse truck and every Trafikverket job to
    # one unrelated tunnel; one word in common still matched three in four
    # (312 of 408, December 2026): "Städtjänster till Luleå tingsrätt" after
    # "Fönsterputs till Stockholms tingsrätt", a revision after a revision of
    # another kind. "Skolskjuts Landskrona 2027" after "Skolskjuts Landskrona
    # 2025-27" stays.
    before = (date.fromisoformat(x["d"]) - timedelta(days=PREV_GAP_DAYS)).isoformat()
    for p in reversed(idx.by_buyer.get(x["key"], []) if cls and stems else []):
        if p["d"] >= before or p["source"] != "ted_awards" or _cls(p["codes"]) != cls:
            continue
        if not same_purchase(stems, _purchase_stems(p["title"], p["buyer"])):
            continue
        if " ".join(p["title"].casefold().split()) == title:
            continue
        pw = _winners(p)
        if pw:
            prev = {"id": p["id"], "title": p["title"], "month_text": _month_text(p["d"]), "winners": pw[:3],
                    "more": max(0, len(pw) - 3), "category": _cls_label(cls)}
            break
    same = None
    if prev:
        now = {canonical_supplier(w) for w in winners}
        same = bool(now & {canonical_supplier(w) for w in prev["winners"]})
    from app.weekly import _kr
    return {"winners": winners[:3], "more": max(0, len(winners) - 3), "value": x["value"],
            "value_text": _kr(x["value"]) if x["value"] else None, "prev": prev, "same": same}


def _base(conn, x: dict, kind: str) -> dict:
    from mcp_shared import pretty_company
    return {"kind": kind, "id": x["id"], "title": x["title"] or "(utan titel)", "d": x["d"],
            "date_text": _date_text(x["d"]), "buyer": pretty_company(_display_buyer(x["buyer"])),
            "buyer_slug": _buyer_slug(conn, x["key"])}


def _pick(conn, idx: _Index, rows: list, since: str, *, sector=None, expected=(),
          days: int = WINDOW_DAYS, per_kind: Optional[dict] = None) -> dict:
    """The signals among rows (one buyer's, or one industry's)."""
    PER = per_kind or PER_KIND
    out = {k: [] for k in PER_KIND}
    totals = {k: 0 for k in PER_KIND}
    seen_titles: set = set()
    for x in sorted((r for r in rows if r["d"] >= since), key=lambda r: (r["d"], r["id"]), reverse=True):
        if x["source"] == "ted_awards":
            t = (x["key"], " ".join(x["title"].casefold().split()))
            if t in seen_titles:
                continue                       # a republished award, once
            seen_titles.add(t)
            a = _award(idx, x)
            if a is None:
                continue
            totals["award"] += 1
            if len(out["award"]) < PER["award"]:
                out["award"].append({**_base(conn, x, "award"), **a})
        elif x["source"] == "ted_pin":
            totals["pin"] += 1
            if len(out["pin"]) < PER["pin"]:
                out["pin"].append(_base(conn, x, "pin"))
    if sector is not None:
        from app.weekly import in_sector
        first = idx.first.get(sector.slug)
        if first is None:
            first = {}
            for r in idx.rows:
                if r["source"] != "ted_pin" and in_sector(r["codes"], sector):
                    if r["key"] not in first or (r["d"], r["id"]) < (first[r["key"]]["d"], first[r["key"]]["id"]):
                        first[r["key"]] = r
            idx.first[sector.slug] = first
        # The first notice in the industry, if it is recent and the industry
        # is its main code: a cleaning firm's one plumbing code is no news.
        new = [r for r in first.values() if r["d"] >= since and r["source"] != "ted_awards"
               and r["codes"] and in_sector(r["codes"][:1], sector)]
        new.sort(key=lambda r: (r["d"], r["id"]), reverse=True)
        totals["new"] = len(new)
        out["new"] = [_base(conn, r, "new") for r in new[:PER["new"]]]
    for e in expected:
        if e.get("open_id"):
            totals["renewal"] += 1
            if len(out["renewal"]) < PER["renewal"]:
                x = idx.by_id.get(e["open_id"])
                out["renewal"].append({
                    "kind": "renewal", "id": e["open_id"], "title": e.get("open_title") or e["title"],
                    "d": x["d"] if x else "", "date_text": _date_text(x["d"]) if x else "",
                    "buyer": e["buyer"], "buyer_slug": e.get("buyer_slug"),
                    "prev_title": e["title"], "prev_text": e.get("published_text"),
                    "incumbents": e.get("incumbents") or [], "suppliers": e.get("suppliers") or 0})
    return {"lists": out, "totals": totals, "days": days, "since": since, "summary": _summary(totals),
            "count": sum(len(v) for v in out.values()), "since_text": SINCE_TEXT}


def _summary(totals: dict) -> str:
    from app.weekly import _n
    parts = []
    if totals["renewal"]:
        parts.append(_n(totals["renewal"], "väntat avtal ute igen", "väntade avtal ute igen"))
    if totals["award"]:
        parts.append(_n(totals["award"], "tilldelning", "tilldelningar"))
    if totals["pin"]:
        parts.append(_n(totals["pin"], "förhandsannons", "förhandsannonser"))
    if totals["new"]:
        parts.append(_n(totals["new"], "ny köpare", "nya köpare"))
    if not parts:
        return ""
    return (", ".join(parts[:-1]) + " och " + parts[-1] if len(parts) > 1 else parts[0]) + "."


# ---- Pages ----

def _since(today: Optional[date], days: int) -> str:
    return ((today or _today()) - timedelta(days=days)).isoformat()


def for_buyer(conn, name: str, expected=(), today: Optional[date] = None,
              days: int = WINDOW_DAYS, per_kind: Optional[dict] = None, within=None) -> dict:
    """within: an industry (as for_sector) to keep the buyer's signals to."""
    from app.related import buyer_match_key
    from app.weekly import in_sector
    idx = _index(conn)
    since = _since(today, days)
    rows = idx.by_buyer.get(buyer_match_key(seo._buyer(name)))
    found = rows is not None
    rows = rows or []
    if within is not None:
        rows = [r for r in rows if in_sector(r["codes"], within)]
    return {**_pick(conn, idx, rows, since, expected=expected, days=days, per_kind=per_kind), "found": found}


def for_sector(conn, hub, expected=(), today: Optional[date] = None,
               days: int = WINDOW_DAYS, per_kind: Optional[dict] = None) -> dict:
    """hub: an industry from app/hubs, or anything with .slug and .match
    (CPV prefixes; ("",) is every notice)."""
    from app.weekly import in_sector
    idx = _index(conn)
    since = _since(today, days)
    rows = [r for r in idx.rows if r["d"] >= since and in_sector(r["codes"], hub)]
    return _pick(conn, idx, rows, since, sector=hub, expected=expected, days=days, per_kind=per_kind)
