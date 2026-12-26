"""
Usage insights over `usage_log` — the numbers behind /analytics.

Kept in one place so every surface reports the same figures: the HTML page,
and the MCP `get_usage_stats` tool an operator agent uses to write about
traffic. Two copies of these rules would drift the moment one is tuned.

Everything returned here is aggregate and non-identifying. What is stored:
no IP addresses and no browser user-agent strings, ever. API rows from a
non-browser program carry the program's own name (program_name: the first
token, e.g. "python-requests/2.31"). Rows do carry a visitor id
(app/visitors.py) — a hash of a salt that is deleted after a day, the address
and the user agent — so a visitor can be counted once per day but not
followed across days, and not recomputed once the salt is gone. The id never
leaves the log: no figure here exposes it. A human pageview that followed a
link from another site carries that site's domain (referrer_domain), never
the rest of the address. The privacy text on /analytics
says the same and must change if this does.
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.search import build_match, match_subquery

LOG = logging.getLogger(__name__)


SEGMENT_OTHER = "Övrigt"

SEGMENTS: list[tuple[str, list[str], list[str]]] = [
    # (label, keyword substrings, CPV 2-digit prefixes)
    ("IT & Digitalisering", ["it-", "it ", "digital", "system", "mjukvar", "programvar",
                             "webb", "app", "moln", "cloud", "data", "cyber", "e-tjänst",
                             "licens", "server", "nätverk"], ["48", "72", "30", "32"]),
    ("Bygg & Anläggning", ["bygg", "anläggning", "väg", "entreprenad", "ombyggnad",
                           "nybyggnad", "renover", "mark", "betong", "asfalt"], ["45", "44", "71"]),
    ("Vård & Omsorg", ["vård", "omsorg", "sjuk", "hälsa", "medicin", "läkemedel",
                       "bemanning", "äldre", "hemtjänst", "tandvård", "assistans"], ["85", "33"]),
    ("Transport & Logistik", ["transport", "logistik", "fordon", "buss", "taxi",
                              "frakt", "gods", "färdtjänst", "skolskjuts"], ["60", "34", "63"]),
    ("Livsmedel & Måltid", ["livsmedel", "mat", "måltid", "kost", "catering",
                            "skolmat", "dryck"], ["15", "55"]),
    ("Utbildning", ["utbildning", "skola", "förskola", "lärande", "kurs",
                    "pedagog", "läromedel"], ["80"]),
    ("Städ & Fastighetsservice", ["städ", "lokalvård", "fastighetsservice",
                                  "förvaltning", "fastighetsskötsel"], ["90", "70", "77"]),
    ("Energi & Miljö", ["energi", "elförsörjning", "miljö", "sanering", "avfall",
                        "återvinning", "solcell", "värme", "vatten", "va-"], ["09", "31", "65", "41"]),
    ("Juridik & Konsult", ["juridik", "juridisk", "advokat", "rådgivning", "revision",
                           "konsult", "utredning", "upphandlingsstöd"], ["79", "66", "75"]),
    ("Möbler & Inredning", ["möbel", "inredning", "kontorsmöbl", "belysning"], ["39"]),
    ("Säkerhet & Bevakning", ["säkerhet", "bevakning", "larm", "väktare",
                              "brandskydd"], ["35"]),
]


def segment_for(query: Optional[str], cpv: Optional[str]) -> str:
    """Map a search to a sponsor-relevant industry segment. First match wins."""
    text = (query or "").lower()
    cpv2 = (cpv or "")[:2]
    for label, keywords, cpv_prefixes in SEGMENTS:
        if cpv2 and cpv2 in cpv_prefixes:
            return label
        if text and any(kw in text for kw in keywords):
            return label
    return SEGMENT_OTHER


_BOT_UA_MARKERS = ("bot", "crawler", "spider", "slurp", "bingpreview", "facebookexternalhit",
                   "gptbot", "claudebot", "ccbot", "perplexity", "python-requests",
                   "curl", "wget", "headless", "scrapy", "httpx", "go-http", "java/",
                   # Fetchers without "bot" in their name. On 26 October 1,950
                   # "visitors" viewed 2,189 pages — about one page each, a
                   # crawler rotating addresses behind a browser-like name —
                   # the day after the new industry and county pages and the
                   # sitemap went live. Google's own tools are prime suspects.
                   "googleother", "google-inspectiontool", "google-read-aloud",
                   "mediapartners-google", "feedfetcher", "lighthouse", "pagespeed",
                   "chatgpt-user", "meta-externalagent", "bytespider", "python-urllib",
                   "aiohttp", "okhttp", "node-fetch", "axios", "libwww",
                   # Self-identifying crawlers link their documentation; browsers do not.
                   "+http")


def looks_like_bot(user_agent: str) -> bool:
    """Coarse bot detection from the UA string. We store only this boolean —
    never the UA itself (program_name keeps a non-browser program's name, no
    more) — so no fingerprinting, but sponsors still get an honest
    human-vs-automated traffic split."""
    ua = (user_agent or "").lower()
    if not ua:
        return True  # no UA at all → almost certainly automated
    return any(m in ua for m in _BOT_UA_MARKERS)


_PROGRAM_CHARS = re.compile(r"[^A-Za-z0-9._/+-]")


def program_name(user_agent: str) -> Optional[str]:
    """The program's own name from a non-browser user agent, or None.

    A script or service calling the API names itself first in its user agent
    ("MyAgents/1.0 (info@…)", "python-requests/2.31"). That first token is
    kept so the ops callers table can say who a REST caller is, the way MCP
    clients name themselves in their handshake. Nothing that describes a
    person's browser is kept: anything starting with "Mozilla/" (every
    browser, and the crawlers that imitate one) gives None, and the rest of
    the string — versions of the OS, contact details in parentheses — is
    dropped.
    """
    ua = (user_agent or "").strip()
    if not ua or ua.lower().startswith("mozilla/"):
        return None
    name = _PROGRAM_CHARS.sub("", ua.split()[0])[:40]
    return name if re.search(r"[A-Za-z]", name) else None


# What kind of page a path is, for "which pages are read?" on /analytics.
# First match wins; feeds first, since an industry page's feed starts with the
# industry page's path. Keys are stable: they name the crawler counters in
# daily_counters ("bot_view:kopare"), labels may change.
PAGE_TYPES: tuple[tuple[str, str], ...] = (
    ("flode", "Flöden (RSS, kalender)"),
    ("start", "Startsidan"),
    ("upphandling", "Upphandlingar"),
    ("sok", "Sök"),
    ("kopare", "Köparsidor"),
    ("leverantor", "Leverantörssidor"),
    ("vantas", "Väntas komma"),
    ("hub", "Bransch- och länssidor"),
    ("index", "Översikter (köpare, leverantörer, branscher)"),
    ("blogg", "Blogg"),
    ("agenter", "För agenter"),
    ("ovrigt", "Övrigt"),
)
PAGE_TYPE_LABELS = dict(PAGE_TYPES)
SEARCH_ENGINES = ("google.com", "google.se", "bing.com", "duckduckgo.com", "google", "yahoo.com",
                  "ecosia.org", "search.brave.com", "startpage.com")


def page_type(path: Optional[str]) -> str:
    """The PAGE_TYPES key for a path (query string ignored)."""
    p = (path or "/").split("?")[0]
    if p.endswith("/feed.xml") or p.endswith("/kalender.ics") or p in ("/feed.xml", "/kalender.ics"):
        return "flode"
    if p in ("/", ""):
        return "start"
    if p.startswith("/tenders/"):
        return "upphandling"
    if p.startswith("/browse"):
        return "sok"
    if p.startswith("/kopare/"):
        return "kopare"
    if p.startswith("/leverantor/"):
        return "leverantor"
    if p.startswith("/upphandlingar/vantas"):
        return "vantas"
    if p.startswith(("/upphandlingar/bransch/", "/upphandlingar/lan/")):
        return "hub"
    if p in ("/kopare", "/leverantor", "/upphandlingar"):
        return "index"
    if p.startswith("/blogg"):
        return "blogg"
    if p.startswith("/agenter"):
        return "agenter"
    return "ovrigt"


# Short links and app referrers that stand for a site: a click from the
# LinkedIn app arrives as android-app://com.linkedin.android/, one from a
# post's short link as lnkd.in.
_REFERRER_ALIASES = {
    "lnkd.in": "linkedin.com", "com.linkedin.android": "linkedin.com",
    "t.co": "x.com", "twitter.com": "x.com",
    "com.google.android.gm": "gmail", "mail.google.com": "gmail",
    "com.google.android.googlequicksearchbox": "google",
}
_REFERRER_PREFIXES = ("www.", "m.", "l.", "lm.", "out.", "away.")
_HOST_CHARS = re.compile(r"^[a-z0-9.-]{1,100}$")


def referrer_domain(referer: Optional[str], own_host: Optional[str] = None) -> Optional[str]:
    """The site a visitor came from, as a bare domain, or None.

    Only the host is kept ("linkedin.com"), never the path or query: those
    can name a person's profile, a post or a search. A link inside the site
    gives None (that is not where a visit came from), and so does anything
    that is not a plain host name.
    """
    if not referer:
        return None
    from urllib.parse import urlsplit
    try:
        host = (urlsplit(referer.strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not _HOST_CHARS.match(host) or "." not in host:
        return None
    for prefix in _REFERRER_PREFIXES:
        if host.startswith(prefix) and host.count(".") > 1:
            host = host[len(prefix):]
            break
    own = (own_host or "").lower().split(":")[0]
    if own.startswith("www."):
        own = own[4:]
    if host in ("agentanbud.se", own) or host.endswith(".agentanbud.se"):
        return None
    return _REFERRER_ALIASES.get(host, host)




# A feed fetch is a feed reader polling, not a person reading a page: on 26
# November one reader fetched /feed.xml and /kalender.ics about 170 times an
# hour from a new address each time and doubled the day's "visitors". Feeds
# are counted on their own (usage_summary "feeds") and kept out of the human
# figures. Their path is logged in the query column.
NOT_FEED = "(COALESCE(query, '') NOT LIKE '%feed.xml%' AND COALESCE(query, '') NOT LIKE '%kalender.ics%')"
HUMAN_VIEW = f"action = 'view' AND json_extract(meta, '$.bot') = 0 AND {NOT_FEED}"
FEED_VIEW = f"action = 'view' AND json_extract(meta, '$.bot') = 0 AND NOT {NOT_FEED}"

# "Real" searches only: rows flagged bot=0 (current logging) plus historical
# rows carrying an actual keyword. Excludes the old crawler filter-walks
# (query-less, unflagged) that once made this KPI ~99% bot noise.
REAL_SEARCH = ("action = 'search' AND (json_extract(meta, '$.bot') = 0 "
               "OR (query IS NOT NULL AND TRIM(query) != ''))")

# An operator agent polling get_usage_stats to write its daily report would
# otherwise top its own tool ranking and inflate the agent-call count it
# publishes. Counted separately as `operator_calls` rather than hidden.
SELF_REFERENTIAL_TOOLS = ("get_usage_stats",)

# Monitoring, not agents. These clients connect on a schedule regardless of
# whether anyone is using the site, so left in they would climb the client
# ranking and eventually top it — turning "which agents do people connect?"
# into a picture of our own infrastructure.
#   smoke        — scripts/smoke_test.py, a full handshake on every deploy
#   status-check — Easypanel's health probe, on a fixed schedule
# Counted separately as `monitoring_connects` rather than dropped, so the
# exclusion stays visible on the page and in the tool output.
#
# Keep this list to clients we control. Anything else is a name a real agent
# could also send, and filtering it silently removes that agent from the very
# figures this module exists to report.
SELF_REFERENTIAL_CLIENTS = ("smoke", "status-check")


# A term only belongs in the gap report if the corpus still has nothing for
# it. Checking against live data rather than trusting the logged count alone
# does two things: it clears the false gaps already recorded before searches
# logged `results_all`, and it retires a term by itself the day a source that
# covers it is added — no one has to remember to prune the list.
#
# Memoised per corpus size so repeated page renders are free; the nightly sync
# changes the count, which invalidates the cache exactly when it should.
_HAS_DATA_CACHE: dict[tuple[int, str], bool] = {}
_HAS_DATA_CACHE_MAX = 2000


def _term_has_data(conn, term: str, corpus: int) -> bool:
    """Does the corpus hold anything for `term` right now?

    Mirrors the search path: FTS first, then the LIKE floor that catches
    matches inside Swedish compounds (FTS prefixes only anchor at token
    start). A miss here costs a table scan, a hit returns almost at once, so
    the common case — a term that does have data and should be dropped from
    the report — is the cheap one.
    """
    key = (corpus, term)
    if key in _HAS_DATA_CACHE:
        return _HAS_DATA_CACHE[key]
    found = True  # on error, assume data exists: never invent a gap
    try:
        match = build_match(conn, term)
        hit = None
        if match:
            hit = conn.execute(
                f"SELECT 1 FROM ({match_subquery()}) LIMIT 1", [match]).fetchone()
        if hit is None:
            like = f"%{term}%"
            hit = conn.execute(
                "SELECT 1 FROM tenders WHERE title LIKE ? OR description LIKE ? LIMIT 1",
                [like, like]).fetchone()
        found = hit is not None
    except Exception:
        LOG.exception("gap check failed for %r", term)
    if len(_HAS_DATA_CACHE) >= _HAS_DATA_CACHE_MAX:
        _HAS_DATA_CACHE.clear()
    _HAS_DATA_CACHE[key] = found
    return found


def usage_summary(conn, days: Optional[int] = None, top: int = 15) -> dict:
    """Aggregate usage figures, optionally limited to the last `days` days.

    `days=None` means all time. Returns plain JSON-serialisable data with no
    presentation concerns (colours, bar widths) — callers decorate.
    """
    where, args, since = "", [], None
    if days:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        where, args = "WHERE created_at >= ?", [since]

    def _and(sql: str) -> str:
        return (where + " AND " + sql) if where else ("WHERE " + sql)

    def scalar(sql: str, extra: list | None = None) -> int:
        return conn.execute(f"SELECT COUNT(*) FROM usage_log {_and(sql)}",
                            args + (extra or [])).fetchone()[0] or 0

    self_names = [f"tool:{n}" for n in SELF_REFERENTIAL_TOOLS]
    not_self = " AND action NOT IN (%s)" % ",".join("?" * len(self_names))

    # The smoke test does a full handshake AND several tool calls on every
    # deploy. Filtering only its handshake would leave its calls inflating
    # agent_calls, so exclude its whole session: the connect event carries
    # both the client name and the session hash, which links the two.
    self_clients = list(SELF_REFERENTIAL_CLIENTS)
    _mon_sids = ("SELECT json_extract(meta, '$._sid') FROM usage_log "
                 "WHERE action = 'mcp:connect' AND json_extract(meta, '$.client') IN (%s)"
                 % ",".join("?" * len(self_clients)))
    not_monitoring = (" AND COALESCE(json_extract(meta, '$._sid'), '') NOT IN (%s)" % _mon_sids)

    def rows_(c, sql, params):
        return c.execute(sql, params).fetchall()

    human_views = scalar(HUMAN_VIEW)
    feed_views = scalar(FEED_VIEW)
    feed_readers = conn.execute(
        f"SELECT COUNT(DISTINCT COALESCE(json_extract(meta, '$.v'), id)) FROM usage_log {_and(FEED_VIEW)}",
        args).fetchone()[0] or 0
    # Bot views live in the aggregated daily counter; legacy per-hit rows are
    # still counted until they age out of usage_log.
    counter_where, counter_args = "WHERE kind = 'bot_view'", []
    if days:
        counter_where += " AND day >= DATE('now', ?)"
        counter_args = [f"-{days} days"]
    bot_views = (conn.execute(
        f"SELECT COALESCE(SUM(n), 0) FROM daily_counters {counter_where}", counter_args
    ).fetchone()[0] or 0) + scalar("action = 'view' AND json_extract(meta, '$.bot') = 1")
    view_total = human_views + bot_views + feed_views
    # What visitors did on a tender page (app/main._log_action): the measure
    # of whether the page helped them decide, not just whether it was seen.
    # Only visitors whose browser ran the page script that day (app/browsers.py):
    # on 9 December 140 'calendar' and 535 'to the notice' clicks came from as
    # many addresses, one each, a crawler following every link.
    try:
        actions = {r[0][len("click:"):]: {"n": r[1], "visitors": r[2]} for r in conn.execute(
            "SELECT action, COUNT(*), COUNT(DISTINCT json_extract(meta, '$.v')) FROM usage_log "
            + _and("action LIKE 'click:%' AND EXISTS (SELECT 1 FROM browser_js j WHERE "
                   "j.day = DATE(usage_log.created_at) AND j.v = json_extract(usage_log.meta, '$.v'))")
            + " GROUP BY action", args).fetchall()}
    except Exception:
        actions = {}
    # Of the bot views: browser user agents that never ran the page script
    # (app/browsers.py), shown so the reclassification is not hidden.
    no_js_views = conn.execute(
        "SELECT COALESCE(SUM(n), 0) FROM daily_counters WHERE kind = 'nojs_view'"
        + (" AND day >= DATE('now', ?)" if days else ""), counter_args
    ).fetchone()[0] or 0
    # And of those, crawlers that ran the script but came as a wave.
    wave_views = conn.execute(
        "SELECT COALESCE(SUM(n), 0) FROM daily_counters WHERE kind = 'wave_view'"
        + (" AND day >= DATE('now', ?)" if days else ""), counter_args
    ).fetchone()[0] or 0

    searches = scalar(REAL_SEARCH)
    # Split by channel. `searches` alone was labelled "Sökningar på webben"
    # everywhere, but 97.6% of it came from the REST API (Oct 2026): machine
    # traffic shown as people typing in the search box.
    web_searches = scalar(REAL_SEARCH + " AND channel = 'browser'")
    api_searches = scalar(REAL_SEARCH + " AND channel = 'api'")
    agent_calls = scalar("action LIKE 'tool:%'" + not_self + not_monitoring,
                         self_names + self_clients)
    operator_calls = scalar("action IN (%s)" % ",".join("?" * len(self_names)), self_names)
    # Excludes the operator's own polling for the same reason agent_calls does —
    # otherwise the reporter counts itself as one of the "unique agents".
    # "Unique agents": was distinct session hashes, but a client that skips the
    # handshake gets a new session id from the server on every call, so the
    # figure counted calls. Now: the visitor id where there is one (it changes
    # daily, so this is agents per day summed), a handshake session where there
    # is one, and otherwise once per day.
    agent_sessions = conn.execute(
        "SELECT COUNT(DISTINCT COALESCE(json_extract(meta, '$.v'), "
        "CASE WHEN json_extract(meta, '$._sid') IN (SELECT json_extract(meta, '$._sid') "
        "FROM usage_log WHERE action = 'mcp:connect') THEN json_extract(meta, '$._sid') END, "
        "'anon:' || DATE(created_at))) FROM usage_log "
        + _and("action LIKE 'tool:%'")
        + not_self + not_monitoring,
        args + self_names + self_clients,
    ).fetchone()[0] or 0
    api_calls = scalar("channel = 'api'")

    # Behaviour, not name. SELF_REFERENTIAL_CLIENTS catches what calls itself
    # "smoke"; it cannot catch a caller that opens a new session for every one
    # of 19 782 calls and cycles 139 search terms — which was 99% of
    # agent_calls in October 2026 and read as adoption. app/conduct.py
    # classifies each caller-day from how it behaved; "loop" is reported as
    # automated and taken out of the headline, not hidden.
    from app.conduct import classify_log
    conduct_kinds = classify_log(conn, (" AND " + where[6:]) if where else "", list(args))
    automated_calls = conduct_kinds["loop"]["calls"]
    agent_calls = max(agent_calls - automated_calls, 0)

    # --- MCP adoption: who is connecting, not just how much ---------------
    # Every MCP client self-identifies in the initialize handshake. Counting
    # distinct sessions per client name answers "which agents are people
    # actually wiring up?" — the question the raw call count cannot.
    not_self_client = (" AND COALESCE(json_extract(meta, '$.client'), '') NOT IN (%s)"
                       % ",".join("?" * len(self_clients)))
    connects = scalar("action = 'mcp:connect'" + not_self_client, self_clients)
    monitoring_connects = scalar(
        "action = 'mcp:connect' AND json_extract(meta, '$.client') IN (%s)"
        % ",".join("?" * len(self_clients)), self_clients)
    client_rows = rows_(
        conn,
        "SELECT json_extract(meta, '$.client') AS client, "
        "COUNT(*) AS handshakes, "
        "COUNT(DISTINCT json_extract(meta, '$._sid')) AS sessions "
        "FROM usage_log " + _and("action = 'mcp:connect'") + not_self_client
        + " GROUP BY client ORDER BY sessions DESC, handshakes DESC LIMIT ?",
        args + self_clients + [top],
    )
    events_total = scalar("1 = 1")

    # --- industry demand ------------------------------------------------
    demand_rows = conn.execute(
        "SELECT query, meta FROM usage_log "
        + _and("(action = 'search' OR action LIKE 'tool:%')"
               " AND query IS NOT NULL AND TRIM(query) != ''"),
        args,
    ).fetchall()
    seg_counter: Counter = Counter()
    other_counter: Counter = Counter()
    for r in demand_rows:
        cpv = None
        if r["meta"]:
            try:
                cpv = json.loads(r["meta"]).get("cpv") or None
            except Exception:
                pass
        seg = segment_for(r["query"], cpv)
        seg_counter[seg] += 1
        if seg == SEGMENT_OTHER:
            other_counter[r["query"].strip().lower()] += 1
    seg_total = sum(seg_counter.values()) or 1

    def rows(sql: str, extra: list | None = None):
        return conn.execute(sql, args + (extra or [])).fetchall()

    # Most searched terms, counted once per searcher per day. Counting calls
    # let one automated client set the list: an agent that opened a new MCP
    # session for every call asked the same five questions over 5,600 times
    # (Oct 2026), and those five filled the top of the public page.
    #   * Rows with a visitor id (app/visitors.py) count once per id; the id
    #     already changes every day.
    #   * Older MCP rows have no visitor id, only a session hash. If that
    #     session made a handshake, the connect event names the client, and
    #     the row counts once per client and day. Most did not: 284 of 17,546
    #     tool calls (Oct 2026) belonged to a session with a handshake; the
    #     rest were sessionless calls, each given a fresh id by the server.
    #     Those count once per day. Both are lower bounds, and both age out:
    #     usage_log keeps 30 days (db.prune_logs), and new rows carry the id.
    #   * Older REST API rows have neither, and the API is called by scripts:
    #     one client looped the same building terms hundreds of times. They
    #     count once per day, the same lower bound.
    #   * Older web searches count once per row, as before: people typing.
    sid_client = {sid: client for sid, client in conn.execute(
        "SELECT json_extract(meta, '$._sid'), json_extract(meta, '$.client') FROM usage_log "
        "WHERE action = 'mcp:connect' AND json_extract(meta, '$._sid') IS NOT NULL")}
    askers: dict[str, set] = {}
    for r in rows(
        "SELECT id, channel, LOWER(TRIM(query)) AS term, DATE(created_at) AS day, "
        "json_extract(meta, '$.v') AS v, json_extract(meta, '$._sid') AS sid FROM usage_log "
        + _and("query IS NOT NULL AND TRIM(query) != '' AND action != 'view'")):
        if r["v"]:
            key = ("v", r["v"])
        elif r["sid"] and sid_client.get(r["sid"]):
            key = ("c", sid_client[r["sid"]], r["day"])
        elif r["sid"]:
            key = ("anon", r["day"])
        elif r["channel"] == "api":
            key = ("api", r["day"])
        else:
            key = ("r", r["id"])
        askers.setdefault(r["term"], set()).add(key)
    term_rows = [{"term": t, "n": len(k)} for t, k in
                 sorted(askers.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:top]]

    # Searches that found nothing — candidates for the gap report, not yet
    # the report itself. Three conditions beyond "results = 0":
    #   not a bot    — the gap list was the one metric still counting crawlers.
    #                  Stricter than REAL_SEARCH, which lets a flagged bot
    #                  through if it carried a keyword: harmless when counting
    #                  searches, but a crawler's term is not unmet demand.
    #                  Rows with no flag at all count as human, as elsewhere.
    #   results_all  — 0 after the status filter is not a gap if the matches
    #                  merely closed. Rows logged before results_all existed
    #                  carry NULL and pass to the live check below.
    #   no narrowing — a query combined with a source/authority/CPV/buyer-type filter can
    #                  return 0 while the term itself has plenty of data.
    gap_rows = rows(
        "SELECT LOWER(TRIM(query)) AS term, COUNT(*) AS n FROM usage_log "
        + _and("action = 'search'"
               + " AND COALESCE(json_extract(meta, '$.bot'), 0) = 0"
               + " AND json_extract(meta, '$.results') = 0"
               + " AND COALESCE(json_extract(meta, '$.results_all'), 0) = 0"
               + " AND COALESCE(json_extract(meta, '$.source'), '') = ''"
               + " AND COALESCE(json_extract(meta, '$.authority'), '') = ''"
               + " AND COALESCE(json_extract(meta, '$.cpv'), '') = ''"
               + " AND COALESCE(json_extract(meta, '$.buyer_type'), '') = ''"
               + " AND query IS NOT NULL AND TRIM(query) != ''")
        + " GROUP BY term ORDER BY n DESC LIMIT ?", [top * 4])

    tool_rows = rows(
        "SELECT action, COUNT(*) AS n FROM usage_log "
        + _and("action LIKE 'tool:%'") + not_self + not_monitoring
        + " GROUP BY action ORDER BY n DESC LIMIT ?", self_names + self_clients + [top])

    # Drop every candidate the corpus can actually answer today, then keep the
    # first `top`. Over-fetching above leaves room for the ones removed here.
    corpus = conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0] or 0
    unmet = []
    for r in gap_rows:
        if len(unmet) >= top:
            break
        if not _term_has_data(conn, r["term"], corpus):
            unmet.append({"term": r["term"], "n": r["n"]})

    # --- Where human visitors came from: the referring domain, counted once
    # per visitor and day. Most visits carry none (typed, bookmarked, an app
    # that sends no referrer), so this is a lower bound for every site.
    referrers = [{"domain": r["d"], "visitors": r["u"], "views": r["n"]} for r in conn.execute(
        "SELECT json_extract(meta, '$.ref') AS d, COUNT(*) AS n, "
        "COUNT(DISTINCT COALESCE(json_extract(meta, '$.v'), id)) AS u FROM usage_log "
        + _and(f"action = 'view' AND json_extract(meta, '$.ref') IS NOT NULL AND {NOT_FEED}")
        + " GROUP BY d ORDER BY u DESC, n DESC LIMIT ?", args + [top]).fetchall()]

    # --- Which pages are read: human views per page type, how many came from
    # a search engine, and the crawlers' views of each type (counted per day
    # in daily_counters, without the path). Aggregate only.
    conn.create_function("page_type", 1, page_type, deterministic=True)
    engines = ",".join("?" * len(SEARCH_ENGINES))
    human_types = {r[0]: r for r in conn.execute(
        "SELECT page_type(query) AS t, COUNT(*), COUNT(DISTINCT COALESCE(json_extract(meta, '$.v'), id)), "
        f"SUM(json_extract(meta, '$.ref') IN ({engines})) FROM usage_log "
        + _and("action = 'view' AND json_extract(meta, '$.bot') = 0") + " GROUP BY t",
        list(SEARCH_ENGINES) + args).fetchall()}
    crawl_where, crawl_args = "WHERE kind LIKE 'bot_view:%'", []
    if days:
        crawl_where += " AND day >= DATE('now', ?)"
        crawl_args = [f"-{days} days"]
    crawled = {r[0][len("bot_view:"):]: r[1] for r in conn.execute(
        f"SELECT kind, SUM(n) FROM daily_counters {crawl_where} GROUP BY kind", crawl_args).fetchall()}
    pages = []
    for key, label in PAGE_TYPES:
        h = human_types.get(key)
        row = {"type": key, "label": label, "views": h[1] if h else 0, "visitors": h[2] if h else 0,
               "from_search": (h[3] or 0) if h else 0, "crawler_views": crawled.get(key, 0)}
        if row["views"] or row["crawler_views"]:
            pages.append(row)
    pages.sort(key=lambda r: (-r["views"], -r["crawler_views"]))

    # --- 30-day series: human pageviews only, so growth means real interest
    day_rows = conn.execute(
        "SELECT DATE(created_at) AS day, "
        f"SUM({HUMAN_VIEW}) AS views, "
        f"COUNT(DISTINCT CASE WHEN {HUMAN_VIEW} "
        "THEN json_extract(meta, '$.v') END) AS visitors, "
        f"SUM({FEED_VIEW}) AS feeds, "
        f"SUM({REAL_SEARCH}) AS searches, "
        f"SUM(action LIKE 'tool:%'{not_self}) AS agents "
        "FROM usage_log WHERE created_at >= DATE('now', '-29 days') GROUP BY day",
        self_names,
    ).fetchall()
    by_day = {r["day"]: r for r in day_rows}
    today = datetime.now(timezone.utc).date()
    daily = []
    for i in range(29, -1, -1):
        d = today - timedelta(days=i)
        r = by_day.get(d.isoformat())
        v = (r["views"] if r else 0) or 0
        s = (r["searches"] if r else 0) or 0
        a = (r["agents"] if r else 0) or 0
        u = (r["visitors"] if r else 0) or 0
        f = (r["feeds"] if r else 0) or 0
        daily.append({"date": d.isoformat(), "views": v, "visitors": u, "feeds": f, "searches": s,
                      "agent_calls": a, "total": v + s + a})
    # Unique visitors exist only from the day visitor ids began; days before
    # read 0 and must not drag the average down.
    measured = [d["visitors"] for d in daily[-7:] if d["visitors"]]
    visitors = {"today": daily[-1]["visitors"],
                "avg_7d": round(sum(measured) / len(measured)) if measured else None,
                "measured_days": len(measured)}

    return {
        "period_days": days, "since": since,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "events_total": events_total,
        "feeds": {"fetches": feed_views, "readers": feed_readers},
        "actions": actions,
        "visits": {"total": view_total, "human": human_views, "bot": bot_views, "no_js": no_js_views, "wave": wave_views,
                   "human_pct": int(human_views / view_total * 100) if view_total else 0},
        "searches": searches,
        "web_searches": web_searches,
        "api_searches": api_searches,
        "agent_calls": agent_calls,
        "agent_sessions": agent_sessions,
        "operator_calls": operator_calls,
        "api_calls": api_calls,
        "segments": [{"label": l, "n": n, "pct": int(n / seg_total * 100)}
                     for l, n in seg_counter.most_common()],
        "top_terms": term_rows,
        "visitors": visitors,
        "referrers": referrers,
        "pages": pages,
        "automated_calls": automated_calls,
        "conduct": conduct_kinds,
        "unmet_demand": unmet,
        "unclassified": [{"term": t, "n": n} for t, n in other_counter.most_common(top)],
        "other_share_pct": int(seg_counter[SEGMENT_OTHER] / seg_total * 100),
        "mcp_tools": [{"tool": r["action"][5:], "n": r["n"]} for r in tool_rows],
        "mcp_connects": connects,
        "monitoring_connects": monitoring_connects,
        "mcp_clients": [
            {"client": r["client"] or "okänd", "sessions": r["sessions"],
             "handshakes": r["handshakes"]}
            for r in client_rows
        ],
        "daily_last_30": daily,
    }


def format_usage_markdown(s: dict) -> str:
    """Render a summary as markdown — what an operator agent wants when it is
    about to write a post about the numbers."""
    period = f"senaste {s['period_days']} dygnen" if s["period_days"] else "hela perioden"
    v = s["visits"]
    out = [f"# Agentanbud — användning ({period})", "",
           f"**Besök:** {v['total']} ({v['human']} mänskliga / {v['bot']} botar & crawlers, "
           f"{v['human_pct']}% mänskliga"
           + (f"; dessutom {s['feeds']['fetches']} flödeshämtningar (RSS/kalender) från {s['feeds']['readers']} läsare"
              if s.get("feeds", {}).get("fetches") else "")
           + (f"; från upphandlingssidorna gick {s['actions'].get('source', {}).get('n', 0)} vidare till annonsen och "
              f"{s['actions'].get('calendar', {}).get('n', 0)} lade sista dagen i kalendern"
              if s.get("actions") else "")
           + (f"; {v['no_js']} av robotbesöken var program med en webbläsares namn som inte kör JavaScript"
              if v.get("no_js") else "")
           + (f"; {v['wave']} kom i robotvågor (tusentals nya besökare med en sida var på några minuter)"
              if v.get("wave") else "") + ")",
           f"**Sökningar:** {s['searches']} — {s.get('web_searches', 0)} i sökrutan på webbsidan, "
           f"{s.get('api_searches', 0)} via REST-API:t",
           f"**MCP-anslutningar:** {s.get('mcp_connects', 0)}"
        + (f" (exkl. {s['monitoring_connects']} från vår egen driftövervakning)"
           if s.get("monitoring_connects") else "")
        + (f" från {len(s.get('mcp_clients') or [])} olika klienter" if s.get("mcp_clients") else ""),
        f"**MCP-agentanrop:** {s['agent_calls']}"
           + (f" från {s['agent_sessions']} unika agentsessioner" if s["agent_sessions"] else "")
           + (f" (exkl. {s['operator_calls']} egna get_usage_stats-anrop)"
              if s["operator_calls"] else ""), ""]
    if s["segments"]:
        out.append("## Efterfrågan per bransch")
        out += [f"- {x['label']}: {x['n']} sökningar ({x['pct']}%)" for x in s["segments"][:10]]
        out.append("")
    if s["top_terms"]:
        out.append("## Mest sökta termer")
        out += [f"- {x['term']}: {x['n']}" for x in s["top_terms"][:10]]
        out.append("")
    if s["unmet_demand"]:
        out.append("## Sökningar utan träff (luckor i datan)")
        out += [f"- {x['term']}: {x['n']}" for x in s["unmet_demand"][:10]]
        out.append("")
    if s.get("pages"):
        out.append("## Vilka sidor läses (besökare / sidvisningar / från sökmotor / crawlerbesök)")
        out += [f"- {r['label']}: {r['visitors']} / {r['views']} / {r['from_search']} / {r['crawler_views']}"
                for r in s["pages"]]
        out.append("")
    if s.get("referrers"):
        out.append("## Varifrån besökarna kommer (länkande sajt)")
        out += [f"- {r['domain']}: {r['visitors']} besökare, {r['views']} sidvisningar"
                for r in s["referrers"][:10]]
        out.append("")
    if s.get("mcp_clients"):
        out.append("## Vilka AI-agenter ansluter")
        out += [f"- {c['client']}: {c['sessions']} sessioner ({c['handshakes']} anslutningar)"
                for c in s["mcp_clients"][:10]]
        out.append("")
    if s["mcp_tools"]:
        out.append("## Mest använda MCP-verktyg")
        out += [f"- {x['tool']}: {x['n']}" for x in s["mcp_tools"][:8]]
        out.append("")
    recent = s["daily_last_30"][-7:]
    if recent:
        out.append("## Senaste 7 dygnen (besök / sök / agent)")
        out += [f"- {d['date']}: {d['views']} / {d['searches']} / {d['agent_calls']}" for d in recent]
        out.append("")
    out.append("Siffrorna är aggregerade och innehåller inga personuppgifter — inga "
               "cookies, ingen IP-adress, inget besökar-ID. Fria att publicera och citera.")
    return "\n".join(out)
