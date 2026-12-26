"""
Browsers that run JavaScript, and programs that only say they are browsers.

A pageview is counted as a person when the user agent does not name a bot
(main._looks_like_bot). In November 2026 that was not enough: a crawler that
sends an ordinary browser user agent from a new address for every page read
about a thousand pages a day, one page per "visitor", and was counted as a
thousand people (on 15 November 3,703 of them).

What such a program does not do is run the page's JavaScript. Every page
(web/templates/base.html) sends one empty POST to /api/seen once it has been
visible for two seconds or the visitor scrolls, clicks or types (a crawler
that does run scripts loads the page and moves on: in December 2026 one
still counted as about a thousand one-page visitors a day); that marks the visitor id (app/visitors.py: a hash of the day's salt,
the address and the user agent) as a browser that runs scripts, for that day.

Once a minute (app/ops.py) reclassify() looks at the human pageviews older
than GRACE_S: a view whose visitor never ran the script that day becomes a
crawler view, counted the way crawler views always are (daily_counters
bot_view and bot_view:<page type>, plus nojs_view so the figure is not
hidden), and its row is removed. Views from before the first mark are left
as they were, so nothing logged before this existed is reclassified.

A crawler that does run the script, but runs it from a new address for
every page, is caught by its rate instead (waves(): 3,083 "people" in 90
minutes on 24 December 2026, against about 500 on a whole Christmas day).

What this misses, both ways: a person with JavaScript turned off is counted
as a crawler, and a crawler that drives a real browser is counted as a
person. The first is rare; the second costs a crawler far more per page.

Nothing new is stored about anyone: browser_js holds the same daily visitor
id usage_log already holds, and is pruned with it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

LOG = logging.getLogger(__name__)

GRACE_S = 900          # a view's script gets this long to report back
LOOKBACK_DAYS = 2      # only recent views are looked at again
KEEP_TYPES = ("flode",)  # pages without a script: RSS and calendar feeds


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def mark(conn, v: Optional[str], now: Optional[datetime] = None) -> None:
    """This visitor id ran the page script today."""
    if not v:
        return
    now = now or datetime.now(timezone.utc)
    conn.execute("INSERT OR IGNORE INTO browser_js (day, v, first_at) VALUES (?, ?, ?)",
                 (now.strftime("%Y-%m-%d"), v, _ts(now)))
    conn.commit()


def reclassify(conn, now: Optional[datetime] = None, ranges: Optional[list] = None,
               counter: str = "nojs_view") -> int:
    """Turn human pageviews whose visitor never ran the page script into
    crawler views. Returns how many. ranges: (start, end) times to look in
    instead of the last LOOKBACK_DAYS; counter: what to call them."""
    from app.insights import page_type
    # The first report ever, including those since moved out as a wave.
    start = min((r[0] for r in conn.execute(
        "SELECT MIN(first_at) FROM browser_js UNION ALL SELECT MIN(first_at) FROM browser_wave") if r[0]),
        default=None)
    if not start:
        return 0                                  # no browser has reported yet
    now = now or datetime.now(timezone.utc)
    settled = _ts(now - timedelta(seconds=GRACE_S))
    rows, merged = [], []
    for lo, hi in sorted(ranges or [(_ts(now - timedelta(days=LOOKBACK_DAYS)), settled)]):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(hi, merged[-1][1]))     # overlapping: one range
        else:
            merged.append((lo, hi))
    for lo, hi in merged:
        rows += conn.execute(
            "SELECT id, DATE(created_at) AS day, query FROM usage_log "
            "WHERE action = 'view' AND channel = 'browser' AND created_at >= ? AND created_at < ? "
            "AND json_extract(meta, '$.bot') = 0 AND json_extract(meta, '$.v') IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM browser_js j WHERE j.day = DATE(usage_log.created_at) "
            "AND j.v = json_extract(usage_log.meta, '$.v'))",
            (max(start, lo), min(hi, settled))).fetchall()
    # A feed is read by a feed reader, which runs no script and is not a
    # crawler pretending: feeds keep their own count.
    rows = [r for r in rows if page_type(r["query"]) not in KEEP_TYPES]
    if not rows:
        return 0
    # Counters and deletes in one transaction: a crash between the two must
    # not leave a view both counted as a crawler and still in the log.
    conn.executemany(
        "INSERT INTO daily_counters (day, kind, n) VALUES (?, ?, 1) "
        "ON CONFLICT(day, kind) DO UPDATE SET n = n + 1",
        [(r["day"], k) for r in rows for k in ("bot_view", f"bot_view:{page_type(r['query'])}", counter)])
    conn.executemany("DELETE FROM usage_log WHERE id = ?", [(r["id"],) for r in rows])
    conn.commit()
    return len(rows)


# --- Waves -------------------------------------------------------------------
# A person arrives now and then: on an ordinary day in December 2026 at most
# 10-20 new visitors in any ten minutes (38 on the busiest, 16 December). A
# crawler that runs the script from a new address for every page arrives as a
# wall: 858 in the ten minutes from 15:40 on 24 December, and 40 to 80 for
# hours on 17-19 December. A ten-minute slot with WAVE_PER_10MIN new visitors
# is a wave, and so is a slot next to one with half that; in a wave, a visitor
# who looked at one page and did nothing else is the crawler. Someone who
# arrived in the same minutes and read on is kept.

WAVE_PER_10MIN = 40
WAVE_LOOKBACK_DAYS = 2


def _slot(ts: str) -> str:
    return ts[:15]                                 # "2026-12-24 15:4": ten minutes


def _slot_bounds(slot: str) -> tuple[datetime, datetime]:
    lo = datetime.strptime(slot + "0", "%Y-%m-%d %H:%M")
    return lo, lo + timedelta(minutes=10)


def waves(conn, now: Optional[datetime] = None, lookback_days: int = WAVE_LOOKBACK_DAYS) -> dict:
    """Find robot waves, move their one-page visitors out of browser_js and
    turn their views into crawler views. Returns {"visitors", "views", "days"}:
    the days whose figures changed, for the caller to roll up again."""
    now = now or datetime.now(timezone.utc)
    since = _ts(now - timedelta(days=lookback_days))
    counts: dict = {}
    for table in ("browser_js", "browser_wave"):
        for slot, n in conn.execute(
                f"SELECT substr(first_at, 1, 15), COUNT(*) FROM {table} WHERE first_at >= ? GROUP BY 1",
                (since,)):
            counts[slot] = counts.get(slot, 0) + n
    hot = {s for s, n in counts.items() if n >= WAVE_PER_10MIN}
    near = set()
    for s in hot:
        lo, hi = _slot_bounds(s)
        for nb in (_slot(_ts(lo - timedelta(minutes=10))), _slot(_ts(hi))):
            if counts.get(nb, 0) >= WAVE_PER_10MIN / 2:
                near.add(nb)
    slots = sorted(hot | near)
    out = {"visitors": 0, "views": 0, "days": []}
    if not slots:
        return out
    moved, ranges = [], []
    for s in slots:
        lo, hi = _slot_bounds(s)
        marks = conn.execute("SELECT day, v, first_at FROM browser_js WHERE first_at >= ? AND first_at < ?",
                             (_ts(lo), _ts(hi))).fetchall()
        if not marks:
            continue
        # What each of them did: a view comes just before its mark, a second
        # page or a search within the half hour after.
        did = dict(conn.execute(
            "SELECT json_extract(meta, '$.v'), COUNT(*) FROM usage_log WHERE channel = 'browser' "
            "AND action IN ('view', 'search') AND created_at >= ? AND created_at < ? GROUP BY 1",
            (_ts(lo - timedelta(minutes=5)), _ts(hi + timedelta(minutes=30)))).fetchall())
        gone = [m for m in marks if did.get(m["v"], 0) <= 1]
        if gone:
            moved += gone
            ranges.append((_ts(lo - timedelta(minutes=5)), _ts(hi + timedelta(minutes=30))))
    if not moved:
        return out
    conn.executemany("INSERT OR IGNORE INTO browser_wave (day, v, first_at) VALUES (?, ?, ?)",
                     [(m["day"], m["v"], m["first_at"]) for m in moved])
    conn.executemany("DELETE FROM browser_js WHERE day = ? AND v = ?", [(m["day"], m["v"]) for m in moved])
    conn.commit()
    out["visitors"] = len(moved)
    out["views"] = reclassify(conn, now, ranges=ranges, counter="wave_view")
    out["days"] = sorted({m["day"] for m in moved})
    LOG.info("robot wave: %d one-page visitors in %d ten-minute slots", len(moved), len(slots))
    return out
