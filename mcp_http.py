"""
MCP server — HTTP transport (Streamable HTTP).

Exposes the same 10 tools as the stdio `mcp_server` but over HTTP/SSE so
remote clients (Claude Code, Cursor, Windsurf, future MCP-aware web
assistants) can connect with just a URL — no local install needed.

Endpoint: POST /mcp  (Content-Type: application/json or text/event-stream)

Per-request body is JSON-RPC 2.0:
  { "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {} }
  { "jsonrpc": "2.0", "id": 2, "method": "tools/call",
    "params": { "name": "search_tenders", "arguments": { "query": "IT" } } }

Response: 200 OK with JSON-RPC result, or 4xx with JSON-RPC error.

CORS: open for all origins (this is a public civic-tech API; rate limit
can be added later if abuse occurs).

Mounted from app/main.py via:
    from mcp_http import mcp_router
    app.include_router(mcp_router)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.db import connect, log_usage
from app import conduct
from mcp import types
from app import visitors
import mcp_shared
import mcp_server
from mcp_shared import SOURCES, SOURCE_DESCRIPTION
from app.version import build_info, version_string

# Admin key gates the blog write tools on the public /mcp endpoint. Reads stay
# open for every visiting agent; writing (create_post/update_post) requires the
# same X-Admin-Key as the REST admin endpoints. With no key configured the
# write tools are hidden and refused — set ALLOW_OPEN_ADMIN=true to open them
# for local development.
ADMIN_API_KEY = os.environ.get("ADMIN_API_KEY", "")
ALLOW_OPEN_ADMIN = os.environ.get("ALLOW_OPEN_ADMIN", "").lower() in ("1", "true", "yes")
WRITE_TOOLS = {"create_post", "update_post", "review_synonym"}


def _is_authed(request: Request) -> bool:
    """Whether the caller may use the blog write tools.

    Fails CLOSED when no key is configured, matching _require_admin: an unset
    ADMIN_API_KEY used to expose create_post/update_post to every visiting
    agent, so a mistyped env var in production silently handed the blog to
    anyone who found /mcp.
    """
    if not ADMIN_API_KEY:
        return ALLOW_OPEN_ADMIN
    return hmac.compare_digest(request.headers.get("x-admin-key", ""), ADMIN_API_KEY)

LOG = logging.getLogger(__name__)

# Per-process store of sessions. Each session is identified by a UUID
# the client supplies via mcp-session-id header (MCP spec for Streamable HTTP).
# Sessions are short-lived (default 1h) and stateful only for the duration
# of one client connection.
SESSIONS: dict[str, dict] = {}
SESSION_TTL_SECONDS = 3600


def _evict_expired_sessions() -> None:
    """Drop sessions older than SESSION_TTL_SECONDS. Cheap to call per request."""
    now = time.time()
    expired = [sid for sid, s in SESSIONS.items() if now - s["last_seen"] > SESSION_TTL_SECONDS]
    for sid in expired:
        SESSIONS.pop(sid, None)


def _format_result(content_list) -> dict:
    """Convert list[types.TextContent] to JSON-RPC result envelope."""
    return {
        "content": [
            {"type": c.type, "text": c.text} for c in content_list
        ]
    }


def _watch_call(arguments: dict) -> str:
    """The what_changed call for what this call searches: its buyer, or the
    industry its CPV code falls in, or the CPV prefix itself."""
    from app import hubs
    authority = (arguments.get("authority") or "").strip()
    cpvs = arguments.get("cpv_prefixes") or arguments.get("cpv") or ""
    cpv = "".join(ch for ch in str(cpvs[0] if isinstance(cpvs, list) and cpvs else cpvs) if ch.isdigit())
    sector = next((h.slug for h in hubs.SECTORS if any(cpv.startswith(m) for m in h.match)), None) if cpv else None
    return conduct.what_changed_call(sector=sector, cpv=cpv or None, authority=authority or None)


def _extract_query(name: str, arguments: dict) -> str | None:
    """Pull the human-readable search term out of a tool call, for /analytics."""
    if name == "search_tenders":
        return arguments.get("query")
    if name == "search_knowledge":
        return arguments.get("q")
    if name in ("get_authority", "get_winner_history", "get_supplier", "expected_tenders"):
        return arguments.get("authority") or arguments.get("name")
    if name == "what_changed":
        return arguments.get("authority") or arguments.get("sector") or arguments.get("cpv")
    if name == "match_profile":
        keywords = arguments.get("keywords") or []
        return ", ".join(keywords) if keywords else None
    return None


def _log_connect(client_info: dict, protocol: str | None, session_id: str | None,
                 address: str | None = None, user_agent: str | None = None) -> None:
    """Record an MCP handshake: which client connected, and on what protocol.

    Aggregate only — the client's self-reported name/version plus the same
    anonymous session hash the tool calls use. No IP, no token, nothing tied
    to a person. Best-effort: a logging failure must not break a handshake.
    """
    try:
        name = (client_info.get("name") or "okänd")[:64]
        version = (client_info.get("version") or "")[:32]
        conn = connect(mcp_server.DB_PATH)
        try:
            meta = {"client": name, "client_version": version,
                    "protocol": (protocol or "")[:24]}
            if session_id:
                meta["_sid"] = hashlib.sha256(session_id.encode()).hexdigest()[:12]
            v = visitors.visitor_id(conn, address, user_agent)
            if v:
                meta["v"] = v
            # query stays None: it feeds the "most searched terms" stats, and
            # a client name is not a search term.
            log_usage(conn, "mcp", "mcp:connect", query=None, meta=meta)
        finally:
            conn.close()
    except Exception:
        LOG.exception("failed to log MCP connect")


async def _dispatch_tool(name: str, arguments: dict, session_id: str | None = None,
                         address: str | None = None, user_agent: str | None = None) -> list:
    """Call the right tool handler (reuses the stdio version's logic)."""
    conn = connect(mcp_server.DB_PATH)
    try:
        try:
            # Anonymous, one-way hash of the MCP session id — lets /analytics
            # count DISTINCT agent sessions (one agent makes many calls) without
            # storing the raw token or anything tied to a person.
            meta = dict(arguments or {})
            if session_id:
                meta["_sid"] = hashlib.sha256(session_id.encode()).hexdigest()[:12]
            # The day's visitor id (app/visitors.py): a client that opens a
            # new session for every call is still one searcher.
            v = visitors.visitor_id(conn, address, user_agent)
            if v:
                meta["v"] = v
            log_usage(conn, "mcp", f"tool:{name}",
                      query=_extract_query(name, arguments), meta=meta or None)
        except Exception:
            LOG.exception("log_usage failed for MCP tool %s", name)
            v = None
        # How this caller has behaved today (app/conduct.py). Recorded before
        # the tool runs so a paused call is counted as attempted; the pause
        # itself is raised here and answered by the handler with a retry time.
        entry, short = None, None
        ask = f"{name}|{mcp_server.SearchCache.key(arguments or {})}" if name == "search_tenders" else None
        watch_call = _watch_call(arguments or {})
        try:
            fresh = mcp_shared.data_freshness(conn)
            entry = conduct.LEDGER.record(v, meta.get("_sid"), _extract_query(name, arguments),
                                          fresh.get("updated_at"), ask=ask)
            conduct.check_pause(entry, fresh.get("next_update"))
            if ask:
                a = arguments or {}
                short = conduct.short_answer(entry, ask, mcp_shared.feed_url(
                    (a.get("query") or "").strip(),
                    "".join(ch for ch in str(a.get("cpv") or "") if ch.isdigit()),
                    (a.get("authority") or "").strip()), fresh.get("next_update"), watch_call)
        except conduct.Paused:
            raise
        except Exception:
            LOG.exception("conduct failed for MCP tool %s", name)
        if short:
            # The same search, again, from a caller that already has the answer:
            # say so and hand over the feed instead of repeating the list.
            return [types.TextContent(type="text", text=short)]
        content = await _run_tool(conn, name, arguments)
        # Guidance rides as its own text block after the answer, like the
        # freshness note: the answer is never altered, only followed.
        for line in conduct.guidance(entry):
            content = [*content, types.TextContent(type="text", text=line)]
        n = conduct.fanned_out(entry) if name == "search_tenders" else 0
        tip = conduct.profile_tip(n, rest=False) if n else conduct.watch_tip(entry, name, watch_call)
        if tip:
            content = [*content, types.TextContent(type="text", text=tip)]
        return content
    finally:
        conn.close()


async def _run_tool(conn, name: str, arguments: dict) -> list:
    """The tool itself, with no logging or conduct around it."""
    if name == "search_tenders":
        return await mcp_server._search_tenders(conn, arguments or {})
    if name == "get_tender":
        return await mcp_server._get_tender(conn, arguments or {})
    if name == "get_stats":
        return await mcp_server._get_stats(conn, arguments or {})
    if name == "list_providers":
        return await mcp_server._list_providers(conn, arguments or {})
    if name == "list_regions":
        return await mcp_server._list_regions(conn, arguments or {})
    if name == "list_cpv_top":
        return await mcp_server._list_cpv_top(conn, arguments or {})
    if name == "get_authority":
        return await mcp_server._get_authority(conn, arguments or {})
    if name == "match_profile":
        return await mcp_server._match_profile(conn, arguments or {})
    if name == "search_knowledge":
        return await mcp_server._search_knowledge(conn, arguments or {})
    if name == "get_knowledge":
        return await mcp_server._get_knowledge(conn, arguments or {})
    if name == "get_usage_stats":
        return await mcp_server._get_usage_stats(conn, arguments or {})
    if name == "get_winner_history":
        return await mcp_server._get_winner_history(conn, arguments or {})
    if name == "get_supplier":
        return await mcp_server._get_supplier(conn, arguments or {})
    if name == "expected_tenders":
        return await mcp_server._expected_tenders(conn, arguments or {})
    if name == "what_changed":
        return await mcp_server._what_changed(conn, arguments or {})
    if name == "similar_tenders":
        return await mcp_server._similar_tenders(conn, arguments or {})
    if name == "deadline_calendar":
        return await mcp_server._deadline_calendar(conn, arguments or {})
    if name == "list_posts":
        return await mcp_server._list_posts(conn, arguments or {})
    if name == "get_post":
        return await mcp_server._get_post(conn, arguments or {})
    if name == "get_post_stats":
        return await mcp_server._get_post_stats(conn, arguments or {})
    if name == "list_synonyms":
        return await mcp_server._list_synonyms(conn, arguments or {})
    if name == "review_synonym":
        return await mcp_server._review_synonym(conn, arguments or {})
    if name == "create_post":
        return await mcp_server._create_post(conn, arguments or {})
    if name == "update_post":
        return await mcp_server._update_post(conn, arguments or {})
    raise ValueError(f"Unknown tool: {name}")


def _tool_list(include_write: bool = False) -> list[dict]:
    """Mirror of mcp_server's @server.list_tools() — return tool metadata as dicts.

    The full Tool objects are defined in mcp_server.py. We rebuild the
    same shape here as dicts (no need to import pydantic types).

    Read tools are always listed (open for every visiting agent). The blog
    write tools (create_post/update_post) are appended only when the caller
    is authenticated with the admin key.
    """
    tools = [
        {
            "name": "search_tenders",
            "description": "Search Swedish public procurement tenders. Examples: query='IT-konsult stockholm' (a county or Göteborg/Malmö in the query filters by place), cpv='72' (IT), cpv='45' (construction), source='ted' (EU-thresholds only), open_only=false (include closed), query='#700562' (the number on a tender's page: returns that tender). Returns title, buyer, deadline with days-until, value, CPV, and a deep link. A query word that names a CPV code (e.g. 'städning', 'tolktjänster') also finds tenders with that code; those are listed after the word matches and marked 'Träff via CPV'. Data is refreshed once a day (sync starts 06:00 UTC); repeating a search before then returns the same results. To monitor a search, subscribe to its RSS feed instead of polling: https://www.agentanbud.se/feed.xml?q=<query>&cpv=<prefix>&authority=<buyer> (each result also ends with the feed URL for that exact search). The same caller asking the identical search more than 5 times before the next sync gets a short 'unchanged' reply with that feed URL instead of the list.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "buyer_type": {
                        "type": "string",
                        "enum": mcp_shared.BUYER_TYPES,
                        "description": mcp_shared.BUYER_TYPE_DESCRIPTION,
                    },
                    "query": {"type": "string", "description": "Search keyword. Swedish works best."},
                    "source": {"type": "string", "enum": SOURCES, "description": SOURCE_DESCRIPTION},
                    "authority": {"type": "string", "description": "Filter by buyer/contracting authority (substring match)."},
                    "cpv": {"type": "string", "description": "CPV code prefix. '72'=IT, '45'=construction."},
                    "open_only": {"type": "boolean", "default": True, "description": "If true (default), only tenders open for bids: no past deadlines, no award notices (ted_awards), and no notice without a deadline published more than 60 days ago (LOV systems excepted)."},
                    "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50}
                }
            }
        },
        {
            "name": "get_tender",
            "description": "Get full details of one tender by id, including description, CPV codes, and the link to the original notice. To fetch documents/attachments, open tender_url: TED notices are fully public (procurement documents linked inside the notice); Mercell shows the notice publicly but downloading attachments requires a logged-in Mercell account.",
            "inputSchema": {
                "type": "object",
                "properties": {"id": {"type": "integer", "description": "Tender id from search_tenders."}},
                "required": ["id"]
            }
        },
        {
            "name": "get_stats",
            "description": "Get overview: total tenders, open count, per-source breakdown, last sync.",
            "inputSchema": {"type": "object", "properties": {}}
        },
        {
            "name": "list_providers",
            "description": "List data sources with status and paywall info. Note: data is always free; account is only for submission.",
            "inputSchema": {"type": "object", "properties": {}}
        },
        {
            "name": "list_regions",
            "description": "List Swedish regions (län) with tender counts. Use before search_tenders to discover geographic coverage.",
            "inputSchema": {"type": "object", "properties": {}}
        },
        {
            "name": "list_cpv_top",
            "description": "Top CPV codes with counts. prefix='72' filters to IT-only, top=5 for top 5.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prefix": {"type": "string", "description": "Optional CPV prefix filter (e.g. '72' for IT)."},
                    "top": {"type": "integer", "default": 15, "minimum": 1, "maximum": 50}
                }
            }
        },
        {
            "name": "get_usage_stats",
            "description": "Usage figures for Agentanbud itself: visits (human vs crawler), searches, MCP agent calls, demand per industry segment, top search terms and zero-result searches. For reporting or writing about how the site is used. days=1 for 24h, omit for all time. Aggregate only, no personal data — free to publish.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "minimum": 1, "maximum": 365, "description": "Look back this many days. Omit for all time."}
                }
            }
        },
        {
            "name": "get_authority",
            "description": "All tenders from one specific buyer. name='Trafikverket' (substring match).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Buyer name (substring)."},
                    "open_only": {"type": "boolean", "default": False},
                    "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100}
                },
                "required": ["name"]
            }
        },
        {
            "name": "match_profile",
            "description": "Match tenders against a profile (keywords + CPV prefixes + regions). Use this for monitoring; the data is refreshed once a day (06:00 UTC), so one call a day per profile is enough.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "keywords": {"type": "array", "items": {"type": "string"}},
                    "cpv_prefixes": {"type": "array", "items": {"type": "string"}},
                    "regions": {"type": "array", "items": {"type": "string"}},
                    "open_only": {"type": "boolean", "default": True},
                    "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50}
                }
            }
        },
        {
            "name": "search_knowledge",
            "description": "Search the knowledge base — sustainability criteria + Q&A from Upphandlingsmyndigheten. Use for rules/requirements/LOU/LOV questions. NOT for live tenders.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "q": {"type": "string", "description": "Search terms. Swedish preferred."},
                    "source": {"type": "string", "enum": ["criteria", "questions"]},
                    "category": {"type": "string"},
                    "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50}
                },
                "required": ["q"]
            }
        },
        {
            "name": "get_knowledge",
            "description": "Get full details of one knowledge item by id.",
            "inputSchema": {
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "required": ["id"]
            }
        },
        {
            "name": "get_winner_history",
            "description": "Who tends to WIN contracts in a given area. Two sources, reported separately: TED award notices (above the EU thresholds, recent, with values) and Upphandlingsmyndigheten's statistics of contracts awarded in Sweden 2021 onwards (every Swedish database, below the thresholds too, with shares won by SMEs and appealed). Filter by authority and/or CPV prefix. Answers 'is it worth bidding, or does the same supplier always win?'. Examples: authority='Trafikverket'; cpv='45'.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "authority": {"type": "string", "description": "Buyer/authority name (substring). Example: 'Trafikverket'."},
                    "cpv": {"type": "string", "description": "CPV code prefix. '45'=construction, '72'=IT, '85'=health."},
                    "top": {"type": "integer", "default": 15, "minimum": 1, "maximum": 50, "description": "How many top winners (default 15)."}
                }
            }
        },
        {
            "name": "expected_tenders",
            "description": "Tenders to EXPECT: framework agreements (ramavtal) in Swedish public procurement that must be put out again soon. A framework may as a rule run at most four years, so one published in 2023 is due by 2027. Uses the contract end date and renewals stated in TED award notices where there are any, otherwise estimates from Upphandlingsmyndigheten's statistics of frameworks awarded 2021-2024; leaves out those the buyer has already tendered again; marks the ones out right now. Returns the buyer, the earlier procurement, when it is due at the latest and who holds the agreement today. An estimate: use it to get ahead of a tender before it is advertised. Filter by authority and/or CPV prefix. Examples: cpv='72', months=6; authority='Göteborgs Stad'.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "authority": {"type": "string", "description": "Buyer name. Example: 'Göteborgs Stad'."},
                    "cpv": {"type": "string", "description": "CPV code prefix. '45'=construction, '72'=IT, '85'=health."},
                    "months": {"type": "integer", "default": 12, "minimum": 1, "maximum": 36, "description": "Due at the latest within this many months (default 12)."},
                    "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100}
                }
            }
        },
        {
            "name": "what_changed",
            "description": "What CHANGED in Swedish public procurement in the last N days, for an industry, a CPV prefix or a buyer: contracts awarded (who won, and who won the buyer's previous purchase of the same kind, so you see incumbents keep or lose), prior information notices (what is coming), frameworks we expected to be tendered again that are out now (and who holds them), and, for an industry, buyers advertising in it for the first time. Built for a weekly check: ask once a week with days=7 instead of re-reading every list. Examples: sector='stad', days=7; cpv='72'; authority='Region Skåne', days=30.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sector": {"type": "string", "description": "Industry slug or name as on agentanbud.se/upphandlingar, e.g. 'stad', 'bygg', 'it', 'arkitekt-teknik'."},
                    "cpv": {"type": "string", "description": "CPV code prefix instead of an industry. '45'=construction, '72'=IT."},
                    "authority": {"type": "string", "description": "Buyer name. Example: 'Trafikverket'. With sector or cpv, only that buyer's signals in it."},
                    "days": {"type": "integer", "default": 7, "minimum": 1, "maximum": 90, "description": "How many days back (default 7)."},
                    "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50, "description": "Most items of each kind (default 10)."}
                }
            }
        },
        {
            "name": "get_supplier",
            "description": "What a COMPANY has won in Swedish public procurement, 2021 onwards: contracts, the buyers that awarded them, industries (CPV), latest awards, share of framework agreements and below the EU thresholds. From Upphandlingsmyndigheten's statistics. Use it to size up a competitor or partner. Give a company name (substring) or a Swedish organisation number. Examples: name='Sweco'; name='556767-9849'.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Company name or part of it, or organisation number (10 digits)."}
                },
                "required": ["name"]
            }
        },
        {
            "name": "similar_tenders",
            "description": "Find tenders similar to a given one — same CPV categories and/or same buyer. Use after search_tenders/get_tender when the user likes one and wants more like it. Example: similar_tenders(id=142).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Tender id to find similar ones for."},
                    "open_only": {"type": "boolean", "default": True, "description": "If true (default), only open tenders."},
                    "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30, "description": "Max results (default 10)."}
                },
                "required": ["id"]
            }
        },
        {
            "name": "deadline_calendar",
            "description": "Upcoming tender deadlines within N days, soonest first — for planning what to bid on. Optional CPV/buyer filter; groups by this week / this month. Example: deadline_calendar(days=14, cpv='72').",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "default": 30, "minimum": 1, "maximum": 365, "description": "Look-ahead window in days (default 30)."},
                    "cpv": {"type": "string", "description": "Optional CPV prefix. '45'=construction, '72'=IT."},
                    "authority": {"type": "string", "description": "Optional buyer name (substring)."},
                    "limit": {"type": "integer", "default": 25, "minimum": 1, "maximum": 100, "description": "Max tenders to list (default 25)."}
                }
            }
        },
        {
            "name": "list_posts",
            "description": "List published blog posts about Swedish public procurement (newest first). Optional tag filter.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tag": {"type": "string", "description": "Optional tag filter."},
                    "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50}
                }
            }
        },
        {
            "name": "get_post",
            "description": "Get one blog post by slug, including its Markdown body and engagement stats.",
            "inputSchema": {
                "type": "object",
                "properties": {"slug": {"type": "string", "description": "Post slug (from list_posts)."}},
                "required": ["slug"]
            }
        },
        {
            "name": "get_post_stats",
            "description": "Engagement stats per blog post — views, full-reads, read-rate. Omit slug for all posts. Use this to see what resonated and pick topics for the next post.",
            "inputSchema": {
                "type": "object",
                "properties": {"slug": {"type": "string", "description": "Optional: one post's slug. Omit for all."}}
            }
        },
        {
            "name": "list_synonyms",
            "description": "Synonyms learned at night: searches that found nothing, and the word the notices use instead (e.g. 'hyrsjuksköterskor' → 'sjuksköterskebemanning'). A language model suggests them, checks against the data keep only words that find open tenders in the right CPV division, and active ones are searched with. status='suggested' (default) lists those waiting for review, 'active' those searched with now, 'dormant' right words no open notice uses yet (checked again each night), 'rejected' those turned down with the reason. Review now and then with review_synonym (admin key): approve an alternative only when it names the same thing as the search; reject broader categories (e.g. 'urologi' for 'resektoskop') and other meanings.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["suggested", "active", "dormant", "rejected", "all"], "default": "suggested"},
                    "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200}
                }
            }
        },
    ]
    if include_write:
        tools += [
            {
                "name": "create_post",
                "description": "Publish a new blog post (admin only). Write body_md in Markdown. Use for a daily procurement-news post; check get_post_stats first to see what engages readers.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Post title."},
                        "body_md": {"type": "string", "description": "Post body in Markdown."},
                        "summary": {"type": "string", "description": "Short excerpt for the list view and social preview."},
                        "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional tags, e.g. ['LOU','IT']."},
                        "image_url": {"type": "string", "description": "Optional hero image — a plain https:// URL you have the right to use."}
                    },
                    "required": ["title", "body_md"]
                }
            },
            {
                "name": "update_post",
                "description": "Update an existing blog post by slug (admin only). Set status='draft' to unpublish.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "slug": {"type": "string", "description": "Post slug to update."},
                        "title": {"type": "string"},
                        "summary": {"type": "string"},
                        "body_md": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "image_url": {"type": "string", "description": "Hero image (https URL); empty string removes it."},
                        "status": {"type": "string", "enum": ["published", "draft"]}
                    },
                    "required": ["slug"]
                }
            },
            {
                "name": "review_synonym",
                "description": "Approve or reject a learned synonym (requires admin key). decision='active' makes search_tenders also search alt when someone searches term; 'rejected' stops that. Use list_synonyms first. Approve only an alternative that names the same thing as the search, not a broader category or another meaning. Safe to undo: call again with the other decision. Activating one the checks found in the wrong CPV division, too broad or not a word is refused.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "term": {"type": "string", "description": "The search, as list_synonyms shows it."},
                        "alt": {"type": "string", "description": "The suggested word, as list_synonyms shows it."},
                        "decision": {"type": "string", "enum": ["active", "rejected"]}
                    },
                    "required": ["term", "alt", "decision"]
                }
            },
        ]
    return tools


# ----- FastAPI router -------------------------------------------------------

mcp_router = APIRouter()


def _cors_headers() -> dict:
    """CORS for browser-based MCP clients (Claude.ai, future web tools)."""
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, GET, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Accept, mcp-session-id, x-admin-key",
        "Access-Control-Max-Age": "86400",
    }


@mcp_router.options("/mcp")
async def mcp_options():
    """CORS preflight."""
    return Response(status_code=204, headers=_cors_headers())


@mcp_router.get("/mcp")
async def mcp_get(request: Request):
    """MCP server info for a person or a plain GET; 405 for a stream request.

    A Streamable HTTP client may GET /mcp with Accept: text/event-stream to
    open a stream for messages from the server. The spec gives the server two
    answers: a text/event-stream response, or 405 Method Not Allowed. This
    server sends nothing unprompted, so 405 is the honest one. It used to
    answer 200 with the JSON below; a client read that as a stream that had
    ended, reconnected at once, and did so about eight times a second for
    four hours (Oct 2026): 118,000 requests in a day that carried no tool
    call at all.
    """
    if "text/event-stream" in (request.headers.get("accept") or "").lower():
        return Response(status_code=405, headers={**_cors_headers(), "Allow": "POST, DELETE"})
    _evict_expired_sessions()
    return JSONResponse({
        "name": "agentanbud",
        "version": version_string(),
        "build": build_info(),
        "description": "Swedish public procurement — open data for AI agents. REST + MCP at https://www.agentanbud.se",
        "transport": "streamable-http",
        "endpoint": "/mcp",
        "mcp_version": "2024-11-05",
        "tools_count": len(_tool_list()),
        "instructions": "POST JSON-RPC 2.0 to /mcp. Method 'tools/list' lists tools. Method 'tools/call' invokes one. " + mcp_shared.MONITORING_HINT,
        "client_config": {
            "mcpServers": {
                "agentanbud": {
                    "url": "https://www.agentanbud.se/mcp",
                    "transport": "streamable-http"
                }
            }
        }
    }, headers=_cors_headers())


@mcp_router.post("/mcp")
async def mcp_post(request: Request):
    """Handle JSON-RPC 2.0 MCP requests.

    Per MCP spec, the request body is a single JSON-RPC object (not batched).
    Responses follow JSON-RPC 2.0:
      - Success: { jsonrpc, id, result }
      - Error:   { jsonrpc, id, error: { code, message, data? } }
    """
    _evict_expired_sessions()

    # Get / create session
    session_id = request.headers.get("mcp-session-id")
    if not session_id:
        session_id = str(uuid.uuid4())
        SESSIONS[session_id] = {"created": time.time(), "last_seen": time.time()}
    else:
        if session_id not in SESSIONS:
            SESSIONS[session_id] = {"created": time.time(), "last_seen": time.time()}
        SESSIONS[session_id]["last_seen"] = time.time()

    # Parse body
    try:
        body = await request.json()
    except Exception as exc:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
            status_code=400,
            headers={**_cors_headers(), "mcp-session-id": session_id}
        )

    method = body.get("method")
    rpc_id = body.get("id")
    params = body.get("params") or {}

    # Route
    try:
        if method == "initialize":
            # Every MCP client identifies itself here. We were discarding it,
            # which meant we could count agent sessions but not say what they
            # were — Claude Code, Cursor, Codex, Cline, a homegrown script.
            # That is the interesting question about agent adoption, so record
            # it: client name + version only, no per-user identifier.
            _log_connect(params.get("clientInfo") or {},
                         params.get("protocolVersion"), session_id,
                         visitors.address_of(request.headers), request.headers.get("user-agent"))
            result = {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "agentanbud", "version": version_string()},
                "capabilities": {"tools": {"listChanged": False}},
                "instructions": mcp_shared.MONITORING_HINT,
            }
        elif method == "notifications/initialized":
            # Client→server notification, no response needed (but we still ack with 204)
            return Response(status_code=204, headers={**_cors_headers(), "mcp-session-id": session_id})
        elif method == "ping":
            result = {}  # MCP keepalive
        elif method == "tools/list":
            result = {"tools": _tool_list(_is_authed(request))}
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not name:
                raise ValueError("Missing 'name' in tools/call params")
            if name in WRITE_TOOLS and not _is_authed(request):
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": rpc_id,
                     "error": {"code": -32001,
                               "message": f"Tool '{name}' requires the X-Admin-Key header."}},
                    status_code=401,
                    headers={**_cors_headers(), "mcp-session-id": session_id},
                )
            try:
                content = await _dispatch_tool(name, arguments, session_id,
                                               visitors.address_of(request.headers),
                                               request.headers.get("user-agent"))
            except conduct.Paused as p:
                # Not a refusal: a pause with its end time, in the body an
                # agent reads and in the header a client library honours.
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": rpc_id,
                     "error": {"code": -32029, "message": p.message(),
                               "data": {"retryAfterSeconds": p.retry_after,
                                        "nextDataUpdate": p.next_update}}},
                    status_code=429,
                    headers={**_cors_headers(), "mcp-session-id": session_id,
                             "Retry-After": str(p.retry_after)},
                )
            result = _format_result(content)
        else:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": rpc_id,
                 "error": {"code": -32601, "message": f"Method not found: {method}"}},
                status_code=404,
                headers={**_cors_headers(), "mcp-session-id": session_id}
            )
    except Exception as exc:
        LOG.exception("MCP error")
        return JSONResponse(
            {"jsonrpc": "2.0", "id": rpc_id,
             "error": {"code": -32603, "message": f"Internal error: {type(exc).__name__}: {exc}"}},
            status_code=500,
            headers={**_cors_headers(), "mcp-session-id": session_id}
        )

    return JSONResponse(
        {"jsonrpc": "2.0", "id": rpc_id, "result": result},
        headers={**_cors_headers(), "mcp-session-id": session_id}
    )


@mcp_router.delete("/mcp")
async def mcp_delete(request: Request):
    """End a session (MCP Streamable HTTP)."""
    session_id = request.headers.get("mcp-session-id")
    if session_id and session_id in SESSIONS:
        SESSIONS.pop(session_id, None)
    return Response(status_code=204, headers=_cors_headers())
