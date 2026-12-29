"""FastAPI app — multi-page dashboard + JSON API over the SQLite store."""
from __future__ import annotations

import hmac
import json
import logging
import math
import os
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from typing import Optional

# Set up logging early — used by the mcp_http import try/except below
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
LOG = logging.getLogger(__name__)

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from jinja2 import Environment, FileSystemLoader

import mcp_shared

from .cron import get_schedule, next_run
from .db import (
    connect, init_db, log_usage, bump_daily_counter,
    create_post as db_create_post, update_post as db_update_post,
    record_post_event,
)
from .version import build_info, version_string, started_at
from . import feeds, grouping, hubs, ops, related, renewals, seo, signals, suppliers, usage_cache, visitors, weekly
from .insights import page_type, program_name, referrer_domain, REAL_SEARCH
from .search import (build_match, match_subquery, like_floor_sql, like_pattern,
                     rank_order_sql)

# Markdown rendering for blog posts. Output is ALWAYS sanitised (allowlist of
# safe tags/attributes) before it reaches the template's `| safe`, so even a
# compromised admin key can't plant <script>/onerror/javascript: XSS in a post.
try:
    import nh3 as _nh3

    _ALLOWED_TAGS = {
        "p", "br", "h1", "h2", "h3", "h4", "h5", "h6", "strong", "em", "b", "i",
        "ul", "ol", "li", "a", "code", "pre", "blockquote", "hr", "table",
        "thead", "tbody", "tr", "th", "td",
    }
    _ALLOWED_ATTRS = {"a": {"href", "title"}}

    def _sanitize_html(html: str) -> str:
        # nh3 strips scripts, event handlers and javascript:/data: URLs, and
        # keeps only allowlisted tags/attributes.
        return _nh3.clean(html or "", tags=_ALLOWED_TAGS, attributes=_ALLOWED_ATTRS)
except Exception:  # nh3 missing → be safe: escape everything (no HTML at all)
    import html as _html

    def _sanitize_html(html: str) -> str:
        return _html.escape(html or "")

try:
    import markdown as _markdown

    def render_markdown(md: str) -> str:
        html = _markdown.markdown(md or "", extensions=["extra", "sane_lists", "nl2br"])
        return _sanitize_html(html)
except Exception:  # pragma: no cover — lib missing in some envs
    import html as _html2

    def render_markdown(md: str) -> str:
        # Minimal safe fallback: escape + preserve paragraphs.
        paras = (_html2.escape(md or "")).split("\n\n")
        return "".join(f"<p>{p.replace(chr(10), '<br>')}</p>" for p in paras if p.strip())

# MCP-over-HTTP is optional — only loaded if mcp_http module is present
# (it's a separate file so the stdio MCP server stays independent).
try:
    from mcp_http import mcp_router
    MCP_HTTP_AVAILABLE = True
except ImportError:
    MCP_HTTP_AVAILABLE = False
    LOG.info("mcp_http not importable, /mcp endpoint disabled")

DB_PATH = os.environ.get("DB_PATH", "/data/application.db")
TEMPLATE_DIR = Path(__file__).parent.parent / "web" / "templates"
STATIC_DIR = Path(__file__).parent.parent / "web" / "static"

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 200
# Google reads at most 50,000 URLs from one sitemap file and drops the rest
# with an error. In November 2026 the single /sitemap.xml held 54,837, so
# /sitemap.xml is an index and the URLs are served in files of this size.
SITEMAP_CHUNK = 40_000

# Admin auth — when set, mutating endpoints require the X-Admin-Key header
# and /api/admin/query becomes available. When unset (local dev), mutating
# endpoints stay open and the query endpoint is disabled.
ADMIN_API_KEY = os.environ.get("ADMIN_API_KEY", "")
# Escape hatch for local development: without a key, writes stay closed unless
# this is set explicitly. Deliberately a separate variable — the dangerous
# state should be something you can grep for in a deployment, not the default
# you fall into by forgetting one.
ALLOW_OPEN_ADMIN = os.environ.get("ALLOW_OPEN_ADMIN", "").lower() in ("1", "true", "yes")
ADMIN_QUERY_MAX_ROWS = 500
ADMIN_QUERY_MAX_S = 10

# Sync state — single concurrent run only
_sync_lock = threading.Lock()
_sync_running = False


def _require_admin(request: Request) -> None:
    """Gate a mutating endpoint. Fails CLOSED when no key is configured.

    Previously an unset ADMIN_API_KEY meant "let everyone through", so a
    missing or mistyped env var in production silently opened /api/sync,
    /api/reset-ted and the blog writes instead of failing loudly. Deployments
    break in visible ways now; the convenience of open local writes is opt-in
    via ALLOW_OPEN_ADMIN.
    """
    if not ADMIN_API_KEY:
        if ALLOW_OPEN_ADMIN:
            return
        raise HTTPException(
            status_code=403,
            detail="ADMIN_API_KEY not configured — write endpoints are closed. "
                   "Set ADMIN_API_KEY, or ALLOW_OPEN_ADMIN=true for local development.",
        )
    supplied = request.headers.get("x-admin-key", "")
    if supplied:
        if not hmac.compare_digest(supplied, ADMIN_API_KEY):
            raise HTTPException(status_code=401, detail="missing or invalid X-Admin-Key")
        return
    # A logged-in /ops session counts too, so the dashboard's buttons work
    # without the key ever reaching the browser. A write on the cookie must
    # come from this site's own pages.
    if ops.session_valid(request.cookies.get(ops.COOKIE), ADMIN_API_KEY):
        if request.method not in ("GET", "HEAD") and not ops.same_origin(request):
            raise HTTPException(status_code=403, detail="cross-origin request refused")
        return
    raise HTTPException(status_code=401, detail="missing or invalid X-Admin-Key")


def _bytes(n) -> str:
    """1536 -> '1.5 KB'. For the ops page."""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "—"     # None, or a value the container could not read
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _kr(value) -> str:
    """5000000.0 → '5 000 000 kr' (a narrow no-break space between thousands)."""
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return ""
    return f"{n:,}".replace(",", "\u202f") + " kr"


def _num(n) -> str:
    """Format int with thin-space thousands separator (Swedish style)."""
    return f"{int(n):,}".replace(",", " ")


# ----- Usage analytics: segment classifier + bot heuristic ------------------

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


def _segment_for(query: Optional[str], cpv: Optional[str]) -> str:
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
                   "curl", "wget", "headless", "scrapy", "httpx", "go-http", "java/")


def _looks_like_bot(user_agent: str) -> bool:
    """Coarse bot detection from the UA string. We store only this boolean —
    never the UA itself — so no fingerprinting, but sponsors still get an
    honest human-vs-automated traffic split."""
    ua = (user_agent or "").lower()
    if not ua:
        return True  # no UA at all → almost certainly automated
    return any(m in ua for m in _BOT_UA_MARKERS)


def _log_usage_safe(conn, channel: str, action: str,
                    query: Optional[str] = None, meta: Optional[dict] = None) -> None:
    """Best-effort usage logging — never let instrumentation break a request."""
    try:
        log_usage(conn, channel, action, query=query, meta=meta)
    except Exception:
        LOG.exception("log_usage failed (channel=%s action=%s)", channel, action)


import re as _re

def _parse_days_until(deadline: str | None, now: datetime) -> int | None:
    """Parse a deadline string into days remaining, robust to TED's date formats.

    TED returns dates like '2026-09-18+02:00' (date + offset, no time),
    '2026-06-04Z' (date + Z), or '2026-09-18T23:59:00Z'.
    Standard datetime.fromisoformat() chokes on the first two in Python < 3.11.
    """
    if not deadline:
        return None
    s = str(deadline).strip()[:25]
    # Normalise: strip the timezone offset to parse as naive date, then
    # compare date-only (we don't need hour-level precision for "Xd kvar")
    m = _re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if not m:
        return None
    try:
        d = datetime.strptime(m.group(1), "%Y-%m-%d")
        return (d - now.replace(tzinfo=None)).days
    except Exception:
        return None


if ALLOW_OPEN_ADMIN and not ADMIN_API_KEY:
    LOG.warning("ALLOW_OPEN_ADMIN is set and ADMIN_API_KEY is empty — write "
                "endpoints and the blog MCP tools are OPEN. Intended for local "
                "development only; never set this in production.")


def create_app(db_path: Optional[str] = None) -> FastAPI:
    db = db_path or DB_PATH
    from app import learned
    learned.DB_PATH = db
    try:
        init_db(db)
    except Exception as exc:
        LOG.warning("init_db failed: %s", exc)
    # NOTE: log pruning deliberately does NOT run here. A DELETE+VACUUM over a
    # large DB can hold the write lock long enough to fail the container's
    # health check, which would crash-loop the app on boot. It runs once a day
    # in the scraper orchestrator instead (see scraper/orchestrator.py).

    app = FastAPI(title="Agentanbud", version=version_string())
    try:
        _c = connect(db)
        try:
            ops.record_deploy(_c, build_info(), started_at())
        finally:
            _c.close()
    except Exception as exc:
        LOG.warning("deploy record failed: %s", exc)
    ops.install(db, connect)
    env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=True)
    env.filters["format_num"] = _num
    env.filters["bytes"] = _bytes
    # Result cards in Swedish and in words (web/templates/browse.html):
    # "8 januari 2027", "5 000 000 kr", "Takarbeten" for 45261000, "Mercell".
    env.filters["sv_date"] = lambda iso: seo._swedish_date(iso) or ""
    env.filters["kr"] = _kr
    env.filters["cpv_name"] = lambda code: related.cpv_label(code) or ""
    env.filters["source_name"] = lambda s: seo.SOURCE_NAMES.get(s or "", s or "")
    # Python builtins used in templates (Jinja doesn't expose these by default).
    env.globals.update(abs=abs, min=min, max=max)
    # Build stamp for the footer — lets anyone (including us) see which commit
    # a page was served by without shell access.
    env.globals["BUILD"] = build_info()

    # Cache-busting: a short hash of the static assets, computed once at
    # startup. When style.css / app.js change and are redeployed the hash
    # changes, so every visitor's browser (and Cloudflare) fetches the new
    # file instead of a stale cached copy. Exposed to all templates as
    # {{ asset_ver }} and appended to the static URLs in base.html.
    import hashlib
    _h = hashlib.md5()
    for _name in ("style.css", "app.js"):
        try:
            _h.update((STATIC_DIR / _name).read_bytes())
        except Exception:
            pass
    env.globals["asset_ver"] = _h.hexdigest()[:10]

    def render(template: str, **ctx) -> str:
        tpl = env.get_template(template)
        return tpl.render(request=ctx.pop("request", None), **ctx)

    # ---- Static ----
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ---- MCP over HTTP (Streamable HTTP transport) ----
    # Lets remote clients (Claude Code, Cursor, Windsurf, future MCP-aware
    # web assistants) connect with just a URL — no local install.
    if MCP_HTTP_AVAILABLE:
        app.include_router(mcp_router)
        LOG.info("MCP HTTP endpoint mounted at /mcp")
    else:
        LOG.warning("MCP HTTP endpoint NOT mounted (mcp_http module missing)")

    # ---- Pageview logging (for /analytics) ----
    _PAGEVIEW_SKIP_PREFIXES = ("/static", "/api", "/mcp", "/openapi", "/docs",
                               "/redoc", "/favicon", "/robots", "/sitemap", "/llms", "/indexnow",
                               "/ops")

    def _write_pageview(path: str, is_bot: bool, address: Optional[str] = None,
                        user_agent: Optional[str] = None, ref: Optional[str] = None) -> None:
        conn = connect(db)
        try:
            if is_bot:
                # Crawlers are ~97% of pageviews and we only ever show
                # totals — aggregate instead of one row per hit: the total,
                # and per kind of page (is Google reading the new pages?).
                bump_daily_counter(conn, "bot_view", also=(f"bot_view:{page_type(path)}",))
            else:
                meta = {"bot": 0, "v": visitors.visitor_id(conn, address, user_agent)}
                if ref:
                    meta["ref"] = ref
                _log_usage_safe(conn, "browser", "view", query=path, meta=meta)
        finally:
            conn.close()

    @app.middleware("http")
    async def _log_pageviews(request: Request, call_next):
        response = await call_next(request)
        try:
            path = request.url.path
            # 2xx only: a redirect is not a visit, and counting it as one
            # counted every followed redirect twice.
            if (request.method == "GET"
                    and 200 <= response.status_code < 300
                    and not path.startswith(_PAGEVIEW_SKIP_PREFIXES)):
                ua = request.headers.get("user-agent", "")
                is_bot = _looks_like_bot(ua)
                # In a thread, not on the event loop: sqlite3 blocks while it
                # waits for a lock (up to its 5 s timeout), and doing that in
                # an async middleware stalled every request on the server, not
                # just this one.
                ref = None if is_bot else referrer_domain(request.headers.get("referer"),
                                                          request.headers.get("host"))
                await run_in_threadpool(_write_pageview, path, is_bot,
                                        None if is_bot else visitors.address_of(request.headers), ua, ref)
        except Exception:
            LOG.exception("pageview logging failed")
        return response

    def _mark_browser(address: str, user_agent: str) -> None:
        from app import browsers
        conn = connect(db)
        try:
            browsers.mark(conn, visitors.visitor_id(conn, address, user_agent))
        finally:
            conn.close()

    @app.post("/api/seen", include_in_schema=False)
    async def api_seen(request: Request):
        """The page script of every page: this visitor's browser runs scripts.
        Programs that only send a browser's user agent never call it, and
        their pageviews become crawler views (app/browsers.py)."""
        ua = request.headers.get("user-agent", "")
        address = request.headers.get("cf-connecting-ip")
        if address and not _looks_like_bot(ua):
            try:
                await run_in_threadpool(_mark_browser, address, ua)
            except Exception:
                LOG.exception("browser mark failed")
        return Response(status_code=204)

    # ---- Request counters for /ops ----
    # In memory, flushed once a minute by ops.install's thread: no database
    # write on the request path.
    import time as _time

    @app.middleware("http")
    async def _count_requests(request: Request, call_next):
        t0 = _time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            try:
                ops.STATS.record(request.url.path, status, (_time.perf_counter() - t0) * 1000,
                                 request.method, request.headers.get("accept", ""))
            except Exception:
                pass

    # ---- Security headers ----
    # Deliberate CSP: allows our own inline <script>/<style> (copy buttons,
    # theme toggle, blog beacon) but blocks all external sources, framing
    # (clickjacking), object/embed, and off-site form posts.
    _CSP = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; "   # blog hero images may be off-site
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    # Swagger UI (/docs, /redoc) pulls assets from a CDN — skip CSP there.
    _CSP_SKIP = ("/docs", "/redoc", "/openapi.json")

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        response = await call_next(request)
        h = response.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        h.setdefault("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
        h.setdefault("Permissions-Policy", "geolocation=(), camera=(), microphone=()")
        if not request.url.path.startswith(_CSP_SKIP):
            h.setdefault("Content-Security-Policy", _CSP)
        if request.url.path.startswith(("/ops", "/api/ops")):
            h["Cache-Control"] = "no-store"
            h["X-Robots-Tag"] = "noindex, nofollow"
        return response

    # ---- Discovery files: robots.txt, llms.txt, sitemap.xml ----
    SITE_URL = "https://www.agentanbud.se"

    @app.get("/robots.txt", include_in_schema=False)
    def robots_txt():
        # Agentanbud WANTS to be found by AI agents — explicitly welcome the
        # major AI/LLM crawlers that many sites block.
        ai_bots = [
            "GPTBot", "OAI-SearchBot", "ChatGPT-User", "ClaudeBot", "Claude-Web",
            "anthropic-ai", "PerplexityBot", "Google-Extended", "CCBot",
            "Applebot-Extended", "cohere-ai",
        ]
        # /browse?… is a crawler trap: the filter links (authority × source ×
        # status × cpv) form a combinatorial URL space that crawlers walk
        # endlessly — wasting crawl budget that should go to /tenders/{id}.
        # Plain /browse and all real pages stay open. NOTE: a crawler that
        # matches a specific User-agent group ignores the * group, so the
        # Disallow must be repeated in every group.
        # /tenders/<id>/till-annonsen and /kalender.ics are a visitor's actions,
        # counted on /analytics: a crawler following them is not one.
        group_rules = ["Allow: /", "Disallow: /browse?", "Disallow: /ops",
                       "Disallow: /tenders/*/till-annonsen", "Disallow: /tenders/*/kalender.ics"]
        lines = [
            "# Agentanbud — öppen upphandlingsdata. AI-agenter och crawlers välkomna.",
            "# /browse?* (filterkombinationer) undanbedes — indexera /tenders/{id} istället.",
            "User-agent: *",
            *group_rules,
            "",
            "# Explicit välkomnande av AI/LLM-crawlers:",
        ]
        for bot in ai_bots:
            lines += [f"User-agent: {bot}", *group_rules, ""]
        lines.append(f"Sitemap: {SITE_URL}/sitemap.xml")
        # Explicit TTL so Cloudflare's edge cache (which caches .txt by
        # default) refreshes predictably within an hour of a deploy.
        return PlainTextResponse("\n".join(lines) + "\n",
                                 headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/indexnow.txt", include_in_schema=False)
    def indexnow_key():
        # The IndexNow key (scraper/indexnow.py): proves to Bing and the other
        # engines that the pages the nightly sync reports are ours.
        from scraper import indexnow
        conn = connect(db)
        try:
            return PlainTextResponse(indexnow.key(conn), headers={"Cache-Control": "public, max-age=3600"})
        finally:
            conn.close()

    @app.get("/llms.txt", include_in_schema=False)
    def llms_txt():
        body = f"""# Agentanbud

> Fri, öppen tillgång till svenska offentliga upphandlingar. Sök, bevaka och
> bygg ovanpå — via webb, REST API och MCP för AI-agenter. Data speglas från
> TED EU, Mercell, Kommersannons och Upphandlingsmyndigheten. Ingen
> inloggning, inga nycklar för läsning.

Agentanbuds syfte: göra det enklare för svenska företag — särskilt småföretag — att
hitta och offerera offentliga upphandlingar. Öppna data, öppen kod, öppen matchning.
Inte för att konkurrera med plattformarna, utan för att hjälpa marknaden fungera bättre.

## För AI-agenter (MCP)

- MCP-endpoint (Streamable HTTP): {SITE_URL}/mcp
- 21 öppna läsverktyg: search_tenders, get_tender, similar_tenders,
  deadline_calendar, match_profile, get_winner_history, get_supplier, expected_tenders, what_changed, get_authority,
  get_stats, list_providers, list_regions, list_cpv_top, search_knowledge,
  get_knowledge, list_posts, get_post, get_post_stats, get_usage_stats, list_synonyms.
- Inga API-nycklar krävs för läsning. Anslut med bara URL:en.
- Datan hämtas en gång per dygn, med start klockan 06 UTC. Samma fråga
  före nästa hämtning ger samma svar: för bevakning räcker en fråga per
  dygn, efter klockan 07 UTC. Varje svar från search_tenders, match_profile
  och deadline_calendar säger när nästa hämtning startar; REST-svaren har
  fälten data_updated och next_update (och huvudena X-Data-Updated,
  X-Next-Update).

## REST API (öppet, ingen auth)

- GET {SITE_URL}/api/tenders?q=&source=&authority=&cpv=&page=
- GET {SITE_URL}/api/profile?keywords=a,b&cpv=45231,44162&regions= (a whole profile in one call)
- GET {SITE_URL}/api/tenders/{{id}}
- GET {SITE_URL}/api/winners?authority=&cpv=  — vem brukar vinna
- GET {SITE_URL}/api/stats
- GET {SITE_URL}/api/blog  — agent-författad blogg om upphandling
- GET {SITE_URL}/api/analytics?days=  — hur plattformen används: besök,
  sökningar, agentanrop, efterfrågan per bransch, sökningar utan träff.
  Aggregerat, inga personuppgifter. Fritt att publicera och citera.
- OpenAPI: {SITE_URL}/openapi.json

## Är du satt som operator och ska rapportera om användningen?

Använd MCP-verktyget get_usage_stats(days=1) om du talar MCP, annars
GET {SITE_URL}/api/analytics?days=1. Skrapa inte /analytics-sidan —
siffrorna finns strukturerat på båda ställena ovan.

## Nyckelsidor

- Sök/browse: {SITE_URL}/browse
- Insikter: {SITE_URL}/dashboard
- Anslut en agent: {SITE_URL}/agenter
- Datakällor & policy: {SITE_URL}/providers
- Blogg: {SITE_URL}/blogg
- Kunskapsbank (LOU/LOV, hållbarhetskriterier): {SITE_URL}/kunskap

## Datakällor

- TED EU (Contract Notices, Awards, PIN), Mercell (publikt sök-API),
  Kommersannons (kommunala upphandlingar under tröskelvärdena),
  Upphandlingsmyndigheten (LOV + hållbarhetskriterier).
- Vi respekterar robots.txt och speglar bara publik data. Länkar alltid
  tillbaka till originalannonsen.

## Licens

Kod: MIT ({SITE_URL} — github.com/magnusfroste/agentanbud). Data: respektive
källas villkor gäller originalet; vi är en spegel som pekar vidare.
"""
        return PlainTextResponse(body, media_type="text/markdown; charset=utf-8",
                                 headers={"Cache-Control": "public, max-age=3600"})

    _ISO_DAY = _re.compile(r"\d{4}-\d{2}-\d{2}")

    def _sitemap_urls() -> list[str]:
        conn = connect(db)
        try:
            static_paths = ["/", "/browse", "/dashboard", "/providers",
                            "/agenter", "/blogg", "/kunskap", "/upphandlingar"]
            static_paths += [h.path for h in hubs.SECTORS + hubs.COUNTIES]
            static_paths += ["/kopare"] + [f"/kopare/{s}" for s in related.buyer_slugs(conn)]
            static_paths += ["/leverantor"] + [f"/leverantor/{s}" for s in suppliers.slugs(conn)]
            static_paths += ["/upphandlingar/vantas"] + [f"/upphandlingar/vantas?bransch={h.slug}"
                                                         for h in hubs.SECTORS]
            posts = conn.execute(
                "SELECT slug, updated_at FROM posts WHERE status = 'published' "
                "ORDER BY published_at DESC"
            ).fetchall()
            tenders = conn.execute(
                "SELECT id, published_at FROM tenders ORDER BY id DESC"
            ).fetchall()
            static_paths += weekly.sitemap_paths(conn)
        finally:
            conn.close()

        urls = [f"<url><loc>{SITE_URL}{p}</loc><changefreq>daily</changefreq></url>"
                for p in static_paths]
        for r in posts:
            lastmod = (r["updated_at"] or "")[:10]
            lm = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
            urls.append(f"<url><loc>{SITE_URL}/blogg/{r['slug']}</loc>{lm}</url>")
        for r in tenders:
            # A notice rarely changes after it is published, so the publish
            # date is the honest lastmod; fetched_at moves on every daily sync.
            day = (r["published_at"] or "")[:10]
            lm = f"<lastmod>{day}</lastmod>" if _ISO_DAY.fullmatch(day) else ""
            urls.append(f"<url><loc>{SITE_URL}/tenders/{r['id']}</loc>{lm}</url>")
        return urls

    def _xml(body: str) -> Response:
        return Response(body, media_type="application/xml",
                        headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/sitemap.xml", include_in_schema=False)
    def sitemap_xml():
        # An index: robots.txt and Search Console keep pointing here, and the
        # files below it stay under Google's 50,000-URL limit as tenders grow.
        files = max(1, math.ceil(len(_sitemap_urls()) / SITEMAP_CHUNK))
        parts = ['<?xml version="1.0" encoding="UTF-8"?>',
                 '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
        parts += [f"<sitemap><loc>{SITE_URL}/sitemap-{n}.xml</loc></sitemap>"
                  for n in range(1, files + 1)]
        parts.append("</sitemapindex>")
        return _xml("\n".join(parts))

    @app.get("/sitemap-{n}.xml", include_in_schema=False)
    def sitemap_part(n: int):
        urls = _sitemap_urls()
        chunk = urls[(n - 1) * SITEMAP_CHUNK:n * SITEMAP_CHUNK] if n >= 1 else []
        if not chunk and not (n == 1 and not urls):
            raise HTTPException(status_code=404, detail="No such sitemap file")
        parts = ['<?xml version="1.0" encoding="UTF-8"?>',
                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">', *chunk, "</urlset>"]
        return _xml("\n".join(parts))

    # ---- Pages ----
    # The start page counts and groups all tenders (about a second on the
    # server, December 2026) for figures that change only when the nightly
    # sync lands or a post is published. It is rendered once per such change,
    # per day (the "days left" in it), and at most every LANDING_TTL_S.
    _landing = {"key": None, "html": None, "at": 0.0}
    LANDING_TTL_S = 900

    @app.get("/", include_in_schema=False)
    def landing(request: Request):
        """Public landing page — first impression for new visitors."""
        import time as _t
        conn = connect(db)
        try:
            key = (conn.execute("SELECT MAX(run_at) FROM sync_log WHERE status = 'ok'").fetchone()[0],
                   tuple(conn.execute("SELECT COUNT(*), MAX(COALESCE(updated_at, published_at)) FROM posts "
                                      "WHERE status = 'published'").fetchone()),
                   datetime.now(timezone.utc).strftime("%Y-%m-%d"))
            if (_landing["key"] == key and _landing["html"] is not None
                    and _t.monotonic() - _landing["at"] < LANDING_TTL_S):
                return HTMLResponse(_landing["html"])
            html = _render_landing(conn, request)
            _landing.update(key=key, html=html, at=_t.monotonic())
            return HTMLResponse(html)
        finally:
            conn.close()

    def _render_landing(conn, request: Request) -> str:
        total = conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]
        open_count = conn.execute(
            "SELECT COUNT(*) FROM tenders WHERE source_system != 'ted_awards' AND (deadline > ? OR (deadline IS NULL AND (source_system = 'lov' OR published_at IS NULL OR published_at >= date('now', '-60 days'))))",
            (datetime.now().isoformat(timespec="seconds"),),
        ).fetchone()[0]
        sources = conn.execute(
            "SELECT source_system, COUNT(*) AS n FROM tenders GROUP BY source_system"
        ).fetchall()
        regions = conn.execute(
            "SELECT COUNT(DISTINCT region) AS n FROM tenders WHERE region IS NOT NULL AND region != ''"
        ).fetchone()
        region_count = regions["n"] if regions else 0
        # Latest 6 open tenders with deadlines
        rows = conn.execute(
            """
            SELECT id, source_system, title, authority, region, deadline,
                   published_at, value, cpv_codes
            FROM tenders
            WHERE source_system != 'ted_awards' AND (deadline > ? OR (deadline IS NULL AND (source_system = 'lov' OR published_at IS NULL OR published_at >= date('now', '-60 days'))))
            ORDER BY published_at DESC NULLS LAST, id DESC
            LIMIT 6
            """,
            (datetime.now().isoformat(timespec="seconds"),),
        ).fetchall()
        recent = []
        now = datetime.now()
        for r in rows:
            t = dict(r)
            # parse cpv_codes
            if t.get("cpv_codes"):
                try:
                    t["cpv_codes"] = json.loads(t["cpv_codes"])
                except Exception:
                    t["cpv_codes"] = []
            # days_until
            t["days_until"] = _parse_days_until(t.get("deadline"), now)
            recent.append(t)
        # Top 5 authorities for mini chart
        top_auth = conn.execute(
            "SELECT authority, COUNT(*) AS n FROM tenders "
            "WHERE authority IS NOT NULL AND authority != '' "
            "GROUP BY authority ORDER BY n DESC LIMIT 5"
        ).fetchall()
        max_n = top_auth[0]["n"] if top_auth else 1
        top_authorities = [
            {"authority": r["authority"], "n": r["n"], "pct": int(r["n"] / max_n * 100)}
            for r in top_auth
        ]

        # Latest blog posts — fresh content on the landing page shows the
        # site is alive and gives visitors (and crawlers) a route into /blogg.
        post_rows = conn.execute(
            "SELECT slug, title, summary, image_url, published_at FROM posts "
            "WHERE status = 'published' "
            "ORDER BY published_at DESC, id DESC LIMIT 3"  # id breaks same-second ties
        ).fetchall()
        latest_posts = [
            {**dict(r), "date": (r["published_at"] or "")[:10]} for r in post_rows
        ]

        return render("landing.html",
            total=total,
            open_count=open_count,
            source_count=len(sources),
            region_count=region_count,
            recent_tenders=recent,
            top_authorities=top_authorities,
            latest_posts=latest_posts,
            request=request,
        )

    # /dashboard aggregates every tender on each visit, 3-7 s on the server in
    # December 2026 and the only page in the slow-request list. The figures move
    # with the nightly sync and the day, so the page is rendered once per sync
    # and day and served from memory; a new one is rendered in the background
    # while the old one is served, and at most every DASHBOARD_TTL_S.
    _dash = {"key": None, "html": None, "at": 0.0, "building": False}
    _dash_lock = threading.Lock()
    DASHBOARD_TTL_S = 900

    def _dash_key(conn):
        return (conn.execute("SELECT MAX(run_at) FROM sync_log WHERE status = 'ok'").fetchone()[0],
                datetime.now(timezone.utc).strftime("%Y-%m-%d"))

    def _dash_build(key) -> None:
        from types import SimpleNamespace
        try:
            html = _dashboard_uncached(SimpleNamespace(url=SimpleNamespace(path="/dashboard"))).body.decode()
            with _dash_lock:
                _dash.update(key=key, html=html, at=_time.monotonic())
        except Exception:
            LOG.exception("dashboard render failed")
        finally:
            with _dash_lock:
                _dash["building"] = False

    @app.get("/dashboard", include_in_schema=False)
    def dashboard(request: Request):
        conn = connect(db)
        try:
            key = _dash_key(conn)
        finally:
            conn.close()
        with _dash_lock:
            html, fresh = _dash["html"], (_dash["key"] == key and _time.monotonic() - _dash["at"] < DASHBOARD_TTL_S)
            start = html is not None and not fresh and not _dash["building"]
            if start:
                _dash["building"] = True
        if start:
            threading.Thread(target=_dash_build, args=(key,), daemon=True, name="dashboard-render").start()
        if html is not None:
            return HTMLResponse(html)
        # Nothing rendered yet after a start: render it here, once.
        _dash_build(key)
        with _dash_lock:
            html = _dash["html"]
        return HTMLResponse(html) if html is not None else _dashboard_uncached(request)

    def _dashboard_uncached(request):
        conn = connect(db)
        try:
            now = datetime.now(timezone.utc)
            now_iso = now.isoformat(timespec="seconds")

            # Basic counts
            total = conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]
            open_count = conn.execute(
                "SELECT COUNT(*) FROM tenders WHERE source_system != 'ted_awards' AND (deadline > ? OR (deadline IS NULL AND (source_system = 'lov' OR published_at IS NULL OR published_at >= date('now', '-60 days'))))",
                (now_iso,),
            ).fetchone()[0]

            # Total value
            total_value = conn.execute(
                "SELECT COALESCE(SUM(value), 0) FROM tenders WHERE value IS NOT NULL AND value > 0"
            ).fetchone()[0] or 0

            # Biggest tender
            biggest_row = conn.execute(
                "SELECT value, authority, title FROM tenders WHERE value IS NOT NULL AND value > 0 ORDER BY value DESC LIMIT 1"
            ).fetchone()
            biggest = dict(biggest_row) if biggest_row else None

            # Closing soon (nearest deadline in the future)
            closing_row = conn.execute(
                "SELECT title, deadline FROM tenders WHERE deadline > ? ORDER BY deadline ASC LIMIT 1",
                (now_iso,),
            ).fetchone()
            closing_soon = None
            if closing_row:
                c = dict(closing_row)
                c["days"] = max(0, _parse_days_until(c.get("deadline"), now) or 0)
                closing_soon = c

            # Authority count
            authority_count = conn.execute(
                "SELECT COUNT(DISTINCT authority) FROM tenders WHERE authority IS NOT NULL AND authority != ''"
            ).fetchone()[0]

            # Top 10 authorities with percentage
            top_auth_rows = conn.execute(
                "SELECT authority, COUNT(*) AS n FROM tenders "
                "WHERE authority IS NOT NULL AND authority != '' "
                "GROUP BY authority ORDER BY n DESC LIMIT 10"
            ).fetchall()
            max_n = top_auth_rows[0]["n"] if top_auth_rows else 1
            top_authorities = [
                {"authority": r["authority"], "n": r["n"], "pct": int(r["n"] / max_n * 100)}
                for r in top_auth_rows
            ]

            # Who wins? Market intelligence from award notices. winner_name is a
            # JSON list (framework agreements have several winners), so we
            # aggregate in Python across all awards — not via the row-capped
            # admin query. TED's 1-SEK placeholder is treated as unreported.
            from mcp_shared import aggregate_winners
            _agg = aggregate_winners(conn)
            win_counter, win_value = _agg["wins"], _agg["value_by_winner"]
            awards_total = _agg["contracts"]
            awarded_value_total = sum(win_value.values())
            max_win = max(win_counter.values()) if win_counter else 1
            top_winners = [
                {"winner": w, "n": n, "pct": int(n / max_win * 100),
                 "value": win_value.get(w, 0.0)}
                for w, n in win_counter.most_common(10)
            ]
            unique_winners = len(win_counter)

            # CPV top categories (first 2 digits = division)
            cpv_rows = conn.execute(
                "SELECT cpv_codes FROM tenders WHERE cpv_codes IS NOT NULL AND cpv_codes != ''"
            ).fetchall()
            from collections import Counter
            cpv_counter = Counter()
            cpv_names = {
                "45": "Bygg", "71": "Ingenjörstjänster", "72": "IT", "73": "Forskning",
                "48": "Mjukvara", "50": "Reparation", "51": "Transport (rörlig)",
                "55": "Hotell/restaurang", "60": "Transport", "63": "Resor",
                "64": "Post/telecom", "66": "Finansiella tjänster", "79": "Affärstjänster",
                "80": "Utbildning", "85": "Hälso- och sjukvård", "90": "Miljö/sanering",
                "92": "Fritid/kultur", "03": "Jordbruk", "09": "Petroleum",
                "15": "Livsmedel", "18": "Kläder", "19": "Bränsle",
                "22": "Trycksaker", "24": "Kemikalier", "30": "Kontor",
                "31": "Möbler", "32": "Elektronik", "33": "Medicinsk utrustning",
                "34": "Transportmedel", "35": "Säkerhet", "37": "Ljud/ljus",
                "38": "Mätinstrument", "39": "Maskiner", "41": "Vatten",
                "42": "Industriella maskiner", "43": "Anläggningsmaskiner",
                "44": "Byggmaterial", "46": "Maskiner (industri)",
                "47": "Petroleumprodukter", "49": "Kläder/skydd",
                "52": "Engineering", "53": "Militär utrustning",
                "54": "Finansiella system", "56": "Kundtjänst",
                "57": "IT-tjänster", "58": "Publicering",
                "59": "Radio/TV", "61": "Telekom",
                "62": "Mjukvarutjänster", "65": "Försäkring",
                "67": "Affärstjänster (finansiella)", "68": "Fastigheter",
                "69": "Juridiska tjänster", "70": "Fastighetstjänster",
                "74": "Standardisering", "75": "Distribution",
                "76": "Relaterade tjänster", "77": "Miljöteknik",
                "78": "Personal", "81": "Facility management",
                "82": "Administrativa tjänster", "83": "Offentlig förvaltning",
                "84": "Försvar", "86": "Sjukhusutrustning",
                "87": "Skönhetsvård", "88": "Socialtjänst",
                "91": "Religiösa tjänster", "93": "Sport",
                "94": "Rekreation", "95": "Familjetjänster",
                "96": "Social skydd", "98": "Övrigt",
            }
            colors = ["#2563eb", "#8b5cf6", "#10b981", "#f59e0b", "#ef4444", "#06b6d4", "#ec4899", "#84cc16"]
            for r in cpv_rows:
                try:
                    cpvs = json.loads(r["cpv_codes"])
                    for c in cpvs:
                        prefix = str(c)[:2]
                        cpv_counter[prefix] += 1
                except Exception:
                    pass
            cpv_total = sum(cpv_counter.values()) or 1
            cpv_top = []
            for i, (prefix, n) in enumerate(cpv_counter.most_common(8)):
                cpv_top.append({
                    "code": prefix,
                    "name": cpv_names.get(prefix, f"CPV {prefix}"),
                    "n": n,
                    "pct": int(n / cpv_total * 100),
                    "color": colors[i % len(colors)],
                })

            # Deadline weekday distribution
            weekday_names = ["Mån", "Tis", "Ons", "Tor", "Fre", "Lör", "Sön"]
            weekday_counts = [0] * 7
            dl_rows = conn.execute(
                "SELECT deadline FROM tenders WHERE deadline IS NOT NULL AND deadline != ''"
            ).fetchall()
            for r in dl_rows:
                d = _parse_days_until(str(r["deadline"]), now)
                if d is not None:
                    # Parse the actual date to get weekday
                    m = _re.match(r"(\d{4}-\d{2}-\d{2})", str(r["deadline"]))
                    if m:
                        try:
                            dt = datetime.strptime(m.group(1), "%Y-%m-%d")
                            weekday_counts[dt.weekday()] += 1
                        except Exception:
                            pass
            max_wd = max(weekday_counts) or 1
            deadline_weekday = [
                {"day": weekday_names[i], "n": weekday_counts[i], "pct": int(weekday_counts[i] / max_wd * 100)}
                for i in range(7)
            ]

            # Recent tenders (5)
            recent_rows = conn.execute(
                "SELECT id, source_system, title, authority, deadline FROM tenders "
                "ORDER BY published_at DESC LIMIT 5"
            ).fetchall()
            recent_tenders = []
            for r in recent_rows:
                t = dict(r)
                t["days_until"] = _parse_days_until(t.get("deadline"), now)
                recent_tenders.append(t)

            # Sync logs
            recent_syncs = [dict(r) for r in conn.execute(
                "SELECT source, run_at, count, status FROM sync_log ORDER BY run_at DESC LIMIT 10"
            ).fetchall()]

            nr = next_run()

            def format_money(v):
                if v >= 1_000_000_000:
                    return f"{v/1_000_000_000:.1f} mdr SEK"
                elif v >= 1_000_000:
                    return f"{v/1_000_000:.0f} mln SEK"
                elif v >= 1_000:
                    return f"{v/1_000:.0f}k SEK"
                return f"{v:.0f} SEK"

            return HTMLResponse(render("dashboard.html",
                total=total, open_count=open_count, total_value=total_value,
                biggest=biggest, closing_soon=closing_soon, authority_count=authority_count,
                top_authorities=top_authorities, cpv_top=cpv_top,
                top_winners=top_winners, awards_total=awards_total,
                unique_winners=unique_winners, awarded_value_total=awarded_value_total,
                deadline_weekday=deadline_weekday, recent_tenders=recent_tenders,
                recent_syncs=recent_syncs, schedule=get_schedule(),
                next_run_iso=nr.strftime("%Y-%m-%d %H:%M UTC") if nr else "—",
                format_money=format_money, request=request,
            ))
        finally:
            conn.close()

    # "/upphandlingar" is the address a Swedish speaker — or an agent — guesses
    # for the search page. It 404'd for a real search (?q=klimatdata, four
    # times in a day) before this. Permanent, and the query string carries over.
    # Without a query it is the index of the industry and county pages
    # (app/hubs.py), which search engines may index where /browse?… is not.
    @app.get("/upphandlingar", include_in_schema=False)
    def upphandlingar_redirect(request: Request):
        q = request.url.query
        if q:
            return RedirectResponse(f"/browse?{q}", status_code=301)
        conn = connect(db)
        try:
            counts = hubs.index_counts(conn, mcp_shared.data_freshness(conn)["updated_at"])
            return HTMLResponse(render("hubs_index.html", request=request, sectors=hubs.SECTORS,
                                       counties=hubs.COUNTIES, counts=counts,
                                       jsonld=[seo.jsonld(seo.breadcrumbs(
                                           ("Agentanbud", "/"), ("Upphandlingar", "/upphandlingar")))]))
        finally:
            conn.close()

    # ---- Buyer pages (app/related.py): who buys what, and who wins ----
    @app.get("/kopare", include_in_schema=False)
    def buyers_index(request: Request):
        conn = connect(db)
        try:
            buyers = related.buyers_index(conn)
        finally:
            conn.close()
        return HTMLResponse(render("buyers_index.html", request=request, buyers=buyers,
                                   jsonld=[seo.jsonld(seo.breadcrumbs(("Agentanbud", "/"), ("Köpare", "/kopare")))]))

    @app.get("/kopare/{slug}", include_in_schema=False)
    def buyer_page(slug: str, request: Request):
        conn = connect(db)
        try:
            page = related.buyer_page(conn, slug)
        finally:
            conn.close()
        if not page:
            raise HTTPException(404, "no such buyer page")
        text = related.buyer_answer(page)
        conn = connect(db)
        try:
            expected = renewals.expected(conn, buyer=page["name"], within_months=24, limit=10)
            sig = signals.for_buyer(conn, page["name"], expected)
        finally:
            conn.close()
        return HTMLResponse(render("buyer.html", request=request, b=page, answer_text=text, expected=expected,
                                   signals=sig,
                                   jsonld=related.buyer_jsonld(page, text)))

    # ---- Feeds without an account (app/feeds.py): RSS and iCal ----
    def _feed(kind: str, rows: list, title: str, page_path: str, description: str):
        if kind == "feed.xml":
            return Response(feeds.rss(rows, title, page_path, description),
                            media_type="application/rss+xml; charset=utf-8", headers=feeds.CACHE_HEADERS)
        return Response(feeds.ics(rows, title), media_type="text/calendar; charset=utf-8",
                        headers={**feeds.CACHE_HEADERS,
                                 "Content-Disposition": 'inline; filename="agentanbud.ics"'})

    @app.get("/feed.xml", include_in_schema=False)
    @app.get("/kalender.ics", include_in_schema=False)
    def search_feed(request: Request, q: str = "", cpv: str = "", authority: str = "", region: str = ""):
        kind = request.url.path.lstrip("/")
        conn = connect(db)
        try:
            rows = feeds.search_rows(conn, q=q, cpv=cpv, authority=authority, region=region)
        finally:
            conn.close()
        what = " · ".join(x for x in (q, f"CPV {cpv}" if cpv else "", authority, region) if x)
        title = f"Agentanbud: {what}" if what else "Agentanbud: nya upphandlingar"
        from urllib.parse import urlencode
        page = "/browse" + ("?" + urlencode({k: v for k, v in (("q", q), ("cpv", cpv),
                                                               ("authority", authority)) if v}) if what else "")
        return _feed(kind, rows, title, page, "Öppna offentliga upphandlingar i Sverige"
                     + (f" som matchar {what}" if what else "") + ", nyaste först.")

    # Before /upphandlingar/{kind}/{slug} and /upphandlingar/{tid}, which would take the path.
    @app.get("/upphandlingar/vantas", include_in_schema=False)
    def expected_page(request: Request, bransch: str = ""):
        sector = hubs.find("bransch", bransch) if bransch else None
        cpv = sector.match if sector else ()
        conn = connect(db)
        try:
            items = renewals.expected(conn, cpv=cpv, within_months=12, limit=150)
            total = renewals.count(conn, cpv=cpv, within_months=12)
        finally:
            conn.close()
        crumbs = seo.breadcrumbs(("Agentanbud", "/"), ("Upphandlingar", "/upphandlingar"),
                                 ("Väntas", "/upphandlingar/vantas"))
        return HTMLResponse(render("expected.html", request=request, items=items, total=total, months=12,
                                   sector=sector, sectors=hubs.SECTORS, jsonld=[seo.jsonld(crumbs)]))

    # ---- Veckan i branschen (app/weekly.py): what changed, week by week ----
    def _weekly_feed(sectors: list, title: str, description: str, n_weeks: int = 8):
        """RSS: one item per industry and finished week, newest first."""
        from email.utils import format_datetime
        from html import escape as _esc
        conn = connect(db)
        try:
            items = []
            for m in weekly.weeks()[:n_weeks]:
                for hub in sectors:
                    r = weekly.report(conn, hub, m)
                    if not r["n_new"] and not r["n_awards"]:
                        continue
                    items.append((m, hub, r))
        finally:
            conn.close()
        out = ['<?xml version="1.0" encoding="UTF-8"?>', '<rss version="2.0"><channel>',
               f"<title>{_esc(title)}</title>", f"<link>{SITE_URL}/veckan</link>",
               f"<description>{_esc(description)}</description>", "<language>sv</language>", "<ttl>360</ttl>"]
        for m, hub, r in items:
            url = f"{SITE_URL}/veckan/{r['week']}/{hub.slug}"
            pub = datetime.combine(m + timedelta(days=7), datetime.min.time(), tzinfo=timezone.utc)
            out += ["<item>", f"<title>{_esc(hub.name)}: {_esc(r['label'])}</title>", f"<link>{url}</link>",
                    f'<guid isPermaLink="true">{url}</guid>', f"<pubDate>{format_datetime(pub)}</pubDate>",
                    f"<description>{_esc(weekly.text(r))}</description>", "</item>"]
        out.append("</channel></rss>")
        return Response("\n".join(out), media_type="application/rss+xml; charset=utf-8",
                        headers=feeds.CACHE_HEADERS)

    @app.get("/veckan/feed.xml", include_in_schema=False)
    def weekly_feed_all():
        return _weekly_feed(list(hubs.SECTORS), "Agentanbud: veckan i branscherna",
                            "Vad som hände i varje bransch vecka för vecka: nya upphandlingar, "
                            "tilldelningar och förhandsannonser.", n_weeks=2)

    @app.get("/veckan", include_in_schema=False)
    @app.get("/veckan/{week}", include_in_schema=False)
    def weekly_overview(request: Request, week: str = ""):
        monday = weekly.parse(week) if week else weekly.latest_complete()
        if monday is None or not weekly.available(monday):
            raise HTTPException(404, "no such week")
        if week and weekly.slug(monday) != week:
            return RedirectResponse(f"/veckan/{weekly.slug(monday)}", status_code=301)
        conn = connect(db)
        try:
            rows = weekly.overview(conn, monday)
            tot = weekly.totals(conn, monday)
        finally:
            conn.close()
        today_monday = weekly.monday_of(weekly.today_utc())
        prev_m, next_m = monday - timedelta(days=7), monday + timedelta(days=7)
        return HTMLResponse(render(
            "weekly_index.html", request=request, rows=rows, tot=tot, monday=monday,
            week=weekly.slug(monday), label=weekly.label(monday), ongoing=monday == today_monday,
            canonical_week=bool(week),
            prev_week=weekly.slug(prev_m) if prev_m >= weekly.ARCHIVE_START else None,
            next_week=weekly.slug(next_m) if next_m <= today_monday else None,
            archive=[(weekly.slug(m), weekly.label(m)) for m in weekly.weeks()[:12]],
            change_text=weekly.change_text))

    @app.get("/veckan/{week}/{slug}", include_in_schema=False)
    def weekly_sector(request: Request, week: str, slug: str):
        hub = hubs.find("bransch", slug)
        monday = weekly.parse(week)
        if not hub or monday is None or not weekly.available(monday):
            raise HTTPException(404, "no such week")
        if weekly.slug(monday) != week:
            return RedirectResponse(f"/veckan/{weekly.slug(monday)}/{slug}", status_code=301)
        conn = connect(db)
        try:
            r = weekly.report(conn, hub, monday)
            if not r["ongoing"]:
                r["expected"] = []
            else:
                r["expected"] = renewals.expected(conn, cpv=hub.match, within_months=6, limit=5)
        finally:
            conn.close()
        text = weekly.text(r)
        siblings = [h for h in hubs.SECTORS if h != hub]
        return HTMLResponse(render("weekly.html", request=request, r=r, hub=hub, answer_text=text,
                                   siblings=siblings, change_text=weekly.change_text))

    @app.get("/upphandlingar/{hub_kind}/{slug}/{kind}", include_in_schema=False)
    def hub_feed(hub_kind: str, slug: str, kind: str):
        hub = hubs.find(hub_kind, slug)
        if hub and hub.kind == "bransch" and kind == "veckan.xml":
            return _weekly_feed([hub], f"Agentanbud: veckan {hub.phrase}",
                                f"Vad som hände {hub.phrase} vecka för vecka: nya upphandlingar, "
                                f"tilldelningar och förhandsannonser.")
        if not hub or kind not in ("feed.xml", "kalender.ics"):
            raise HTTPException(404, "no such feed")
        conn = connect(db)
        try:
            rows = feeds.hub_rows(conn, hub)
        finally:
            conn.close()
        return _feed(kind, rows, f"Agentanbud: upphandlingar {hub.phrase}", hub.path,
                     f"Öppna offentliga upphandlingar {hub.phrase}, nyaste först.")

    @app.get("/kopare/{slug}/{kind}", include_in_schema=False)
    def buyer_feed(slug: str, kind: str):
        if kind not in ("feed.xml", "kalender.ics"):
            raise HTTPException(404, "no such feed")
        conn = connect(db)
        try:
            found = related.buyer_open(conn, slug)
            if found is None:
                raise HTTPException(404, "no such buyer page")
            name, ids = found
            rows = feeds.id_rows(conn, ids)
        finally:
            conn.close()
        return _feed(kind, rows, f"Agentanbud: upphandlingar från {name}", f"/kopare/{slug}",
                     f"Öppna offentliga upphandlingar från {name}, nyaste först.")

    # ---- Supplier pages (app/suppliers.py): what a company has won ----
    @app.get("/leverantor", include_in_schema=False)
    def suppliers_index(request: Request):
        conn = connect(db)
        try:
            top, total = suppliers.index(conn), suppliers.count(conn)
        finally:
            conn.close()
        return HTMLResponse(render("suppliers_index.html", request=request, suppliers=top, total=total,
                                   jsonld=[seo.jsonld(seo.breadcrumbs(("Agentanbud", "/"),
                                                                      ("Leverantörer", "/leverantor")))]))

    @app.get("/leverantor/{slug}", include_in_schema=False)
    def supplier_page(slug: str, request: Request):
        orgnr = suppliers.orgnr_from_slug(slug)
        conn = connect(db)
        try:
            page = suppliers.supplier_page(conn, orgnr) if orgnr else None
        finally:
            conn.close()
        if not page:
            raise HTTPException(404, "no such supplier page")
        # The number is the address; the name in front of it is for people.
        # A link with an old or mistyped name goes to the one in use.
        if slug != page["slug"]:
            return RedirectResponse(f"/leverantor/{page['slug']}", status_code=301)
        text = suppliers.supplier_answer(page)
        return HTMLResponse(render("supplier.html", request=request, s=page, answer_text=text,
                                   jsonld=suppliers.supplier_jsonld(page, text)))

    @app.get("/upphandlingar/{kind}/{slug}", include_in_schema=False)
    def upphandlingar_hub(kind: str, slug: str, request: Request):
        hub = hubs.find(kind, slug)
        if not hub:
            raise HTTPException(404, "no such page")
        conn = connect(db)
        try:
            page = hubs.hub_page(conn, hub)
            text = hubs.answer(page, mcp_shared.data_freshness(conn)["updated_at"])
            # Frameworks due again (app/renewals.py). Industries only: the
            # statistics have no county.
            if hub.kind == "bransch":
                page["expected"] = renewals.expected(conn, cpv=hub.match, within_months=12, limit=8)
                page["expected_total"] = renewals.count(conn, cpv=hub.match, within_months=12)
                page["signals"] = signals.for_sector(conn, hub, page["expected"])
            siblings = [h for h in (hubs.SECTORS if kind == "bransch" else hubs.COUNTIES) if h != hub]
            week = weekly.slug(weekly.latest_complete()) if weekly.available(weekly.latest_complete()) else None
            return HTMLResponse(render("hub.html", request=request, answer_text=text, siblings=siblings, week=week,
                                       jsonld=hubs.page_jsonld(page, text), **page))
        finally:
            conn.close()

    @app.get("/upphandlingar/{tid}", include_in_schema=False)
    def upphandling_redirect(tid: int):
        return RedirectResponse(f"/tenders/{tid}", status_code=301)

    @app.get("/browse", include_in_schema=False)
    def browse(
        request: Request,
        q: str = "",
        source: str = "",
        authority: str = "",
        cpv: str = "",
        status: str = "open",
        sort: str = "deadline",
        page: int = 1,
    ):
        page = max(1, page)
        conn = connect(db)
        try:
            # "#700562", the number a tender's page shows: go to that tender.
            from app.search import tender_ref
            ref = tender_ref(conn, q)
            if ref:
                if not _looks_like_bot(request.headers.get("user-agent", "")):
                    _log_usage_safe(conn, "browser", "search", query=q,
                                    meta={"bot": 0, "results": 1, "results_all": 1, "ref": "id",
                                          "v": visitors.visitor_id(conn, visitors.address_of(request.headers),
                                                                   request.headers.get("user-agent"))})
                return RedirectResponse(f"/tenders/{ref}", status_code=303)
            where = []
            args: list = []
            if source:
                where.append("source_system = ?")
                args.append(source)
            if authority:
                where.append("authority LIKE ?")
                args.append(f"%{authority}%")
            if cpv:
                where.append("cpv_codes LIKE ?")
                args.append(f'%"{cpv}%')
            # Full-text when the index is usable, LIKE otherwise.
            join_sql = ""
            match = build_match(conn, q) if q else None
            if match:
                # LEFT JOIN + LIKE floor: FTS ranks, LIKE guarantees recall.
                join_sql = f"LEFT JOIN ({match_subquery()}) m ON m.id = tenders.id"
                where.append(like_floor_sql())
                args.insert(0, match)
                args.extend([like_pattern(q), like_pattern(q)])
            elif q:
                where.append("(title LIKE ? OR description LIKE ?)")
                args.extend([f"%{q}%", f"%{q}%"])

            # The status filter is kept separate from the content filters so a
            # zero-result search can be re-counted without it (see below).
            content_where, content_args = list(where), list(args)

            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if status == "open":
                # Award notices have no deadline but are not open for bids.
                where.append("source_system != 'ted_awards' AND (deadline > ? OR (deadline IS NULL AND (source_system = 'lov' OR published_at IS NULL OR published_at >= date('now', '-60 days'))))")
                args.append(now_iso)
            elif status == "closing":
                where.append("deadline > ?")
                args.append(now_iso)
                from datetime import timedelta
                soon = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(timespec="seconds")
                where.append("deadline <= ?")
                args.append(soon)

            def _count(clauses, params):
                sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
                return conn.execute(
                    f"SELECT COUNT(*) FROM tenders {join_sql} {sql}", params
                ).fetchone()[0]

            where_sql = ("WHERE " + " AND ".join(where)) if where else ""
            total = _count(where, args)

            # "0 träffar" was misleading when matches existed but were all
            # past their deadline: the search worked, the status filter hid
            # everything. Count those so the page can offer them instead of
            # sending the visitor away empty-handed.
            closed_available = 0
            if total == 0 and status != "all" and (q or source or authority or cpv):
                closed_available = _count(content_where, content_args)

            # `results` is what the visitor saw, after the status filter.
            # `results_all` ignores that filter, so /analytics can tell
            # "we have no such data" apart from "we have it, but it closed" —
            # without the two the gap report called both a missing source.
            results_all = total or closed_available

            # Log only human searches: crawlers walk every filter link on this
            # page (authority × source × status …), which used to flood the log
            # with thousands of query-less "searches" and drown the real signal.
            if page == 1 and (q or source or authority or cpv) \
                    and not _looks_like_bot(request.headers.get("user-agent", "")):
                _log_usage_safe(conn, "browser", "search", query=q or None,
                                meta={"source": source, "authority": authority,
                                      "cpv": cpv, "status": status, "bot": 0,
                                      "v": visitors.visitor_id(conn, visitors.address_of(request.headers),
                                                               request.headers.get("user-agent")),
                                      "segment": _segment_for(q, cpv),
                                      "results": total, "results_all": results_all})

            sort_map = {
                "deadline": "CASE WHEN deadline IS NULL THEN 1 ELSE 0 END, deadline ASC",
                "newest": "published_at DESC",
                "value": "value DESC NULLS LAST",
                "title": "title ASC",
            }
            # With a text query, relevance is the useful default — sorting 400
            # keyword hits by deadline buries the ones that actually match.
            # An explicit ?sort= still wins.
            if match and sort not in sort_map:
                order_by = rank_order_sql()
            else:
                order_by = sort_map.get(sort, rank_order_sql() if match else sort_map["deadline"])

            page_size = 20
            pages = max(1, (total + page_size - 1) // page_size)
            offset = (page - 1) * page_size

            rows = conn.execute(
                f"""
                SELECT tenders.id, source_system, title, authority, region, deadline,
                       published_at, value, cpv_codes, procedure, tender_url,
                       document_type
                FROM tenders {join_sql} {where_sql}
                ORDER BY {order_by}
                LIMIT ? OFFSET ?
                """,
                args + [page_size, offset],
            ).fetchall()
            items = [dict(r) for r in rows]
            now = datetime.now(timezone.utc)
            for item in items:
                if item.get("cpv_codes"):
                    try:
                        item["cpv_codes_list"] = json.loads(item["cpv_codes"])
                    except Exception:
                        item["cpv_codes_list"] = []
                item["days_until"] = _parse_days_until(item.get("deadline"), now)
            # One buyer's framework put out per town is one card, the towns
            # as links under it (app/grouping.py).
            items = grouping.group_similar(items)

            sources = conn.execute(
                "SELECT source_system, COUNT(*) as count FROM tenders GROUP BY source_system ORDER BY count DESC"
            ).fetchall()

            from urllib.parse import urlencode
            qs_base = {k: v for k, v in {"q": q, "source": source, "authority": authority,
                                        "cpv": cpv, "status": status, "sort": sort}.items() if v}
            qs_prev = urlencode({**qs_base, "page": page - 1})
            qs_next = urlencode({**qs_base, "page": page + 1})
            # Same filters, status dropped — the "show closed too" link.
            qs_all = urlencode({**{k: v for k, v in qs_base.items() if k != "status"},
                                "status": "all"})

            # The page's own filters, for its feeds (app/feeds.py).
            from urllib.parse import urlencode
            _fq = {k: v for k, v in (("q", q), ("cpv", cpv), ("authority", authority)) if v}
            feed_qs = ("?" + urlencode(_fq)) if _fq else ""
            # Nothing open matched: other words for the same thing that do find
            # open tenders, as the MCP search already offers (mcp_server._suggestions).
            alternatives = []
            if total == 0 and q:
                try:
                    import mcp_server
                    alternatives = [{"q": w, "n": n} for w, n in mcp_server._suggestions(conn, q)]
                except Exception:
                    LOG.exception("browse suggestions failed")
            # …and the industry pages: the one the search names, if any, and
            # all of them to browse ("mlops" names no code, but IT is a click).
            sector_hint, sector_counts = [], {}
            if total == 0 and q:
                try:
                    sector_hint = hubs.sectors_for_query(q)
                    sector_counts = hubs.index_counts(conn, mcp_shared.data_freshness(conn)["updated_at"])
                except Exception:
                    LOG.exception("browse sector hint failed")
            return HTMLResponse(render("browse.html", closed_available=closed_available, feed_qs=feed_qs,
                                       alternatives=alternatives, sector_hint=sector_hint,
                                       sector_counts=sector_counts, sectors=hubs.SECTORS,
                                       q=q, source=source,
                                       authority=authority, cpv=cpv, status=status, sort=sort,
                                       total=total, tenders=items, page=page, pages=pages,
                                       sources=[dict(r) for r in sources],
                                       qs_prev=qs_prev, qs_next=qs_next, qs_all=qs_all,
                                       request=request))
        finally:
            conn.close()


    def _log_action(request: Request, conn, what: str, tid: int) -> None:
        """A visitor acted on a tender page (went to the notice, added it to a
        calendar): the measure of whether the page helped. Aggregate only."""
        ua = request.headers.get("user-agent", "")
        if _looks_like_bot(ua):
            return
        _log_usage_safe(conn, "browser", f"click:{what}", query=str(tid),
                        meta={"bot": 0, "v": visitors.visitor_id(conn, visitors.address_of(request.headers), ua)})

    @app.get("/tenders/{tid}/till-annonsen", include_in_schema=False)
    def tender_out(tid: int, request: Request):
        """To the notice at its source, where the documents and the bid are."""
        conn = connect(db)
        try:
            row = conn.execute("SELECT tender_url FROM tenders WHERE id = ?", (tid,)).fetchone()
            if not row or not row[0]:
                raise HTTPException(404, "tender not found")
            _log_action(request, conn, "source", tid)
            return RedirectResponse(row[0], status_code=302)
        finally:
            conn.close()

    BANNER_KINDS = {"similar", "buyer", "county", "sector", "more"}

    @app.post("/api/tenders/{tid}/banner", include_in_schema=False)
    def tender_banner_click(tid: int, request: Request, k: str = Query(default="", max_length=16)):
        """A link in the "open now" banner of a closed tender page was
        followed (detail.html, app.js): logged as click:banner-<kind> on the
        closed tender, to measure whether the banner helps. Aggregate only."""
        if k in BANNER_KINDS:
            conn = connect(db)
            try:
                _log_action(request, conn, f"banner-{k}", tid)
            except Exception:
                LOG.exception("banner click logging failed")
            finally:
                conn.close()
        return Response(status_code=204)

    @app.get("/tenders/{tid}/kalender.ics", include_in_schema=False)
    def tender_calendar(tid: int, request: Request):
        """The last day for bids of one tender, with a reminder three days before."""
        conn = connect(db)
        try:
            rows = feeds.id_rows(conn, [tid])
            if not rows:
                raise HTTPException(404, "no open tender with a deadline")
            _log_action(request, conn, "calendar", tid)
            body = feeds.ics(rows, f"Sista anbudsdag: {rows[0]['title'] or tid}")
        finally:
            conn.close()
        return Response(body, media_type="text/calendar; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="upphandling-{tid}.ics"'})

    @app.get("/api/suggest", include_in_schema=False)
    def api_suggest(q: str = Query(default="", max_length=80)):
        """Suggestions while typing in the search box: buyers, industries and
        counties whose names contain what was typed, as links. From memory
        (the related snapshot and app/hubs.py), never a database scan."""
        term = " ".join(q.casefold().split())
        if len(term) < 2:
            return {"items": []}
        items = []
        for h in list(hubs.SECTORS) + list(hubs.COUNTIES):
            if term in h.name.casefold():
                items.append({"label": h.name, "kind": "Bransch" if h.kind == "bransch" else "Län",
                              "url": h.path})
        conn = connect(db)
        try:
            snap = related._snapshot(conn, wait=False)
        finally:
            conn.close()
        if snap is not None:
            buyers = []
            for b in snap.buyers.values():
                name = b.get("name") or ""
                n = name.casefold()
                if b["notices"] and term in n:
                    buyers.append((not n.startswith(term), -b["notices"], name, b.get("slug")))
            for _, _, name, slug in sorted(buyers)[:6]:
                # Its page where it has one, else its open tenders.
                url = f"/kopare/{slug}" if slug else "/browse?" + urlencode({"authority": name})
                items.append({"label": name, "kind": "Köpare", "url": url})
        return {"items": items[:8]}

    @app.get("/tenders/{tid}", include_in_schema=False)
    def tender_detail(tid: int, request: Request):
        conn = connect(db)
        try:
            row = conn.execute("SELECT * FROM tenders WHERE id = ?", (tid,)).fetchone()
            if not row:
                raise HTTPException(404, "tender not found")
            d = dict(row)
            # Parse cpv_codes
            if d.get("cpv_codes"):
                try:
                    d["cpv_codes_list"] = json.loads(d["cpv_codes"])
                except Exception:
                    d["cpv_codes_list"] = []
            else:
                d["cpv_codes_list"] = []
            # Days until deadline
            d["days_until"] = _parse_days_until(d.get("deadline"), datetime.now(timezone.utc))
            # Pretty raw_json — raw may be a JSON string OR already-parsed dict/list
            # (depends on driver). Handle both. Fall back to raw on any error.
            raw = d.get("raw_json", "")
            try:
                if isinstance(raw, (dict, list)):
                    d["raw_json_pretty"] = json.dumps(raw, indent=2, ensure_ascii=False)
                elif raw:
                    d["raw_json_pretty"] = json.dumps(json.loads(raw), indent=2, ensure_ascii=False)
                else:
                    d["raw_json_pretty"] = ""
            except Exception:
                d["raw_json_pretty"] = str(raw) if raw else ""
            # What the page adds to the notice (app/related.py). A failure here
            # costs the extras, never the page.
            try:
                d["cpv_named"] = related.cpv_list(d["cpv_codes_list"])
                similar = related.similar_open(conn, d)
                buyer = related.buyer_profile(conn, d.get("authority"))
            except Exception:
                LOG.exception("related data failed for tender %s", tid)
                d["cpv_named"], similar, buyer = related.cpv_list(d["cpv_codes_list"]), [], None
            try:
                previous = related.previous_awards(conn, d)
            except Exception:
                LOG.exception("previous awards failed for tender %s", tid)
                previous = []
            buyer_name = seo._buyer(d.get("authority"))
            from urllib.parse import quote
            # Most visitors from Google land on a closed notice or an award
            # (307 of 384 in December 2026): the page leads them to what is
            # open now, at the top, before what is past (detail.html).
            award = d.get("source_system") == "ted_awards"
            closed = award or (d["days_until"] is not None and d["days_until"] < 0)
            hub_now = []
            if closed:
                try:
                    counts = hubs.index_counts(conn, mcp_shared.data_freshness(conn)["updated_at"])
                    hub_now = [{"name": h.name, "path": h.path, "open": counts.get(h.path, 0)}
                               for h in hubs.hubs_for_tender(d) if counts.get(h.path)]
                except Exception:
                    LOG.exception("open counts failed for tender %s", tid)
            return HTMLResponse(render(
                "detail.html", t=d, request=request, similar=similar, buyer=buyer, previous=previous,
                closed=closed, award=award, hub_now=hub_now,
                watch_q=quote(buyer_name) if buyer_name else "",
                seo_title=seo.tender_title(d), seo_description=seo.tender_description(d),
                related_hubs=hubs.hubs_for_tender(d),
                jsonld=[seo.jsonld(seo.breadcrumbs(
                    ("Agentanbud", "/"), ("Sök upphandlingar", "/browse"),
                    (seo.tender_title(d), f"/tenders/{d['id']}")))]))
        except HTTPException:
            raise
        except Exception as exc:
            LOG.exception("tender_detail crashed for id=%s", tid)
            return HTMLResponse(
                f"<h1>Internal Server Error</h1><p>Kunde inte visa tender #{tid}.</p><pre>{type(exc).__name__}: {exc}</pre>",
                status_code=500,
            )
        finally:
            conn.close()


    @app.get("/system", include_in_schema=False)
    def system(request: Request):
        conn = connect(db)
        try:
            total = conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]
            syncs = [dict(r) for r in conn.execute(
                "SELECT source, run_at, count, status, message FROM sync_log ORDER BY run_at DESC LIMIT 20"
            ).fetchall()]
            sources = [dict(r) for r in conn.execute(
                "SELECT source_system, COUNT(*) as count, MAX((SELECT run_at FROM sync_log sl WHERE sl.source = t.source_system ORDER BY run_at DESC LIMIT 1)) as last_sync "
                "FROM tenders t GROUP BY source_system ORDER BY count DESC"
            ).fetchall()]
            nr = next_run()
            health = {
                "tenders_total": total,
                "cron_schedule": get_schedule(),
                "next_run": nr.strftime("%Y-%m-%d %H:%M UTC") if nr else "—",
            }
            return HTMLResponse(render("system.html", health=health, syncs=syncs, sources=sources, request=request))
        finally:
            conn.close()

    # ---- Usage summary: from memory, refreshed in the background ----
    # usage_summary scans all of usage_log (15–40 s on the server at a month
    # of data) and is behind /analytics, /api/analytics, /ops and the MCP
    # tool. app/usage_cache.py computes one period at a time and serves the
    # last answer while it refreshes; see there for the outage it prevents.
    def _usage(days: Optional[int] = None) -> dict:
        return usage_cache.for_db(db).get(days)

    # ---- Operations (/ops): logged in, never public ----
    # The ops central: an overview on /ops and one page per area, behind a
    # side panel. See app/ops.py for what lives here and why. Login is
    # ADMIN_API_KEY, typed once; the session is an HttpOnly signed cookie.
    def _ops_authed(request: Request) -> bool:
        return ops.session_valid(request.cookies.get(ops.COOKIE), ADMIN_API_KEY)

    def _log_login(request: Request, outcome: str) -> None:
        try:
            conn = connect(db)
            try:
                ops.record_login(conn, request, outcome)
            finally:
                conn.close()
        except Exception:
            LOG.exception("ops: could not record login")

    def _syncs(conn, limit: int = 30) -> list[dict]:
        return [dict(r) for r in conn.execute(
            "SELECT source, run_at, count, status, message FROM sync_log ORDER BY run_at DESC LIMIT ?",
            (limit,)).fetchall()]

    def _next_run() -> Optional[str]:
        nr = next_run()
        return nr.strftime("%Y-%m-%d %H:%M UTC") if nr else None

    def _search_cache_stats() -> Optional[dict]:
        try:
            import mcp_server  # noqa: PLC0415
            return mcp_server.SEARCH_CACHE.stats()
        except Exception:
            return None

    def _section_data(section: str, conn) -> dict:
        """Only what one page shows: the machine probe alone takes half a
        second, so the other pages do not pay for it."""
        if section == "maskinen":
            return {"machine": ops.machine(), "storage": ops.storage(db, conn)}
        if section == "trafik":
            rows = ops.with_mcp_breakdown(conn, ops.requests_by_hour(conn, 48))
            slots = ops.hour_slots(rows, 48)
            spikes = ops.traffic_spikes(slots)
            return {"requests": rows, "slots": slots, "peak": max((h["total"] for h in slots), default=0),
                    "t24": ops.traffic(slots[-24:]), "visitor_header": dict(visitors.HEADER),
                    "spikes": spikes, "spike_hours": [s["hour"] for s in spikes], "spike_factor": ops.SPIKE_FACTOR}
        if section == "fel":
            return {"errors": list(ops.ERRORS.items)[::-1], "recent_5xx": list(ops.STATS.recent_5xx)[::-1],
                    "recent_slow": list(ops.STATS.recent_slow)[::-1], "slow_ms": ops.SLOW_MS}
        if section == "synk":
            return {"syncs": _syncs(conn), "cron_schedule": get_schedule(), "next_run": _next_run(),
                    "cron_log": ops.cron_log_tail()}
        if section == "tillvaxt":
            # The flusher fills daily_usage a minute after start; a first visit
            # before that summarises the days itself, once.
            if not conn.execute("SELECT 1 FROM daily_usage LIMIT 1").fetchone():
                ops.rollup_daily(conn)
            weeks = ops.weekly(conn, 12)
            # Start at the first week with data: empty weeks before it only
            # squeeze the charts. The curve grows a bar a week from here.
            first = next((i for i, w in enumerate(weeks) if w["has_data"]), len(weeks) - 1)
            weeks = weeks[first:]
            return {"weeks": weeks,
                    "change": {k: ops.growth_change(weeks, k) for k in
                               ("visitors_per_day", "human_views", "web_searches", "api_searches",
                                "agent_calls", "agent_clients")},
                    "peaks": {k: max((w[k] or 0) for w in weeks) for k in
                              ("visitors_per_day", "human_views", "web_searches", "agent_clients")}}
        if section == "agenter":
            usage = _usage(7)
            return {"mcp": {"clients": usage.get("mcp_clients", []), "tools": usage.get("mcp_tools", []),
                            "recent": ops.recent_mcp_calls(conn)},
                    "callers": ops.top_callers(conn, 24),
                    "search_cache": _search_cache_stats(),
                    "agent_calls": usage.get("agent_calls"), "agent_sessions": usage.get("agent_sessions")}
        if section == "synonymer":
            # Suggestions to decide on, grouped by the search they answer;
            # then what is searched with now, and the latest rejections.
            from app import learned
            rows = learned.listing(conn, limit=2000)
            pending: dict = {}
            for r in rows:
                if r["status"] == "suggested":
                    pending.setdefault(r["term"], []).append(r)
            return {"pending": [{"term": t, "alts": sorted(a, key=lambda r: -(r["open_hits"] or 0))}
                                for t, a in sorted(pending.items())],
                    "active": [r for r in rows if r["status"] == "active"],
                    "rejected": [r for r in rows if r["status"] == "rejected" and r["alt"]][:60],
                    "counts": {k: sum(r["status"] == k for r in rows) for k in ("suggested", "active", "dormant", "rejected")},
                    "mode": "suggest" if os.environ.get("LLM_SYNONYMS_MODE", "auto").strip().lower() == "suggest" else "auto"}
        if section == "inloggningar":
            return {"logins": ops.logins(conn), "summary": ops.login_summary(conn, 24),
                    "summary_30d": ops.login_summary(conn, 24 * 30)}
        if section == "versioner":
            return {"build": build_info(), "started_at": started_at(), "deploys": ops.deploys(conn)}
        if section == "konfiguration":
            return {"config": ops.config_status(ADMIN_API_KEY, ALLOW_OPEN_ADMIN),
                    "visitor_header": dict(visitors.HEADER)}
        return {}

    def _overview(conn) -> dict:
        m = ops.machine()
        st = ops.storage(db, conn)
        slots = ops.hour_slots(ops.with_mcp_breakdown(conn, ops.requests_by_hour(conn, 48)), 48)
        t24 = ops.traffic(slots[-24:])
        spike = ops.spike_warning(ops.traffic_spikes(slots))
        syncs = _syncs(conn, 12)
        last_run = syncs[0]["run_at"][:16] if syncs else None
        sync_errors = [s for s in syncs if s["status"] != "ok" and (s["run_at"] or "")[:10] == (syncs[0]["run_at"] or "")[:10]]
        usage = _usage(7)
        logins_24 = ops.login_summary(conn, 24)
        cfg = ops.config_status(ADMIN_API_KEY, ALLOW_OPEN_ADMIN)
        errors = len(ops.ERRORS.items) + len(ops.STATS.recent_5xx)
        vh = dict(visitors.HEADER)
        disk_low = bool(st.get("disk_total")) and st.get("disk_free", 0) / st["disk_total"] < 0.15
        warnings = []
        if not cfg["admin_key_defined"]:
            warnings.append(("konfiguration", "Admin-nyckeln saknas"))
        if cfg["open_admin"]:
            warnings.append(("konfiguration", "Öppen admin är PÅ"))
        if errors:
            warnings.append(("fel", f"{errors} fel sedan start"))
        if sync_errors:
            warnings.append(("synk", f"{len(sync_errors)} källa/källor misslyckades vid senaste synken"))
        if logins_24["failed"]:
            n = logins_24["failed"]
            warnings.append(("inloggningar", f"{n} misslyckad{'e' if n > 1 else ''} inloggning{'ar' if n > 1 else ''} senaste dygnet"))
        if vh["missing"] and not vh["seen"]:
            warnings.append(("trafik", "Cloudflare skickar ingen besökaradress"))
        if disk_low:
            warnings.append(("maskinen", "Lite ledig disk"))
        if spike:
            warnings.append(("trafik", spike))
        restarts = ops.watchdog_restarts(os.path.join(os.path.dirname(os.path.abspath(db)), "watchdog.log"))
        if restarts:
            last = restarts[-1]
            warnings.append(("maskinen", f"Vakthunden startade om appen {len(restarts)} gång"
                             f"{'er' if len(restarts) > 1 else ''} senaste dygnet, senast "
                             f"{last['at'][11:16]} UTC: den svarade inte ({last.get('reason', '')[:80]})"))
        try:
            weeks = ops.weekly(conn, 2)
        except Exception:
            weeks = []
        growth = {"this": weeks[-1] if weeks else None,
                  "last": weeks[-2] if len(weeks) > 1 else None}
        return {"build": build_info(), "uptime": ops.uptime(started_at()), "machine": m, "storage": st, "growth": growth,
                "t24": t24, "errors": errors, "syncs_last": last_run, "sync_errors": len(sync_errors),
                "next_run": _next_run(), "agents": usage.get("mcp_clients", [])[:3],
                "agent_calls_7d": usage.get("agent_calls"), "visitors": usage.get("visitors"),
                "logins": logins_24, "config": cfg, "warnings": warnings, "disk_low": disk_low}

    def _nav(conn) -> dict:
        """Badges for the side panel: cheap counts only."""
        failed = ops.login_summary(conn, 24)["failed"]
        try:
            pending = conn.execute("SELECT COUNT(*) FROM learned_terms WHERE status = 'suggested'").fetchone()[0]
        except Exception:
            pending = 0
        return {"fel": len(ops.ERRORS.items) + len(ops.STATS.recent_5xx), "inloggningar": failed,
                "synonymer": pending}

    def _ops_render(request: Request, section: str) -> Response:
        conn = connect(db)
        try:
            ops.STATS.flush(conn)
            data = _overview(conn) if section == "" else _section_data(section, conn)
            nav = _nav(conn)
        finally:
            conn.close()
        title = dict(ops.SECTIONS)[section]
        return HTMLResponse(render(f"ops_{section or 'overview'}.html", request=request,
                                   sections=ops.SECTIONS, section=section, title=title,
                                   nav=nav, d=data,
                                   generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")))

    def _ops_snapshot() -> dict:
        """Everything, for GET /api/ops."""
        conn = connect(db)
        try:
            ops.STATS.flush(conn)
            out = {"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "overview": {k: v for k, v in _overview(conn).items() if k != "warnings"},
                   "warnings": [w for _, w in _overview(conn)["warnings"]]}
            for slug, _ in ops.SECTIONS[1:]:
                out[slug] = _section_data(slug, conn)
            return out
        finally:
            conn.close()

    @app.get("/ops", include_in_schema=False)
    def ops_page(request: Request, fel: Optional[str] = None):
        if not _ops_authed(request):
            return HTMLResponse(render("ops_login.html", request=request, error=fel,
                                       configured=bool(ADMIN_API_KEY)))
        return _ops_render(request, "")

    _OPS_SLUGS = {slug for slug, _ in ops.SECTIONS if slug}

    @app.get("/ops/{section}", include_in_schema=False)
    def ops_section(section: str, request: Request):
        if section not in _OPS_SLUGS:
            raise HTTPException(status_code=404, detail="no such ops page")
        if not _ops_authed(request):
            return RedirectResponse("/ops", status_code=303)
        return _ops_render(request, section)

    @app.post("/ops/login", include_in_schema=False)
    async def ops_login(request: Request):
        if not ADMIN_API_KEY:
            _log_login(request, "ingen nyckel")
            return RedirectResponse("/ops?fel=ingen-nyckel", status_code=303)
        if not ops.same_origin(request):
            _log_login(request, "fel ursprung")
            raise HTTPException(status_code=403, detail="cross-origin request refused")
        who = ops.client_id(request)
        if ops.LOGINS.locked(who):
            _log_login(request, "spärrad")
            return RedirectResponse("/ops?fel=last", status_code=303)
        from urllib.parse import parse_qs
        body = (await request.body()).decode("utf-8", errors="replace")
        key = (parse_qs(body).get("key") or [""])[0].strip()
        if not key or not hmac.compare_digest(key, ADMIN_API_KEY):
            ops.LOGINS.fail(who)
            _log_login(request, "fel nyckel")
            LOG.warning("ops: failed login")
            return RedirectResponse("/ops?fel=nyckel", status_code=303)
        ops.LOGINS.succeed(who)
        _log_login(request, "inloggad")
        resp = RedirectResponse("/ops", status_code=303)
        resp.set_cookie(ops.COOKIE, ops.make_session(ADMIN_API_KEY), max_age=ops.SESSION_SECONDS,
                        httponly=True, secure=True, samesite="strict", path="/")
        return resp

    @app.post("/ops/logout", include_in_schema=False)
    def ops_logout(request: Request):
        if _ops_authed(request):
            _log_login(request, "utloggad")
        resp = RedirectResponse("/", status_code=303)
        resp.delete_cookie(ops.COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return resp

    @app.get("/api/ops", include_in_schema=False)
    def api_ops(request: Request):
        """The ops central as JSON. X-Admin-Key or a logged-in session."""
        _require_admin(request)
        return _ops_snapshot()

    @app.get("/analytics", include_in_schema=False)
    def analytics(request: Request):
        """Usage insights — transparency page and sponsor deck in one.

        The figures come from app.insights so this page, /api/analytics and
        the MCP get_usage_stats tool can never disagree; this route only
        decorates them for display.
        """
        conn = connect(db)
        try:
            s = _usage(None)

            colors = ["#2563eb", "#8b5cf6", "#10b981", "#f59e0b", "#ef4444",
                      "#06b6d4", "#ec4899", "#84cc16", "#f97316", "#14b8a6",
                      "#a855f7", "#64748b"]
            top_seg = s["segments"][0]["n"] if s["segments"] else 1
            segments = [{**seg, "bar": int(seg["n"] / top_seg * 100),
                         "color": colors[i % len(colors)]}
                        for i, seg in enumerate(s["segments"])]

            def bars(items, key="n"):
                mx = items[0][key] if items else 1
                return [{**it, "pct": int(it[key] / mx * 100)} for it in items]

            v = s["visits"]
            kpis = {"views": v["total"], "human_views": v["human"],
                    "bot_views": v["bot"], "no_js_views": v.get("no_js", 0), "wave_views": v.get("wave", 0), "feeds": s.get("feeds") or {}, "actions": s.get("actions") or {}, "human_pct": v["human_pct"],
                    "searches": s["searches"], "web_searches": s["web_searches"],
                    "api_searches": s["api_searches"], "agent_calls": s["agent_calls"],
                    "automated_calls": s.get("automated_calls", 0),
                    "agent_sessions": s["agent_sessions"],
                    "operator_calls": s["operator_calls"],
                    "visitors": s["visitors"]}

            usage_types = [
                {"label": "Sidvisningar", "n": v["total"], "color": "#2563eb"},
                # Each search in exactly one slice: "Webbsökningar" used to be
                # every search, so API searches were counted twice in this chart.
                {"label": "Sökningar på webbsidan", "n": s["web_searches"], "color": "#8b5cf6"},
                {"label": "MCP-agentverktyg", "n": s["agent_calls"], "color": "#10b981"},
                {"label": "Sökningar via REST-API", "n": s["api_searches"], "color": "#f59e0b"},
            ]
            ut_total = sum(u["n"] for u in usage_types) or 1
            usage_types = [{**u, "pct": int(u["n"] / ut_total * 100)}
                           for u in usage_types if u["n"] > 0]

            max_day = max((d["total"] for d in s["daily_last_30"]), default=0) or 1
            daily = [{"day": d["date"][8:10] + "/" + d["date"][5:7], "n": d["total"],
                      "views": d["views"], "searches": d["searches"],
                      "agents": d["agent_calls"],
                      "pct": int(d["total"] / max_day * 100)}
                     for d in s["daily_last_30"]]

            recent = [dict(r) for r in conn.execute(
                "SELECT channel, action, query, created_at FROM usage_log "
                f"WHERE action LIKE 'tool:%' OR ({REAL_SEARCH}) "
                "ORDER BY created_at DESC LIMIT 25"
            ).fetchall()]

            return HTMLResponse(render("analytics.html",
                total=s["events_total"], kpis=kpis, segments=segments,
                unmet=bars(s["unmet_demand"]), top_terms=bars(s["top_terms"]),
                mcp_clients=bars([{**c, "n": c["sessions"]} for c in s["mcp_clients"]]),
                mcp_connects=s["mcp_connects"],
                monitoring_connects=s["monitoring_connects"],
                usage_types=usage_types,
                top_tools=bars([{"tool": t["tool"], "n": t["n"]} for t in s["mcp_tools"]]),
                referrers=bars([{**r, "n": r["visitors"]} for r in s.get("referrers") or []]),
                pages=s.get("pages") or [],
                daily=daily, recent=recent, request=request,
            ))
        finally:
            conn.close()

    @app.get("/api/analytics")
    def api_analytics(days: Optional[int] = Query(default=None, ge=1, le=365)):
        """Public usage figures as JSON — the same numbers as /analytics.

        Exists so an operator agent without MCP (or any script) can report on
        traffic without scraping the HTML page, which llms.txt tells agents
        not to do. Aggregate only: no IP addresses, no visitor ids, nothing
        per-person. Free to republish.

        `days` limits the window: 1 for the last 24h, 7 for a week, 30 for a
        month, omitted for all time. Other values are rounded up to one of
        those (the log keeps 30 days). The daily series always covers the
        last 30 days. Figures are at most about ten minutes old.
        """
        conn = connect(db)
        try:
            return _usage(days)
        finally:
            conn.close()

    @app.get("/agenter", include_in_schema=False)
    def agents(request: Request):
        return HTMLResponse(render("agents.html", request=request))

    @app.get("/blogg", include_in_schema=False)
    def blog_index(request: Request):
        conn = connect(db)
        try:
            rows = conn.execute(
                "SELECT slug, title, summary, tags, image_url, author, published_at "
                "FROM posts WHERE status = 'published' "
                "ORDER BY published_at DESC LIMIT 100"
            ).fetchall()
            posts = []
            for r in rows:
                p = dict(r)
                try:
                    p["tags"] = json.loads(p["tags"]) if p.get("tags") else []
                except Exception:
                    p["tags"] = []
                p["date"] = (p.get("published_at") or "")[:10]
                posts.append(p)
            return HTMLResponse(render("blog.html", posts=posts, request=request))
        finally:
            conn.close()

    @app.get("/blogg/{slug}", include_in_schema=False)
    def blog_post(request: Request, slug: str):
        conn = connect(db)
        try:
            row = conn.execute(
                "SELECT slug, title, summary, body_md, tags, image_url, author, published_at, updated_at "
                "FROM posts WHERE slug = ? AND status = 'published'",
                (slug,),
            ).fetchone()
            if not row:
                return HTMLResponse(render("404.html"), status_code=404) \
                    if (TEMPLATE_DIR / "404.html").exists() else HTMLResponse("Inte hittad", status_code=404)
            p = dict(row)
            try:
                p["tags"] = json.loads(p["tags"]) if p.get("tags") else []
            except Exception:
                p["tags"] = []
            p["date"] = (p.get("published_at") or "")[:10]
            p["body_html"] = render_markdown(p.get("body_md") or "")
            return HTMLResponse(render(
                "blog_post.html", post=p, request=request,
                jsonld=[seo.jsonld(seo.blog_posting(p)),
                        seo.jsonld(seo.breadcrumbs(("Agentanbud", "/"), ("Blogg", "/blogg"),
                                                   (p["title"], f"/blogg/{p['slug']}")))]))
        finally:
            conn.close()

    @app.get("/providers", include_in_schema=False)
    def providers(request: Request):
        conn = connect(db)
        try:
            # Count per source for live display
            counts = dict(conn.execute(
                "SELECT source_system, COUNT(*) FROM tenders GROUP BY source_system"
            ).fetchall())

            def make(**kw):
                kw["count"] = counts.get(kw["id"], 0)
                return kw

            providers = [
                make(
                    id="mercell",
                    name="Mercell (public search API)",
                    status="live",
                    description="Svensk upphandlingsplattform med många kommuner, regioner "
                                "och myndigheter, även under EU:s tröskelvärden. Publicerar en "
                                "del annonser från andra annonsdatabaser, men långt ifrån alla: "
                                "fyra av tio aktiva annonser på Kommersannons fanns varken här "
                                "eller på TED (okt 2026). Öppet, oautentiserat JSON-API.",
                    method="REST GET",
                    method_note="(oautentiserat, polite user-agent)",
                    url_pattern="https://search-service-api.discover.app.mercell.com/public/api/v1/search",
                    requires_auth="Nej",
                    technical="""GET /public/api/v1/search?page=N&pageSize=100
Returns paginated JSON. Filter syntax is lossy — we walk pages
and dedupe on (source_system, source_id). ~525 SE records / 100 pages / 80s.
Headers: User-Agent (polite), Accept: application/json.
No API key required.""",
                ),
                make(
                    id="ted",
                    name="TED EU — Contract Notices",
                    status="live",
                    description="EU-kommissionens officiella databas för upphandlingar "
                                "över EU-tröskelvärden. Vi filtrerar på Sverige (buyer-country=SWE) "
                                "och hämtar öppna upphandlingar (notice-subtype 7, 29). "
                                "Svarar på frågan: \"Vad kan jag lägga anbud på?\"",
                    method="REST POST",
                    method_note="(JSON body med query + fields + filters)",
                    url_pattern="https://api.ted.europa.eu/v3/notices/search",
                    requires_auth="Nej",
                    technical="""POST /v3/notices/search
Body: {"query": "buyer-country = SWE AND publication-date >= 20260101",
       "fields": [...], "limit": 100, "page": 1}
Returns notice metadata. Only covers EU-threshold procurements,
not all Swedish tenders. Polite User-Agent required.""",
                ),
                make(
                    id="ted_awards",
                    name="TED EU — Contract Awards",
                    status="live",
                    description="Tilldelningsbeslut från TED — visar VILKA kontrakt som "
                                "redan har tilldelats, till vem och till vilket värde. "
                                "Marknadsintelligence för småföretag: \"Vem vann senast?\" "
                                "notice-subtypes 16–19 (standard, sectoral, concessions, defence).",
                    method="REST POST",
                    method_note="(samma API som ted, annan subtype-filter)",
                    url_pattern="https://api.ted.europa.eu/v3/notices/search",
                    requires_auth="Nej",
                    technical="""POST /v3/notices/search
Body: {"query": "buyer-country = SWE AND notice-subtype = \\"16\\" OR \\"17\\" ...",
       "fields": ["winner-name", "result-value-lot", ...]}
Winner fields are requested but often empty in search results —
full data lives in the notice XML body. ~18k SWE awards/year.""",
                ),
                make(
                    id="ted_pin",
                    name="TED EU — Prior Information Notices",
                    status="live",
                    description="Förhandsinformation om kommande upphandlingar. "
                                "Myndigheter meddelar att de PLANERAR att upphandla — "
                                "innan formell annons publiceras. Tidigast möjliga signal "
                                "för småföretag att förbereda sig. notice-subtypes 4, 5, 25, 26.",
                    method="REST POST",
                    method_note="(samma API, subtype-filter för PIN)",
                    url_pattern="https://api.ted.europa.eu/v3/notices/search",
                    requires_auth="Nej",
                    technical="""POST /v3/notices/search
Body: {"query": "buyer-country = SWE AND notice-subtype = \\"4\\" OR \\"5\\" ...",
       "fields": ["estimated-value-lot", "future-notice", ...]}
~1k SWE PINs/year. Low volume but high strategic value.""",
                ),
                make(
                    id="kommersannons",
                    name="Kommersannons (Antirio eLite)",
                    status="live",
                    description="Registrerad annonsdatabas som främst används av kommuner och "
                                "kommunala bolag — ofta upphandlingar under EU:s tröskelvärden, "
                                "som aldrig når TED. Vi sparar bara annonser som inte redan "
                                "finns via Mercell eller TED, och hoppar över efterannonser "
                                "(vinnaren kräver inloggning). robots.txt tillåter hämtning.",
                    method="HTML (ASP.NET WebForms)",
                    method_note="(listsidor via postback, detaljsida per annons)",
                    url_pattern="https://www.kommersannons.se/elite/notice/noticelist.aspx",
                    requires_auth="Nej för att läsa — konto krävs för dokument och anbud",
                    technical="""GET noticelist.aspx → 20 annonser per sida, ~20 sidor.
Nästa sida = POST med sidans __VIEWSTATE + btnNext.
NoticeOverview.aspx?ProcurementId=N → köpare, CPV, förfarande,
exakt deadline (setDeadline('…', …) i svensk lokaltid → UTC).
Detaljsidan återanvänds när listraden är oförändrad. ~3–4 min/körning.""",
                ),
            ]

            return HTMLResponse(render("providers.html", providers=providers, request=request))
        finally:
            conn.close()

    # ---- JSON API ----
    @app.get("/api/health")
    def health() -> dict:
        conn = connect(db)
        try:
            n = conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]
            last = conn.execute(
                "SELECT source, run_at, count, status FROM sync_log ORDER BY run_at DESC LIMIT 1"
            ).fetchone()
            return {
                "ok": True,
                # `build` identifies the running code. Compare `build.commit`
                # with the SHA you deployed to confirm a deploy actually landed
                # — counting exposed features to guess the version is not a
                # deploy check.
                "build": build_info(),
                "started_at": started_at(),
                "tenders_total": n,
                "last_sync": dict(last) if last else None,
                "cron_schedule": get_schedule(),
                "next_run_utc": next_run().strftime("%Y-%m-%dT%H:%M:%SZ") if next_run() else None,
            }
        finally:
            conn.close()

    @app.get("/api/stats")
    def stats() -> dict:
        conn = connect(db)
        try:
            by_source = conn.execute(
                "SELECT source_system, COUNT(*) AS n FROM tenders GROUP BY source_system ORDER BY n DESC"
            ).fetchall()
            top_auth = conn.execute(
                "SELECT authority, COUNT(*) AS n FROM tenders "
                "WHERE authority IS NOT NULL AND authority != '' "
                "GROUP BY authority ORDER BY n DESC LIMIT 15"
            ).fetchall()
            recent = conn.execute(
                "SELECT source, run_at, count, status, message FROM sync_log "
                "ORDER BY run_at DESC LIMIT 20"
            ).fetchall()
            from app import coverage
            return {
                "by_source": [dict(r) for r in by_source],
                "top_authorities": [dict(r) for r in top_auth],
                "recent_syncs": [dict(r) for r in recent],
                # What share of all Swedish notices the live sources reach
                # (app/coverage.py, from Upphandlingsmyndigheten's statistics).
                "coverage": coverage.coverage(conn),
            }
        finally:
            conn.close()

    @app.get("/api/synonyms")
    def public_synonyms(limit: int = Query(default=200, ge=1, le=500)) -> dict:
        """Synonyms learned at night (app/learned.py), newest first: the
        search, the suggested word, whether it is searched with, its open
        hits and why it was kept or rejected. Read-only and open — the
        searches are the same ones /analytics lists as unmet demand.
        Changing a status needs the admin key (POST /api/ops/synonyms)."""
        from app import learned
        conn = connect(db)
        try:
            rows = [{k: r[k] for k in ("term", "alt", "status", "open_hits", "reason", "created_at")}
                    for r in learned.listing(conn, limit) if r["alt"]]
            return {"synonyms": rows,
                    "counts": {s: sum(1 for r in rows if r["status"] == s)
                               for s in ("suggested", "active", "dormant", "rejected")}}
        finally:
            conn.close()

    @app.get("/api/ops/synonyms", include_in_schema=False)
    def ops_synonyms(request: Request) -> dict:
        """Synonyms learned at night (app/learned.py), newest first. Admin."""
        _require_admin(request)
        from app import learned
        conn = connect(db)
        try:
            return {"synonyms": learned.listing(conn)}
        finally:
            conn.close()

    @app.post("/api/ops/synonyms", include_in_schema=False)
    def ops_synonym_status(request: Request, term: str = Query(...), alt: str = Query(...),
                           status: str = Query(...)) -> dict:
        """Set a learned synonym to active (searched with) or rejected. Admin."""
        _require_admin(request)
        if status not in ("active", "rejected", "suggested"):
            raise HTTPException(status_code=400, detail="status must be active, rejected or suggested")
        from app import learned
        conn = connect(db)
        try:
            try:
                found = learned.set_status(conn, term, alt, status)
            except learned.Refused as exc:
                raise HTTPException(status_code=409, detail=f"spärrad: {exc}")
            if not found:
                raise HTTPException(status_code=404, detail="no such synonym")
            return {"term": term, "alt": alt, "status": status}
        finally:
            conn.close()

    @app.get("/api/winners")
    def winners(
        authority: Optional[str] = Query(default=None),
        cpv: Optional[str] = Query(default=None),
        top: int = Query(default=15, ge=1, le=50),
    ) -> dict:
        """Who wins contracts in a given area: TED award notices, and under
        "sweden" Upphandlingsmyndigheten's statistics of awarded contracts.

        Filter by authority and/or cpv prefix. Returns suppliers ranked by
        number of awards won, with total awarded value. At least one filter
        is required to keep the aggregation meaningful.
        """
        if not authority and not cpv:
            raise HTTPException(status_code=400, detail="provide authority and/or cpv")
        conn = connect(db)
        try:
            # Same aggregation the MCP tool and the dashboard use, so all three
            # report identical figures — including collapsing TED's duplicate
            # republications, which would otherwise inflate a supplier's wins.
            from mcp_shared import aggregate_winners, aggregate_contracts, UHM_ATTRIBUTION
            agg = aggregate_winners(conn, authority, cpv)
            wins, value_by_winner, contracts = agg["wins"], agg["value_by_winner"], agg["contracts"]
            national = aggregate_contracts(conn, authority or "", cpv or "", top)
            ranked = [
                # Equal share of each framework, not the framework's full value —
                # see mcp_shared.aggregate_winners.
                {"winner": w, "wins": n, "estimated_value": round(value_by_winner.get(w, 0.0))}
                for w, n in wins.most_common(top)
            ]
            return {
                "authority": authority,
                "cpv": cpv,
                "contracts": contracts,
                "unique_winners": len(wins),
                "winners": ranked,
                # Contracts awarded in Sweden from Upphandlingsmyndigheten's
                # statistics: every Swedish database, below the thresholds too.
                # Separate from the TED figures above, which it can overlap.
                "sweden": {**national, "years": list(national["years"]) if national["years"] else None,
                           "source": UHM_ATTRIBUTION} if national["contracts"] else None,
            }
        finally:
            conn.close()

    # ---- Blog API ----
    def _post_stats(conn, post_id: int) -> dict:
        row = conn.execute(
            "SELECT "
            "SUM(CASE WHEN kind='view' THEN 1 ELSE 0 END) AS views, "
            "SUM(CASE WHEN kind='read' THEN 1 ELSE 0 END) AS reads "
            "FROM post_events WHERE post_id = ?",
            (post_id,),
        ).fetchone()
        views = (row["views"] or 0) if row else 0
        reads = (row["reads"] or 0) if row else 0
        return {
            "views": views,
            "reads": reads,
            "read_rate": round(reads / views, 3) if views else 0.0,
        }

    @app.get("/api/blog")
    def api_blog_list(tag: Optional[str] = Query(default=None), limit: int = Query(default=50, ge=1, le=100)):
        conn = connect(db)
        try:
            rows = conn.execute(
                "SELECT id, slug, title, summary, tags, image_url, author, published_at "
                "FROM posts WHERE status = 'published' ORDER BY published_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            items = []
            for r in rows:
                p = dict(r)
                try:
                    p["tags"] = json.loads(p["tags"]) if p.get("tags") else []
                except Exception:
                    p["tags"] = []
                if tag and tag not in p["tags"]:
                    continue
                stats = _post_stats(conn, p.pop("id"))
                p.update(stats)
                items.append(p)
            return {"posts": items, "total": len(items)}
        finally:
            conn.close()

    @app.get("/api/blog/{slug}")
    def api_blog_get(slug: str):
        conn = connect(db)
        try:
            row = conn.execute(
                "SELECT id, slug, title, summary, body_md, tags, image_url, author, published_at, updated_at "
                "FROM posts WHERE slug = ? AND status = 'published'",
                (slug,),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="post not found")
            p = dict(row)
            try:
                p["tags"] = json.loads(p["tags"]) if p.get("tags") else []
            except Exception:
                p["tags"] = []
            p.update(_post_stats(conn, p.pop("id")))
            return p
        finally:
            conn.close()

    @app.get("/api/blog/{slug}/stats")
    def api_blog_stats(slug: str):
        conn = connect(db)
        try:
            row = conn.execute("SELECT id FROM posts WHERE slug = ?", (slug,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="post not found")
            return {"slug": slug, **_post_stats(conn, row[0])}
        finally:
            conn.close()

    @app.post("/api/blog/{slug}/event")
    async def api_blog_event(slug: str, request: Request):
        """Privacy-preserving engagement beacon. Body: {"kind": "view"|"read"}."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        kind = (body.get("kind") or "").strip()
        conn = connect(db)
        try:
            ok = record_post_event(conn, slug, kind)
            return JSONResponse({"ok": ok}, status_code=200 if ok else 400)
        finally:
            conn.close()

    @app.post("/api/blog")
    async def api_blog_create(request: Request):
        """Create a post (admin/agent only). Body: title, body_md, summary?, tags?."""
        _require_admin(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="invalid JSON body")
        if not (body.get("title") and body.get("body_md")):
            raise HTTPException(status_code=400, detail="title and body_md are required")
        conn = connect(db)
        try:
            res = db_create_post(conn, body)
            return JSONResponse(
                {"ok": True, **res, "url": f"https://www.agentanbud.se/blogg/{res['slug']}"},
                status_code=201,
            )
        finally:
            conn.close()

    @app.put("/api/blog/{slug}")
    async def api_blog_update(slug: str, request: Request):
        _require_admin(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="invalid JSON body")
        conn = connect(db)
        try:
            ok = db_update_post(conn, slug, body)
            if not ok:
                raise HTTPException(status_code=404, detail="post not found or nothing to update")
            return {"ok": True, "slug": slug}
        finally:
            conn.close()

    @app.get("/api/tenders")
    def list_tenders(
        request: Request,
        response: Response,
        source: Optional[str] = Query(default=None),
        authority: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        cpv: Optional[str] = Query(default=None, description="CPV code prefix, e.g. '72' (IT) or '45' (construction)"),
        buyer_type: Optional[str] = Query(
            default=None,
            description="Buyer kind: 'municipal', 'regional', 'state' or 'unknown'. "
                        "Derived from the buyer's name and registered town; 'unknown' "
                        "is roughly a tenth of rows and includes private companies."),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    ) -> dict:
        conn = connect(db)
        try:
            where = []
            args: list = []
            if source:
                where.append("source_system = ?")
                args.append(source)
            if authority:
                where.append("authority LIKE ?")
                args.append(f"%{authority}%")
            # Full-text when the index is usable, LIKE otherwise. `join_sql`
            # stays empty in the fallback so the rest of the query is unchanged.
            join_sql, order_sql = "", "ORDER BY published_at DESC NULLS LAST, id DESC"
            from app.search import tender_ref
            ref = tender_ref(conn, q)
            match = build_match(conn, q) if q and not ref else None
            if ref:
                # "#700562": that tender, by its id.
                where.append("tenders.id = ?")
                args.append(ref)
            elif match:
                join_sql = f"LEFT JOIN ({match_subquery()}) m ON m.id = tenders.id"
                order_sql = f"ORDER BY {rank_order_sql()}"
                where.append(like_floor_sql())
                args.insert(0, match)
                args.extend([like_pattern(q), like_pattern(q)])
            elif q:
                where.append("(title LIKE ? OR description LIKE ?)")
                args.extend([f"%{q}%", f"%{q}%"])
            if cpv:
                # cpv_codes is a JSON array of strings, so match a code that
                # starts with the given prefix: ["45200000", …] → %"45%
                where.append("cpv_codes LIKE ?")
                args.append(f'%"{cpv}%')
            if buyer_type:
                from mcp_shared import BUYER_TYPES
                if buyer_type not in BUYER_TYPES:
                    raise HTTPException(
                        status_code=400,
                        detail=f"buyer_type must be one of {sorted(BUYER_TYPES)}")
                where.append("buyer_type = ?")
                args.append(buyer_type)
            where_sql = ("WHERE " + " AND ".join(where)) if where else ""
            searched = bool(q or source or authority or cpv or buyer_type)
            visitor = visitors.visitor_id(conn, visitors.address_of(request.headers),
                                          request.headers.get("user-agent")) if searched else None
            fresh = mcp_shared.data_freshness(conn)
            # Our own deploy smoke test repeats the same filters on every deploy.
            own_monitor = (request.headers.get("user-agent") or "").startswith("agentanbud-smoke")
            entry = None
            if searched and not own_monitor:
                # The same search, again, from a caller that already has the
                # answer and before the data can have changed (app/conduct.py).
                from app import conduct
                ask = json.dumps([source, authority, q, cpv, buyer_type, page, page_size])
                entry = conduct.REST_LEDGER.record(visitor, None, q, fresh.get("updated_at"), ask=ask)
                body = conduct.rest_unchanged(
                    entry, ask, mcp_shared.feed_url((q or "").strip(), "".join(ch for ch in (cpv or "") if ch.isdigit()),
                                                    (authority or "").strip()),
                    fresh.get("updated_at"), fresh.get("next_update"))
                if body:
                    _log_usage_safe(conn, "api", "search", query=q,
                                    meta={"bot": 0, "v": visitor, "short": 1,
                                          "program": program_name(request.headers.get("user-agent"))})
                    headers = {"Retry-After": str(conduct.retry_after_s(fresh.get("next_update")))}
                    if fresh["updated_at"]:
                        headers["X-Data-Updated"] = fresh["updated_at"]
                    if fresh["next_update"]:
                        headers["X-Next-Update"] = fresh["next_update"]
                    return JSONResponse(body, status_code=429, headers=headers)
            def _query():
                # Its own connection: the caller that runs it may not be the
                # one whose connection is open here (app/shared.py).
                qc = connect(db)
                try:
                    n = qc.execute(f"SELECT COUNT(*) FROM tenders {join_sql} {where_sql}", args).fetchone()[0]
                    found = qc.execute(
                        f"""
                        SELECT tenders.id, source_system, source_id, tender_url, title, authority,
                               cpv_codes, deadline, published_at, value, procedure, region
                        FROM tenders {join_sql} {where_sql}
                        {order_sql}
                        LIMIT ? OFFSET ?
                        """,
                        args + [page_size, (page - 1) * page_size],
                    ).fetchall()
                    out = []
                    for r in found:
                        d = dict(r)
                        if d.get("cpv_codes"):
                            try:
                                d["cpv_codes"] = json.loads(d["cpv_codes"])
                            except Exception:
                                d["cpv_codes"] = []
                        out.append(d)
                    return n, out
                finally:
                    qc.close()

            from app import shared
            total, items = shared.TENDERS.get(
                (db, fresh.get("updated_at"), conn.execute("SELECT MAX(id) FROM tenders").fetchone()[0],
                 source, authority, q, cpv, buyer_type, page, page_size), _query)
            items = [dict(d) for d in items]
            if page == 1 and searched:
                # API searches are deliberate calls (agents/scripts) — count as
                # real usage, so flag bot:0 to survive the analytics filter.
                _log_usage_safe(conn, "api", "search", query=q,
                                meta={"source": source, "authority": authority,
                                      "cpv": cpv, "buyer_type": buyer_type, "bot": 0,
                                      "v": visitor,
                                      "segment": _segment_for(q, cpv),
                                      # A script's own name (never a browser's),
                                      # so ops can say who a REST caller is.
                                      "program": program_name(request.headers.get("user-agent")),
                                      # No deadline filter on this route, so the
                                      # visible count IS the unfiltered one.
                                      "results": total, "results_all": total})
            # When the data changes next, in the body (what an AI agent reads)
            # and in headers (what a script can check cheaply). See
            # mcp_shared.data_freshness for why.
            if fresh["updated_at"]:
                response.headers["X-Data-Updated"] = fresh["updated_at"]
            if fresh["next_update"]:
                response.headers["X-Next-Update"] = fresh["next_update"]
            out = {"items": items, "page": page, "page_size": page_size, "total": total,
                   "data_updated": fresh["updated_at"], "next_update": fresh["next_update"]}
            from app import conduct
            fan = conduct.fanned_out(entry)
            if fan:
                out["hint"] = conduct.profile_tip(fan, rest=True)
            return out
        finally:
            conn.close()

    @app.get("/api/profile")
    def profile(
        request: Request,
        response: Response,
        keywords: Optional[str] = Query(default=None, description="Comma-separated; any of them (OR), in title or description"),
        cpv: Optional[str] = Query(default=None, description="Comma-separated CPV prefixes; any of them, e.g. '45231,44162'"),
        regions: Optional[str] = Query(default=None, description="Comma-separated region names; all of them"),
        open_only: bool = Query(default=True),
        limit: int = Query(default=20, ge=1, le=50),
    ) -> dict:
        """A whole profile in one call: what a list of /api/tenders searches
        asks, once. The same rows as the MCP tool match_profile."""
        def split(v, at_most):
            return [x.strip() for x in (v or "").split(",") if x.strip()][:at_most]
        args = {"keywords": split(keywords, 30), "regions": split(regions, 5), "open_only": open_only,
                "cpv_prefixes": ["".join(ch for ch in c if ch.isdigit()) for c in split(cpv, 30)
                                 if any(ch.isdigit() for ch in c)], "limit": limit}
        if not (args["keywords"] or args["cpv_prefixes"] or args["regions"]):
            raise HTTPException(400, "give keywords, cpv or regions")
        conn = connect(db)
        try:
            import mcp_server
            rows = mcp_server.profile_rows(conn, args)
            items = []
            for r in rows:
                d = dict(r)
                try:
                    d["cpv_codes"] = json.loads(d.get("cpv_codes") or "[]")
                except Exception:
                    d["cpv_codes"] = []
                items.append(d)
            visitor = visitors.visitor_id(conn, visitors.address_of(request.headers), request.headers.get("user-agent"))
            _log_usage_safe(conn, "api", "search", query=",".join(args["keywords"] + args["cpv_prefixes"])[:200],
                            meta={"bot": 0, "v": visitor, "results": len(items), "profile": 1,
                                  "program": program_name(request.headers.get("user-agent"))})
            fresh = mcp_shared.data_freshness(conn)
            if fresh["updated_at"]:
                response.headers["X-Data-Updated"] = fresh["updated_at"]
            if fresh["next_update"]:
                response.headers["X-Next-Update"] = fresh["next_update"]
            return {"items": items, "profile": {k: v for k, v in args.items() if k != "limit"},
                    "data_updated": fresh["updated_at"], "next_update": fresh["next_update"]}
        finally:
            conn.close()

    @app.get("/api/tenders/{tid}")
    def get_tender(tid: int) -> dict:
        conn = connect(db)
        try:
            row = conn.execute("SELECT * FROM tenders WHERE id = ?", (tid,)).fetchone()
            if not row:
                raise HTTPException(404, "tender not found")
            d = dict(row)
            for k in ("cpv_codes", "raw_json"):
                if d.get(k):
                    try:
                        d[k] = json.loads(d[k])
                    except Exception:
                        pass
            return d
        finally:
            conn.close()

    @app.post("/api/sync")
    def trigger_sync(request: Request) -> JSONResponse:
        """Fire-and-forget: spawn the orchestrator in the background."""
        _require_admin(request)
        global _sync_running
        if not _sync_lock.acquire(blocking=False):
            return JSONResponse(
                {"ok": False, "error": "sync already running"},
                status_code=409,
            )
        _sync_running = True

        def run():
            global _sync_running
            try:
                subprocess.run(
                    ["python", "-m", "scraper.orchestrator"],
                    cwd="/app",
                    timeout=600,
                    capture_output=True,
                )
            except Exception as exc:
                LOG.exception("background sync failed: %s", exc)
            finally:
                _sync_running = False
                _sync_lock.release()

        threading.Thread(target=run, daemon=True).start()
        return JSONResponse(
            {"ok": True, "started_at": datetime.now(timezone.utc).isoformat(),
             "note": "poll /api/health in ~60-90s to confirm completion"},
            status_code=202,
        )

    @app.post("/api/backfill")
    def backfill(request: Request, days: int = Query(default=90, ge=1, le=365)):
        """Trigger a backfill with a longer lookback for TED EU.
        Default: 90 days. Max: 365 days.
        TED has ~6500 SWE notices per 90 days."""
        _require_admin(request)
        env = dict(os.environ)
        # The orchestrator reads a separate variable per TED source. Setting
        # only TED_LOOKBACK_DAYS left awards and prior-information notices on
        # their 90-day default, so "backfill 240 days" silently covered one of
        # the three — 100% of tenders but 40% of awards.
        env["TED_LOOKBACK_DAYS"] = str(days)
        env["TED_AWARDS_LOOKBACK_DAYS"] = str(days)
        env["TED_PIN_LOOKBACK_DAYS"] = str(days)
        try:
            proc = subprocess.Popen(
                ["python", "-m", "scraper.orchestrator"],
                cwd="/app",
                stdout=open("/var/log/agentanbud.log", "a"),
                stderr=subprocess.STDOUT,
                env=env,
            )
            return JSONResponse(
                {"ok": True, "days": days, "started_at": datetime.now(timezone.utc).isoformat(),
                 "note": f"backfilling {days}d of TED tenders, awards and PIN — check /api/stats in 2-5 min"},
                status_code=202,
            )
        except FileNotFoundError:
            return JSONResponse(
                {"ok": False, "error": "not running in Docker — run manually"},
                status_code=500,
            )

    @app.post("/api/reclassify-buyers")
    def reclassify_buyers(request: Request):
        """Recompute buyer_type for every row.

        New and updated rows get it in upsert_tender, but the column was added
        to a table with 16 000 rows already in it. This fills those without a
        resync — the classification is derived from columns we already hold,
        so it needs no network call.
        """
        _require_admin(request)
        from app.buyer_class import classify
        conn = connect(db)
        try:
            rows = conn.execute(
                "SELECT id, authority, buyer_city FROM tenders").fetchall()
            updates = [(classify(r["authority"] or "", r["buyer_city"]), r["id"])
                       for r in rows]
            conn.executemany("UPDATE tenders SET buyer_type = ? WHERE id = ?", updates)
            conn.commit()
            counts = {r[0]: r[1] for r in conn.execute(
                "SELECT buyer_type, COUNT(*) FROM tenders GROUP BY buyer_type")}
            return {"ok": True, "rows": len(updates), "counts": counts}
        finally:
            conn.close()

    @app.post("/api/repair-links")
    def repair_links(request: Request):
        """Repair tender links (2026-07 URL audit).

        1. ted / ted_awards / ted_pin: rebuild as /en/notice/-/detail/{nr}
           — the only form that renders in a browser. Both /en/notice/{nr}
           and /en/notice/{nr}/html bounce users to the TED homepage.
        2. mercell: delete all rows and re-sync. Old rows are keyed on
           unstable search-index ids (duplicates after Mercell
           re-indexes) and point at the dead /sv-SE/m/tender/ route.
           The scraper now keys on repsNoticeId, links to /tender/{id}
           and skips Mercell's TED mirrors.
        """
        _require_admin(request)
        conn = connect(db)
        try:
            ted_fixed = conn.execute(
                "UPDATE tenders SET tender_url = 'https://ted.europa.eu/en/notice/-/detail/' || source_id "
                "WHERE source_system IN ('ted', 'ted_awards', 'ted_pin') "
                "AND tender_url != 'https://ted.europa.eu/en/notice/-/detail/' || source_id"
            ).rowcount
            mercell_deleted = conn.execute(
                "DELETE FROM tenders WHERE source_system = 'mercell'"
            ).rowcount
            conn.commit()
        finally:
            conn.close()

        def resync():
            try:
                import scraper.mercell as mercell_mod
                mercell_mod.run(db)
            except Exception:
                LOG.exception("mercell resync after repair failed")

        threading.Thread(target=resync, daemon=True).start()
        return JSONResponse({
            "ok": True,
            "ted_urls_fixed": ted_fixed,
            "mercell_rows_deleted": mercell_deleted,
            "note": "mercell re-sync started — check /api/stats in ~2 min",
        })

    @app.post("/api/reset-ted")
    def reset_ted(request: Request, days: int = Query(default=180, ge=1, le=365)):
        """Purge and rebuild the three TED sources (2026-07 notice-type fix).

        The old scrapers filtered on legacy notice-subtype numbers, which the
        TED expert-search silently mapped to cn-standard. Result: `ted` mixed
        awards/PINs in with open tenders, and `ted_awards`/`ted_pin` were 100%
        duplicates of `ted` with no winner data. The scrapers now filter on
        notice-type (cn-* / can-* / pin-*). Old rows won't be overwritten by
        the new (different) publication numbers, so we delete first, then
        re-sync the three sources with a wider lookback.
        """
        _require_admin(request)
        conn = connect(db)
        try:
            deleted = conn.execute(
                "DELETE FROM tenders WHERE source_system IN ('ted', 'ted_awards', 'ted_pin')"
            ).rowcount
            conn.commit()
        finally:
            conn.close()

        def resync():
            import scraper.ted as ted_mod
            import scraper.ted_awards as awards_mod
            import scraper.ted_pin as pin_mod
            for name, mod in (("ted", ted_mod), ("ted_awards", awards_mod), ("ted_pin", pin_mod)):
                try:
                    mod.run(db, lookback_days=days)
                except Exception:
                    LOG.exception("%s re-sync after reset failed", name)

        threading.Thread(target=resync, daemon=True).start()
        return JSONResponse({
            "ok": True,
            "ted_rows_deleted": deleted,
            "lookback_days": days,
            "note": "TED re-sync started (ted, ted_awards, ted_pin) — check /api/stats in ~3-5 min",
        }, status_code=202)

    @app.post("/api/admin/query")
    async def admin_query(request: Request):
        """Read-only SQL access for maintenance and diagnostics.

        Requires ADMIN_API_KEY to be configured AND supplied — unlike the
        mutating endpoints this one fails closed when no key is set.
        SELECT/WITH single statements only; the connection is opened with
        PRAGMA query_only so writes are rejected at the SQLite level too.

        Body: {"sql": "SELECT ...", "params": [...]}
        Returns: {"columns": [...], "rows": [[...], ...], "truncated": bool}
        """
        if not ADMIN_API_KEY:
            raise HTTPException(status_code=403, detail="ADMIN_API_KEY not configured")
        _require_admin(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="invalid JSON body")
        sql = str(body.get("sql") or "").strip().rstrip(";").strip()
        params = body.get("params") or []
        if not sql:
            raise HTTPException(status_code=400, detail="missing sql")
        if ";" in sql:
            raise HTTPException(status_code=400, detail="single statement only")
        if sql.split(None, 1)[0].lower() not in ("select", "with"):
            raise HTTPException(status_code=400, detail="SELECT/WITH statements only")
        # In a worker thread, never on the event loop: on 14 December 2026 a
        # few heavy analysis queries here held the loop, every other request
        # waited, and the watchdog restarted the app. And cut off after
        # ADMIN_QUERY_MAX_S, so one cannot hold a thread and the database either.
        return await run_in_threadpool(_admin_query_run, sql, params)

    def _admin_query_run(sql: str, params: list):
        import time as _time
        conn = connect(db)
        deadline = _time.monotonic() + ADMIN_QUERY_MAX_S
        try:
            conn.execute("PRAGMA query_only = ON")
            # Called every 10,000 SQLite steps; a non-zero answer interrupts.
            conn.set_progress_handler(lambda: int(_time.monotonic() > deadline), 10_000)
            try:
                cur = conn.execute(sql, params)
                columns = [c[0] for c in cur.description or []]
                rows = cur.fetchmany(ADMIN_QUERY_MAX_ROWS + 1)
            except Exception as exc:
                if _time.monotonic() > deadline:
                    raise HTTPException(status_code=400, detail=(
                        f"query stopped after {ADMIN_QUERY_MAX_S} s: narrow it (by id or date) "
                        "so the site is not slowed"))
                raise HTTPException(status_code=400, detail=f"query failed: {exc}")
            truncated = len(rows) > ADMIN_QUERY_MAX_ROWS
            return JSONResponse({
                "columns": columns,
                "rows": [list(r) for r in rows[:ADMIN_QUERY_MAX_ROWS]],
                "truncated": truncated,
            })
        finally:
            conn.close()

    # ---- Knowledge base (criteria + questions) ----
    @app.get("/api/knowledge")
    def list_knowledge(
        request: Request,
        source: Optional[str] = Query(default=None, description="criteria | questions"),
        category: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    ) -> dict:
        conn = connect(db)
        try:
            where = []
            args: list = []
            if source:
                where.append("source_system = ?")
                args.append(source)
            if category:
                where.append("(category = ? OR subcategory = ?)")
                args.extend([category, category])
            if q:
                where.append("(title LIKE ? OR excerpt LIKE ? OR tags LIKE ?)")
                args.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
            where_sql = ("WHERE " + " AND ".join(where)) if where else ""
            total = conn.execute(
                f"SELECT COUNT(*) FROM knowledge {where_sql}", args
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT id, source_system, source_id, url, title, category, subcategory,
                       tags, excerpt, body, fetched_at
                FROM knowledge {where_sql}
                ORDER BY source_system, id
                LIMIT ? OFFSET ?
                """,
                args + [page_size, (page - 1) * page_size],
            ).fetchall()
            items = []
            for r in rows:
                d = dict(r)
                if d.get("tags"):
                    try:
                        d["tags"] = json.loads(d["tags"])
                    except Exception:
                        d["tags"] = []
                items.append(d)
            return {"items": items, "page": page, "page_size": page_size, "total": total}
        finally:
            conn.close()

    @app.get("/api/knowledge/stats")
    def knowledge_stats() -> dict:
        """Counts per source_system, and per top category."""
        conn = connect(db)
        try:
            by_source = conn.execute(
                "SELECT source_system, COUNT(*) as n FROM knowledge GROUP BY source_system"
            ).fetchall()
            by_category = conn.execute(
                "SELECT source_system, category, COUNT(*) as n FROM knowledge "
                "WHERE category IS NOT NULL AND category != '' "
                "GROUP BY source_system, category ORDER BY n DESC LIMIT 20"
            ).fetchall()
            return {
                "by_source": [dict(r) for r in by_source],
                "top_categories": [dict(r) for r in by_category],
            }
        finally:
            conn.close()

    @app.get("/kunskap", include_in_schema=False)
    def kunskap(
        request: Request,
        source: str = "",
        category: str = "",
        q: str = "",
        page: int = 1,
    ):
        """Browse the knowledge base — criteria and Q&A from UHM."""
        page = max(1, page)
        conn = connect(db)
        try:
            where = []
            args: list = []
            if source:
                where.append("source_system = ?")
                args.append(source)
            if category:
                where.append("(category = ? OR subcategory = ?)")
                args.extend([category, category])
            if q:
                where.append("(title LIKE ? OR excerpt LIKE ? OR tags LIKE ?)")
                args.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
            where_sql = ("WHERE " + " AND ".join(where)) if where else ""

            page_size = 20
            total = conn.execute(
                f"SELECT COUNT(*) FROM knowledge {where_sql}", args
            ).fetchone()[0]
            pages = max(1, (total + page_size - 1) // page_size)
            rows = conn.execute(
                f"""
                SELECT id, source_system, title, category, subcategory, tags, excerpt, url
                FROM knowledge {where_sql}
                ORDER BY source_system, category, id
                LIMIT ? OFFSET ?
                """,
                args + [page_size, (page - 1) * page_size],
            ).fetchall()
            items = []
            for r in rows:
                d = dict(r)
                if d.get("tags"):
                    try:
                        d["tags_list"] = json.loads(d["tags"])
                    except Exception:
                        d["tags_list"] = []
                items.append(d)

            # Top categories for filter sidebar
            top_categories = conn.execute(
                "SELECT source_system, category, COUNT(*) as n FROM knowledge "
                "WHERE category IS NOT NULL AND category != '' "
                "GROUP BY source_system, category ORDER BY n DESC LIMIT 15"
            ).fetchall()

            # Total counts per source
            source_counts = conn.execute(
                "SELECT source_system, COUNT(*) as n FROM knowledge GROUP BY source_system"
            ).fetchall()
            sc = {r["source_system"]: r["n"] for r in source_counts}

            return HTMLResponse(render("kunskap.html",
                q=q, source=source, category=category, page=page, pages=pages,
                total=total, items=items,
                top_categories=[dict(r) for r in top_categories],
                source_counts=sc, request=request,
            ))
        finally:
            conn.close()

    return app


# Lazy app creation so importing this module doesn't require DB
_app = None
def get_app():
    global _app
    if _app is None:
        _app = create_app()
        # Production entry point (uvicorn --factory): fill the usage cache
        # before the first reader of /analytics or /ops asks for it.
        usage_cache.for_db(DB_PATH).warm(every_s=usage_cache.KEEP_FRESH_S)
        related.warm(DB_PATH)
        suppliers.warm(DB_PATH)
        renewals.warm(DB_PATH)
    return _app


def HTMLResponse(html: str, status_code: int = 200):
    from fastapi.responses import HTMLResponse as _HR
    return _HR(html, status_code=status_code)
