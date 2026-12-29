"""
MCP-server för Agentanbud — stdio-transport.

Wraps Agentanbud's REST API as MCP tools so Claude Code / Kilo Code / Cline /
any MCP-kompatibel klient kan söka och läsa svenska upphandlingar.

Följer best practices för LLM-tool-design:
- Korta descriptions (1 mening + exempel)
- Tydliga enums (inga hallucinerade parametrar)
- Säkra defaults (open_only=true)
- Markdown-formaterad output (LLM-vänlig)
- Paywall/auth info per källa (agenten vet om konto krävs)

Användning:
  python -m mcp_server

Claude Desktop config:
  {"mcpServers": {"agentanbud": {"command": "python", "args": ["-m", "mcp_server"]}}}
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
import mcp_shared
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import mcp.server.stdio
import mcp.types as types
from mcp.server import Server

# Reuse Agentanbud's DB layer
sys.path.insert(0, str(Path(__file__).parent))
from mcp_shared import SOURCES, SOURCE_DESCRIPTION  # noqa: E402
from app.insights import format_usage_markdown  # noqa: E402
from app.search import (build_match, build_match_scoped, match_subquery,  # noqa: E402
                        like_floor_sql, like_pattern, rank_order_sql, split_place,
                        place_sql, cpv_for_query, cpv_sql)
from app.db import (  # noqa: E402
    connect,
    create_post as _db_create_post,
    update_post as _db_update_post,
)

DB_PATH = os.environ.get("DB_PATH", "/data/application.db")

# mcp 1.x registers handlers with @server.list_tools() / @server.call_tool()
# decorators. mcp 2.0 removed those and takes on_list_tools / on_call_tool
# callbacks on the constructor instead — an unpinned upgrade to 2.x took the
# site down once (see requirements.txt). Detect which API is present and
# register accordingly, so the same code runs on both.
MCP_V1 = hasattr(Server, "list_tools")


# ----- Provider metadata (paywall/auth info) -------------------------------

PROVIDERS = {
    "mercell": {
        "name": "Mercell",
        "url": "https://search-service-api.discover.app.mercell.com/",
        "auth": "open",  # data is open, but to APPLY you need an account
        "data_status": "live",
    },
    "ted": {
        "name": "TED EU",
        "url": "https://ted.europa.eu/",
        "auth": "open",  # fully public, no account needed
        "data_status": "live",
    },
    "ted_pin": {
        "name": "TED EU PIN",
        "url": "https://api.ted.europa.eu/v3/notices/search",
        "auth": "open",
        "data_status": "live",
        "note": "Prior Information Notices — upphandlingar som planeras, innan formell annons.",
    },
    "lov": {
        "name": "Upphandlingsmyndigheten LOV",
        "url": "https://www.upphandlingsmyndigheten.se/hitta-lov-uppdrag/",
        "auth": "open",  # att ansöka kräver konto hos kommunen, men data är publikt
        "data_status": "live",
        "note": "Valfrihetssystem — hemtjänst, äldreboende, personlig assistans etc. Inga deadlines, löpande ansökan.",
    },
    "criteria": {
        "name": "Upphandlingsmyndigheten Hållbarhetskriterier",
        "url": "https://www.upphandlingsmyndigheten.se/kriterier/",
        "auth": "open",
        "data_status": "live",
        "note": "Hållbarhetskrav per bransch — IT, transport, livsmedel, bygg etc. Använd som referens vid anbudsskrivning.",
        "type": "knowledge",
    },
    "questions": {
        "name": "Upphandlingsmyndigheten Frågeportalen",
        "url": "https://www.upphandlingsmyndigheten.se/fragor-och-svar/",
        "auth": "open",
        "data_status": "live",
        "note": "Q&A om LOU, LOV, tröskelvärden, direktupphandling etc. från Upphandlingsmyndighetens jurister.",
        "type": "knowledge",
    },
    "tendsign": {
        "name": "Tendsign (Visma)",
        "url": "https://tendsign.com/",
        "auth": "required",  # to apply
        "data_status": "not_implemented",
    },
    "eavrop": {
        "name": "e-Avrop",
        "url": "https://www.e-avrop.com/",
        "auth": "required",
        "data_status": "not_implemented",
    },
    "kommersannons": {
        "name": "Kommersannons",
        "url": "https://www.kommersannons.se/elite/notice/noticelist.aspx",
        "auth": "required",  # annonsen är publik, men anbud lämnas inloggad
        "data_status": "live",
        "note": "Mest kommuner och kommunala bolag, ofta under EU:s tröskelvärden. "
                "Bara annonser som inte redan finns via Mercell eller TED.",
    },
    "clira": {
        "name": "Clira (Esource)",
        "url": "https://esource.clira.io/",
        "auth": "required",  # plus it's a paid SaaS
        "data_status": "not_implemented",
    },
}


# ----- Helpers ---------------------------------------------------------------

def _row_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("cpv_codes", "raw_json"):
        if d.get(k) and isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except Exception:
                pass
    return d


def _days_until(date_str: Optional[str]) -> Optional[int]:
    if not date_str:
        return None
    try:
        dt = datetime.fromisoformat(date_str[:19])
        return (dt - datetime.now()).days
    except Exception:
        return None


def _format_tender(t: dict) -> str:
    """Format a tender as readable markdown for the LLM."""
    src = t.get("source_system", "")
    provider = PROVIDERS.get(src, {})

    lines = [f"**{t.get('title') or '(utan titel)'}**"]
    lines.append(f"Upphandlare: {t.get('authority') or '—'} | Plats: {t.get('region') or '—'}")
    lines.append(f"Källa: {provider.get('name', src)} | Publicerad: {(t.get('published_at') or '—')[:10]}")

    if t.get("deadline"):
        days = _days_until(t.get("deadline"))
        if days is not None:
            if days < 0:
                lines.append(f"Deadline: {t['deadline'][:10]} — STÄNGD ({abs(days)} dagar sedan)")
            elif days <= 3:
                lines.append(f"Deadline: {t['deadline'][:10]} — ⚠️ BRÅDSKANDE ({days} dagar kvar)")
            elif days <= 14:
                lines.append(f"Deadline: {t['deadline'][:10]} — {days} dagar kvar (snart)")
            else:
                lines.append(f"Deadline: {t['deadline'][:10]} — {days} dagar kvar")

    if t.get("value"):
        lines.append(f"Värde: {t['value']:,.0f} SEK")
    if t.get("procedure"):
        lines.append(f"Procedur: {t['procedure']}")
    if t.get("contract_type"):
        lines.append(f"Avtalstyp: {t['contract_type']}")
    if t.get("cpv_codes"):
        cpv = t["cpv_codes"] if isinstance(t["cpv_codes"], list) else []
        if cpv:
            lines.append(f"CPV: {', '.join(str(c) for c in cpv[:5])}")

    lines.append("")
    lines.append(f"🔗 Länk: {t.get('tender_url') or t.get('source_url') or '—'}")
    # Per-source guidance so an agent knows what it can do at the link
    if src == "mercell":
        lines.append(
            "ℹ️  Annonsen på länken är publik. Bilagor/upphandlingsdokument och "
            "anbudsinlämning kräver inloggat Mercell-konto — om din användare har "
            "ett: logga in, öppna länken och hämta bilagorna under 'Documents'."
        )
    elif src in ("ted", "ted_awards", "ted_pin"):
        lines.append(
            "✅ TED är helt publikt — hela annonsen syns utan konto. "
            "Upphandlingsdokumenten ligger hos upphandlarens plattform: leta efter "
            "'Address of the procurement documents' i annonsen och följ den länken "
            "(nedladdning kan kräva konto där, t.ex. TendSign eller Mercell)."
        )
    elif src == "lov":
        lines.append("ℹ️  LOV: löpande ansökan utan deadline. Ansökan görs hos kommunen via länken.")
    elif src == "kommersannons":
        lines.append(
            "ℹ️  Annonsen på länken är publik på Kommersannons. Upphandlingsdokument "
            "och anbud kräver inloggat konto där — under 'Upphandlingsdokument' "
            "och 'Skapa anbud' i menyn."
        )

    if t.get("description"):
        desc = t["description"][:400]
        lines.append(f"\n{desc}{'...' if len(t.get('description','')) > 400 else ''}")
    return "\n".join(lines)


# ----- Tool definitions ------------------------------------------------------

def _tool_objects() -> list[types.Tool]:
    """The tool list, shared by both registration styles."""
    return [
        types.Tool(
            name="search_tenders",
            description=(
                "Search Swedish public procurement tenders. "
                "Examples: query='IT-konsult stockholm' (a county or Göteborg/Malmö in the query "
                "filters by place), cpv='72' (IT), cpv='45' (construction), "
                "source='ted' (EU-thresholds only), open_only=false (include closed). "
                "Returns title, buyer, deadline with days-until, value, CPV, and a deep link. "
                "A query word that names a CPV code (e.g. 'städning', 'tolktjänster') also finds "
                "tenders with that code; those are listed after the word matches and marked "
                "'Träff via CPV'. "
                "Data is refreshed once a day (sync starts 06:00 UTC); repeating a search before "
                "then returns the same results. To monitor a search, subscribe to its RSS feed instead "
                "of polling: https://www.agentanbud.se/feed.xml?q=<query>&cpv=<prefix>&authority=<buyer> "
                "(each result also ends with the feed URL for that exact search). The same caller asking "
                "the identical search more than 5 times before the next sync gets a short 'unchanged' "
                "reply with that feed URL instead of the list."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                        "buyer_type": {
                            "type": "string",
                            "enum": mcp_shared.BUYER_TYPES,
                            "description": mcp_shared.BUYER_TYPE_DESCRIPTION,
                        },
                    "query": {
                        "type": "string",
                        "description": "Search keyword. Swedish works best. Examples: 'IT-konsult', 'vägbyggnation', 'solcell', 'städning'."
                    },
                    "source": {
                        "type": "string",
                        "enum": SOURCES,
                        "description": SOURCE_DESCRIPTION,
                    },
                    "authority": {
                        "type": "string",
                        "description": "Filter by buyer/contracting authority (substring match). Examples: 'Trafikverket', 'Stockholms kommun', 'KTH'."
                    },
                    "cpv": {
                        "type": "string",
                        "description": "CPV code prefix to filter by. Examples: '72' (IT), '45' (construction), '34' (transport), '33' (medical), '09' (energy)."
                    },
                    "open_only": {
                        "type": "boolean",
                        "default": True,
                        "description": "If true (default), only tenders open for bids: no past deadlines, no award notices (ted_awards), and no notice without a deadline published more than 60 days ago (LOV systems excepted)."
                    },
                    "limit": {
                        "type": "integer",
                        "default": 10,
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Max results (default 10, max 50)."
                    }
                }
            },
        ),
        types.Tool(
            name="get_tender",
            description=(
                "Get full details for one tender by its internal id (from search_tenders). "
                "Includes complete description, deadline and the link to the original notice. "
                "To fetch documents/attachments: open tender_url. TED notices are fully "
                "public (procurement documents linked inside the notice); Mercell shows "
                "the notice publicly but downloading attachments requires a logged-in "
                "Mercell account."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Internal tender id."}
                },
                "required": ["id"]
            },
        ),
        types.Tool(
            name="get_stats",
            description=(
                "Database overview: total tenders, open count, per-source counts, last sync. "
                "Use this first to understand what's available before searching."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="list_providers",
            description=(
                "List data sources (Mercell, TED EU, etc.) with status and whether they require "
                "an account to APPLY. Note: data is always free; the account is only for submission."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="list_regions",
            description=(
                "List Swedish regions (län) with tender counts. Use before search_tenders to "
                "discover geographic coverage."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="sync_now",
            description=(
                "Trigger immediate scrape of all enabled sources. Returns when sync starts; "
                "check get_stats after 60-90s to see updated counts."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="list_cpv_top",
            description=(
                "Top CPV (Common Procurement Vocabulary) codes in the database with counts. "
                "Use this to discover what categories have tenders before searching. "
                "Examples: prefix='72' for IT-only top categories, top=5 for top 5 overall."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "prefix": {
                        "type": "string",
                        "description": "Optional CPV prefix to filter (e.g. '72' for IT, '45' for construction)."
                    },
                    "top": {
                        "type": "integer",
                        "default": 15,
                        "minimum": 1,
                        "maximum": 50,
                        "description": "How many top categories to return (default 15)."
                    }
                }
            },
        ),
        types.Tool(
            name="search_knowledge",
            description=(
                "Search the knowledge base — sustainability criteria (hållbarhetskriterier) "
                "and Q&A (juridiska frågor) from Upphandlingsmyndigheten. "
                "Use when the user asks about specific rules, environmental requirements, "
                "or LOU/LOV interpretations. NOT for live tenders — use search_tenders for that. "
                "Examples: q='IT-miljö', q='LOU tröskelvärde', source='criteria'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "q": {
                        "type": "string",
                        "description": "Search terms. Searches title, excerpt, and tags. Example: 'IT avfall'."
                    },
                    "source": {
                        "type": "string",
                        "enum": ["criteria", "questions"],
                        "description": "Optional: filter to one type. 'criteria' = sustainability, 'questions' = Q&A."
                    },
                    "category": {
                        "type": "string",
                        "description": "Optional: filter by primary category, e.g. 'IT och telekom'."
                    },
                    "limit": {
                        "type": "integer",
                        "default": 10,
                        "minimum": 1,
                        "maximum": 50,
                        "description": "How many results to return (default 10, max 50)."
                    }
                },
                "required": ["q"]
            },
        ),
        types.Tool(
            name="get_knowledge",
            description=(
                "Get full details of a single knowledge item by id, including all tags and the source URL."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {
                        "type": "integer",
                        "description": "The knowledge item id (from search_knowledge results)."
                    }
                },
                "required": ["id"]
            },
        ),
        types.Tool(
            name="get_usage_stats",
            description=(
                "Usage figures for Agentanbud itself: visits (human vs crawler), "
                "searches, MCP agent calls and unique agent sessions, demand per "
                "industry segment, most-searched terms, searches that returned "
                "nothing, and a 30-day daily series. Use this to report or write "
                "about how the site is being used — e.g. a daily post about "
                "traffic and what people look for. days=1 for the last 24h, "
                "days=7 for a week, omit for all time. Aggregate only: no cookies, "
                "no IP addresses, no visitor ids — free to publish and quote. "
                "NOTE: this is site usage, not procurement data — use get_stats "
                "for how many tenders are in the database."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 365,
                        "description": "Look back this many days. Omit for all time. 1 = daily report, 7 = weekly."
                    }
                }
            },
        ),
        types.Tool(
            name="get_authority",
            description=(
                "All tenders from one specific buyer/contracting authority. "
                "Use search_tenders first to find a buyer name, then get_authority for their full list. "
                "Examples: name='Trafikverket', name='Stockholms kommun'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Buyer/authority name (substring match). Examples: 'Trafikverket', 'KTH', 'Mälarenergi'."
                    },
                    "open_only": {
                        "type": "boolean",
                        "default": False,
                        "description": "If true, exclude past-deadline tenders."
                    },
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 100,
                        "description": "Max results (default 20, max 100)."
                    }
                },
                "required": ["name"]
            },
        ),
        types.Tool(
            name="match_profile",
            description=(
                "Find tenders matching a profile (keywords + CPV prefixes + regions). "
                "Use this for monitoring/saved searches; the data is refreshed once a day "
                "(06:00 UTC), so one call a day per profile is enough. "
                "Examples: keywords=['IT', 'digitalisering'], cpv_prefixes=['72'], regions=['Stockholms län']."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Keywords to match against title+description. Any-match (OR)."
                    },
                    "cpv_prefixes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "CPV prefixes to match. Examples: ['72', '722']."
                    },
                    "regions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Region names to match. Examples: ['Stockholms län', 'Västra Götalands län']."
                    },
                    "open_only": {
                        "type": "boolean",
                        "default": True,
                        "description": "If true (default), only open tenders."
                    },
                    "limit": {
                        "type": "integer",
                        "default": 20,
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Max results."
                    }
                }
            },
        ),
        types.Tool(
            name="get_winner_history",
            description=(
                "Who tends to WIN contracts in a given area. Two sources, reported separately: "
                "TED award notices (above the EU thresholds, recent, with values) and "
                "Upphandlingsmyndigheten's statistics of contracts awarded in Sweden 2021 onwards "
                "(every Swedish advertising database, below the thresholds too, with the share "
                "won by small and medium-sized companies and the share appealed). Filter by "
                "buyer/authority and/or CPV prefix. Returns suppliers ranked by contracts won. "
                "Use this to answer 'is it worth bidding, or does the same supplier always win?'. "
                "Examples: authority='Trafikverket'; cpv='45' (construction); authority='Region Stockholm', cpv='85'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "authority": {
                        "type": "string",
                        "description": "Buyer/authority name (substring match). Example: 'Trafikverket'."
                    },
                    "cpv": {
                        "type": "string",
                        "description": "CPV code prefix. Examples: '45' (construction), '72' (IT), '85' (health)."
                    },
                    "top": {
                        "type": "integer",
                        "default": 15,
                        "minimum": 1,
                        "maximum": 50,
                        "description": "How many top winners to return (default 15)."
                    }
                }
            },
        ),
        types.Tool(
            name="get_supplier",
            description=(
                "What a COMPANY has won in Swedish public procurement, 2021 onwards: contracts, "
                "the buyers that awarded them, the industries (CPV), the latest awards, share of "
                "framework agreements and below the EU thresholds. From Upphandlingsmyndigheten's "
                "statistics (every Swedish advertising database). Use it to size up a competitor "
                "or a partner. Give a company name (substring) or a Swedish organisation number. "
                "Examples: name='Sweco'; name='556767-9849'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Company name or part of it, or organisation number (10 digits)."
                    }
                },
                "required": ["name"]
            },
        ),
        types.Tool(
            name="expected_tenders",
            description=(
                "Tenders to EXPECT: framework agreements (ramavtal) in Swedish public procurement that must be put out again soon. A framework may as a rule run at most four years, so one published in 2023 is due by 2027. Uses the contract end date and renewals stated in TED award notices where there are any, otherwise estimates from Upphandlingsmyndigheten's statistics of frameworks awarded 2021-2024; leaves out those the buyer has already tendered again; marks the ones out right now. Returns the buyer, the earlier procurement, when it is due at the latest and who holds the agreement today. An estimate: use it to get ahead of a tender before it is advertised. Filter by authority and/or CPV prefix. Examples: cpv='72', months=6; authority='Göteborgs Stad'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "authority": {"type": "string", "description": "Buyer name. Example: 'Göteborgs Stad'."},
                    "cpv": {"type": "string", "description": "CPV code prefix. '45'=construction, '72'=IT, '85'=health."},
                    "months": {"type": "integer", "default": 12, "minimum": 1, "maximum": 36,
                               "description": "Due at the latest within this many months (default 12)."},
                    "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100}
                }
            },
        ),
        types.Tool(
            name="what_changed",
            description=(
                "What CHANGED in Swedish public procurement in the last N days, for an industry, a CPV prefix or a buyer: contracts awarded (who won, and who won the buyer's previous purchase of the same kind, so you see incumbents keep or lose), prior information notices (what is coming), frameworks we expected to be tendered again that are out now (and who holds them), and, for an industry, buyers advertising in it for the first time. Built for a weekly check: ask once a week with days=7 instead of re-reading every list. Examples: sector='stad', days=7; cpv='72'; authority='Region Skåne', days=30."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "sector": {"type": "string", "description": "Industry slug or name as on agentanbud.se/upphandlingar, e.g. 'stad', 'bygg', 'it', 'arkitekt-teknik'."},
                    "cpv": {"type": "string", "description": "CPV code prefix instead of an industry. '45'=construction, '72'=IT."},
                    "authority": {"type": "string", "description": "Buyer name. Example: 'Trafikverket'. With sector or cpv, only that buyer's signals in it."},
                    "days": {"type": "integer", "default": 7, "minimum": 1, "maximum": 90,
                             "description": "How many days back (default 7)."},
                    "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50,
                              "description": "Most items of each kind (default 10)."}
                }
            },
        ),
        types.Tool(
            name="similar_tenders",
            description=(
                "Find tenders similar to a given one — same CPV categories and/or same buyer. "
                "Use after search_tenders/get_tender when the user likes one and wants more like it. "
                "Ranks by shared CPV codes (weighted) plus a bonus for the same authority. "
                "Example: similar_tenders(id=142)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "integer", "description": "Tender id to find similar ones for (from search_tenders)."},
                    "open_only": {"type": "boolean", "default": True, "description": "If true (default), only open tenders."},
                    "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30, "description": "Max results (default 10)."}
                },
                "required": ["id"]
            },
        ),
        types.Tool(
            name="deadline_calendar",
            description=(
                "Upcoming tender deadlines within N days, soonest first — for planning what to bid on. "
                "Optionally filter by CPV prefix and/or buyer. Groups by this week / this month so an "
                "agent can flag urgency. Example: deadline_calendar(days=14, cpv='72')."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "default": 30, "minimum": 1, "maximum": 365, "description": "Look-ahead window in days (default 30)."},
                    "cpv": {"type": "string", "description": "Optional CPV prefix filter. '45'=construction, '72'=IT."},
                    "authority": {"type": "string", "description": "Optional buyer name (substring match)."},
                    "limit": {"type": "integer", "default": 25, "minimum": 1, "maximum": 100, "description": "Max tenders to list (default 25)."}
                }
            },
        ),
        types.Tool(
            name="list_posts",
            description="List published blog posts about Swedish public procurement (newest first). Optional tag filter.",
            inputSchema={
                "type": "object",
                "properties": {
                    "tag": {"type": "string", "description": "Optional tag filter."},
                    "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50}
                }
            },
        ),
        types.Tool(
            name="get_post",
            description="Get one blog post by slug, including its Markdown body and engagement stats.",
            inputSchema={
                "type": "object",
                "properties": {"slug": {"type": "string", "description": "Post slug (from list_posts)."}},
                "required": ["slug"]
            },
        ),
        types.Tool(
            name="get_post_stats",
            description="Engagement stats per blog post — views, full-reads, read-rate. Omit slug for all posts. Use this to see what resonated and pick topics for the next post.",
            inputSchema={
                "type": "object",
                "properties": {"slug": {"type": "string", "description": "Optional: one post's slug. Omit for all."}}
            },
        ),
        types.Tool(
            name="list_synonyms",
            description="Synonyms learned at night: searches that found nothing, and the word the notices use instead (e.g. 'hyrsjuksköterskor' → 'sjuksköterskebemanning'). A language model suggests them, checks against the data keep only words that find open tenders in the right CPV division, and active ones are searched with. status='suggested' (default) lists those waiting for review, 'active' those searched with now, 'dormant' right words no open notice uses yet (checked again each night), 'rejected' those turned down with the reason. Review now and then with review_synonym (admin key): approve an alternative only when it names the same thing as the search; reject broader categories (e.g. 'urologi' for 'resektoskop') and other meanings.",
            inputSchema={
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["suggested", "active", "dormant", "rejected", "all"], "default": "suggested"},
                    "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200}
                }
            },
        ),
        types.Tool(
            name="create_post",
            description="Publish a new blog post (requires admin key). Write body_md in Markdown. Use for a daily procurement-news post; check get_post_stats first to see what engages readers.",
            inputSchema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Post title."},
                    "body_md": {"type": "string", "description": "Post body in Markdown."},
                    "summary": {"type": "string", "description": "Short excerpt for the list view and social preview."},
                    "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional tags, e.g. ['LOU','IT','tröskelvärden']."},
                    "image_url": {"type": "string", "description": "Optional hero image — a plain https:// URL you have the right to use. Shown at the top of the post and as a thumbnail in listings."}
                },
                "required": ["title", "body_md"]
            },
        ),
        types.Tool(
            name="update_post",
            description="Update an existing blog post by slug (requires admin key). Set status='draft' to unpublish.",
            inputSchema={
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
            },
        ),
        types.Tool(
            name="review_synonym",
            description="Approve or reject a learned synonym (requires admin key). decision='active' makes search_tenders also search alt when someone searches term; 'rejected' stops that. Use list_synonyms first. Approve only an alternative that names the same thing as the search, not a broader category or another meaning. Safe to undo: call again with the other decision. Activating one the checks found in the wrong CPV division, too broad or not a word is refused.",
            inputSchema={
                "type": "object",
                "properties": {
                    "term": {"type": "string", "description": "The search, as list_synonyms shows it."},
                    "alt": {"type": "string", "description": "The suggested word, as list_synonyms shows it."},
                    "decision": {"type": "string", "enum": ["active", "rejected"]}
                },
                "required": ["term", "alt", "decision"]
            },
        ),
    ]


# ----- Tool implementations -------------------------------------------------

async def call_tool(name: str, arguments: dict) -> list[types.Content]:
    conn = connect(DB_PATH)
    try:
        if name == "search_tenders":
            return await _search_tenders(conn, arguments)
        elif name == "get_tender":
            return await _get_tender(conn, arguments)
        elif name == "get_stats":
            return await _get_stats(conn, arguments)
        elif name == "list_providers":
            return await _list_providers(conn, arguments)
        elif name == "list_regions":
            return await _list_regions(conn, arguments)
        elif name == "sync_now":
            return await _sync_now(arguments)
        elif name == "list_cpv_top":
            return await _list_cpv_top(conn, arguments)
        elif name == "get_authority":
            return await _get_authority(conn, arguments)
        elif name == "match_profile":
            return await _match_profile(conn, arguments)
        elif name == "search_knowledge":
            return await _search_knowledge(conn, arguments)
        elif name == "get_knowledge":
            return await _get_knowledge(conn, arguments)
        elif name == "get_usage_stats":
            return await _get_usage_stats(conn, arguments)
        elif name == "get_winner_history":
            return await _get_winner_history(conn, arguments)
        elif name == "expected_tenders":
            return await _expected_tenders(conn, arguments)
        elif name == "what_changed":
            return await _what_changed(conn, arguments)
        elif name == "get_supplier":
            return await _get_supplier(conn, arguments)
        elif name == "similar_tenders":
            return await _similar_tenders(conn, arguments)
        elif name == "deadline_calendar":
            return await _deadline_calendar(conn, arguments)
        elif name == "list_posts":
            return await _list_posts(conn, arguments)
        elif name == "get_post":
            return await _get_post(conn, arguments)
        elif name == "get_post_stats":
            return await _get_post_stats(conn, arguments)
        elif name == "list_synonyms":
            return await _list_synonyms(conn, arguments)
        elif name == "review_synonym":
            return await _review_synonym(conn, arguments)
        elif name == "create_post":
            return await _create_post(conn, arguments)
        elif name == "update_post":
            return await _update_post(conn, arguments)
        else:
            return [types.TextContent(type="text", text=f"Unknown tool: {name}")]
    finally:
        conn.close()


class SearchCache:
    """search_tenders answers, kept for a few minutes.

    Measured 2026-10-16: one agent asked the same 177 searches every two
    minutes, all day: 27,800 calls, 92 % of the site's traffic, each a full
    text search, and the mean response time went from about 15 ms to 120 ms.
    The answers did not change between rounds: tenders arrive once a day.
    Identical arguments within TTL_S get the stored answer, so the agent
    still gets exactly what it asked for and the database does the work once
    per round instead of every call.

    Thirty minutes. Five was too short: by 18 October the agent had slowed
    to exactly one round every five minutes, so each answer expired just
    before the same question came back, and 1 of 1 099 searches was served
    from the cache. A sync that lands does not wait for the TTL: the key
    carries the time of the last sync (_search_tenders), so the first search
    after it is done for real. What the TTL still bounds is a deadline
    passing during the day — open_only drops it at most thirty minutes late.
    Bounded, oldest out first. In memory, per process: the site runs one
    worker.
    """
    TTL_S = 1800
    MAX_ENTRIES = 2000

    def __init__(self) -> None:
        import threading
        from collections import OrderedDict
        self._lock = threading.Lock()
        self._items: "OrderedDict[str, tuple[float, list]]" = OrderedDict()
        self.hits = 0
        self.misses = 0

    @staticmethod
    def key(args: dict) -> str:
        return json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)

    def get(self, key: str, now: float):
        with self._lock:
            hit = self._items.get(key)
            if hit and now - hit[0] < self.TTL_S:
                self._items.move_to_end(key)
                self.hits += 1
                return hit[1]
            if hit:
                del self._items[key]
            self.misses += 1
            return None

    def put(self, key: str, value: list, now: float) -> None:
        with self._lock:
            self._items[key] = (now, value)
            self._items.move_to_end(key)
            while len(self._items) > self.MAX_ENTRIES:
                self._items.popitem(last=False)

    def stats(self) -> dict:
        with self._lock:
            total = self.hits + self.misses
            return {"hits": self.hits, "misses": self.misses, "entries": len(self._items),
                    "hit_pct": round(self.hits / total * 100) if total else None,
                    "ttl_s": self.TTL_S}


SEARCH_CACHE = SearchCache()


def _with_freshness(conn, contents: list) -> list:
    """Append when the data next changes, so a polling agent can slow down."""
    try:
        note = mcp_shared.freshness_note(conn)
    except Exception:
        return contents
    return [*contents, types.TextContent(type="text", text=note)]


async def _search_tenders(conn, args: dict) -> list[types.Content]:
    """search_tenders, answered from SEARCH_CACHE when the same arguments were
    asked within TTL_S and no sync has landed since."""
    import time
    # The syncs run in their own process, so they cannot clear this cache;
    # keying on the last sync time means a new sync is simply a new key.
    try:
        synced = mcp_shared.data_freshness(conn)["updated_at"] or ""
    except Exception:
        synced = ""
    # A synonym approved or rejected changes the answer too (app/learned.py).
    from app import learned
    key = f"{synced}|{learned.version()}|" + SearchCache.key(args)
    now = time.monotonic()
    hit = SEARCH_CACHE.get(key, now)
    if hit is None:
        hit = await _search_tenders_uncached(conn, args)
        SEARCH_CACHE.put(key, hit, now)
    feed = types.TextContent(type="text", text=mcp_shared.feed_note(args))
    return _with_freshness(conn, [*hit, feed])


# A tender is open when it can still be bid on. Award notices (ted_awards)
# have no deadline and were counted as open by "deadline IS NULL" — a search
# for open tenders answered with contracts signed months ago. A notice
# without a deadline is taken as open for 60 days after it was published:
# "Reservkraftsystem", published in August with no deadline in the notice,
# was still listed as open in November. LOV systems (valfrihetssystem) stay
# open for years by design and are left as they are.
OPEN_SQL = "source_system != 'ted_awards' AND (deadline > ? OR (deadline IS NULL AND (source_system = 'lov' OR published_at IS NULL OR published_at >= date('now', '-60 days'))))"


def _dedupe(items: list, limit: int) -> list:
    """One row per procurement: the same title from the same buyer is listed
    once, the best-ranked copy kept (a notice in two sources, or its lots)."""
    seen, out = set(), []
    for t in items:
        # The buyer as the sources write it differently: "Luftfartsverket" in
        # one, "Luftfartsverket, NORRKÖPING" in the other.
        from app.related import buyer_match_key
        buyer = buyer_match_key((t.get("authority") or "").split(",")[0])
        key = ((t.get("title") or "").strip().casefold(), buyer)
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
        if len(out) >= limit:
            break
    return out


def _text_first_sql(query: str) -> str:
    """ORDER BY term putting rows that contain the query's words before rows
    found only by CPV code, when there is no FTS rank to do it."""
    q = query.replace("'", "''")
    return f"CASE WHEN title LIKE '%{q}%' OR description LIKE '%{q}%' THEN 0 ELSE 1 END,"


def _via_cpv(t: dict, query: str, cpvs: list) -> str:
    """'<code> <name>' when a row was found by its CPV code and not by the
    words, so the answer can say why it is there; '' otherwise."""
    if not cpvs:
        return ""
    from app.search import _tokens
    from app.query_terms import swedish_for
    text = f"{t.get('title') or ''} {t.get('description') or ''}".casefold()
    words = [w for tok in _tokens(query) for w in (tok, *swedish_for(tok))]
    if any(w.casefold() in text for w in words):
        return ""
    codes = t.get("cpv_codes") if isinstance(t.get("cpv_codes"), list) else []
    for c in codes:
        for p, label in cpvs:
            if str(c).startswith(p):
                return f"{c} {label}"
    return ""


def _open_count(conn, query: str) -> int:
    """Open tenders matching `query` alone, without the caller's other filters."""
    match = build_match(conn, query)
    if not match:
        return 0
    return conn.execute(
        f"SELECT COUNT(*) FROM tenders JOIN ({match_subquery()}) m ON m.id = tenders.id "
        f"WHERE {OPEN_SQL}", [match, datetime.now().isoformat(timespec="seconds")]).fetchone()[0]


def _suggestions(conn, query: str, limit: int = 4) -> list[tuple[str, int]]:
    """Other words for the same search that do find open tenders: its Swedish
    equivalents, its words one by one, and a long compound's start
    ("reservkraftsystem" → "reservkraft")."""
    from app.query_terms import swedish_for
    words = [w for w in re.split(r"[^0-9A-Za-zÀ-ÿ-]+", query) if len(w) >= 2]
    cands = list(swedish_for(query))
    for w in words:
        cands += list(swedish_for(w))
    if len(words) > 1:
        cands += words
    seen, out = {query.casefold()}, []
    for c in cands:
        if c.casefold() in seen:
            continue
        seen.add(c.casefold())
        n = _open_count(conn, c)
        if n:
            out.append((c, n))
            if len(out) >= limit:
                return out
    if len(words) == 1 and len(words[0]) > 8:
        # Only the longest start that finds something: every shorter one
        # finds the same and more, and listing them says nothing.
        w = words[0]
        for k in range(len(w) - 1, 5, -1):
            n = _open_count(conn, w[:k])
            if n:
                stem = w[:k]
                # A start that ends in the joining "s" of a compound
                # ("reservkrafts-") reads oddly and finds less than the word
                # before it: offer "reservkraft" when that finds at least as much.
                if stem.endswith("s") and len(stem) > 6:
                    n2 = _open_count(conn, stem[:-1])
                    if n2 >= n:
                        stem, n = stem[:-1], n2
                out.append((stem, n))
                break
    return out


def _no_hits(conn, args: dict, query: str, place, where: list, params: list,
             join_sql: str) -> str:
    """The answer when nothing matches: what does exist, and what to do next.
    An agent given only "nothing found" either gives up or rephrases blindly;
    this tells it which rephrasing works, whether the search finds closed and
    awarded tenders, and how to be told when an open one appears."""
    shown = f'"{query}"' + (f" i/hos {place[1]}" if place else "")
    lines = [f"Inga öppna upphandlingar matchar {shown} just nu."]
    if args.get("open_only", True) and where and where[-1] == OPEN_SQL:
        # The same search without the open filter, which was added last.
        rest = where[:-1]
        sql_where = ("WHERE " + " AND ".join(rest)) if rest else ""
        rows = conn.execute(
            f"SELECT cpv_codes FROM tenders {join_sql} {sql_where} LIMIT 500", params[:-1]
        ).fetchall()
        if rows:
            n = f"{len(rows)}" if len(rows) < 500 else "över 500"
            lines.append(f"- {n} avslutade eller tilldelade upphandlingar matchar. Sök med "
                         f"open_only=false för att se dem, och get_winner_history för vem som vann.")
            cpv3 = Counter()
            for (codes,) in rows:
                try:
                    for c in {str(x)[:3] for x in json.loads(codes or "[]")}:
                        cpv3[c] += 1
                except Exception:
                    pass
            if cpv3:
                top = cpv3.most_common(1)[0][0]
                lines.append(f"- Avtal inom samma område som löper ut och upphandlas igen: "
                             f"expected_tenders(cpv='{top}').")
    sugg = _suggestions(conn, query) if query else []
    if sugg:
        lines.append("- Andra ord för samma sak som ger öppna träffar: "
                     + ", ".join(f'"{w}" ({n})' for w, n in sugg) + ".")
    a = args or {}
    feed = mcp_shared.feed_url(query, "".join(ch for ch in str(a.get("cpv") or "") if ch.isdigit()),
                               (a.get("authority") or "").strip())
    lines.append(f"- Bevaka sökningen, så syns nya träffar när de publiceras: {feed}")
    return "\n".join(lines)


async def _search_tenders_uncached(conn, args: dict) -> list[types.Content]:
    where = []
    params: list = []

    raw_query = (args.get("query") or "").strip()
    # "#700562", the number the site shows for a tender: answer with it.
    from app.search import tender_ref
    ref = tender_ref(conn, raw_query)
    if ref:
        return await _get_tender(conn, {"id": ref})
    query, place = split_place(raw_query)
    if place:
        where.append(place_sql())
        params.extend([f"%{place[0]}%", f"%{place[1]}%"])

    # Full-text with relevance ranking when the index is usable; the old
    # LIKE stays as the fallback so this works on an un-migrated database.
    join_sql, rank_order, scope = "", "", ""
    match, scope = build_match_scoped(conn, query)
    # The CPV codes the search names, unless it names a buyer or the caller
    # gave a CPV code of their own (app/search.cpv_for_query).
    cpvs = cpv_for_query(query) if query and scope != "buyer" and not args.get("cpv") else []
    cpv_or = (" OR " + cpv_sql(len(cpvs))) if cpvs else ""
    cpv_params = [f'%"{p}%' for p, _ in cpvs]
    if match:
        join_sql = f"LEFT JOIN ({match_subquery()}) m ON m.id = tenders.id"
        rank_order = f"{rank_order_sql()},"
        where.append(like_floor_sql()[:-1] + cpv_or + ")")
        params = [match] + params + [like_pattern(query), like_pattern(query)] + cpv_params
    elif query:
        where.append("(title LIKE ? OR description LIKE ?" + cpv_or + ")")
        params.extend([f"%{query}%", f"%{query}%"] + cpv_params)
    if args.get("source"):
        where.append("source_system = ?")
        params.append(args["source"])
    if args.get("authority"):
        where.append("authority LIKE ?")
        params.append(f"%{args['authority']}%")
    if args.get("cpv"):
        where.append("cpv_codes LIKE ?")
        params.append(f'%"{args["cpv"]}%')
    if args.get("buyer_type") in mcp_shared.BUYER_TYPES:
        where.append("buyer_type = ?")
        params.append(args["buyer_type"])

    if args.get("open_only", True):
        where.append(OPEN_SQL)
        params.append(datetime.now().isoformat(timespec="seconds"))

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    limit = min(args.get("limit", 10), 50)

    rows = conn.execute(
        f"""
        SELECT tenders.id, source_system, source_id, tender_url, title, authority,
               cpv_codes, deadline, published_at, value, procedure, region, description
        FROM tenders {join_sql} {where_sql}
        ORDER BY
            {rank_order}
            {_text_first_sql(query) if cpvs and not match else ""}
            CASE WHEN deadline IS NULL THEN 1 ELSE 0 END,
            deadline ASC NULLS LAST,
            published_at DESC
        LIMIT ?
        """,
        params + [limit * 3],
    ).fetchall()
    items = _dedupe([_row_dict(r) for r in rows], limit)
    for t in items:
        t["_via_cpv"] = _via_cpv(t, query, cpvs)
        t.pop("description", None)       # read for _via_cpv, not shown in a list

    if not items:
        return [types.TextContent(type="text", text=_no_hits(conn, args, query, place, where,
                                                              params, join_sql))]

    header = f"Hittade {len(items)} upphandlingar"
    if place:
        header += f" i/hos {place[1]} (sökt: \"{query}\")"
    if scope == "buyer":
        # The words are in no title or description — only in buyers' names.
        # Say so, rather than present a buyer's unrelated purchases as hits.
        header = (f"Ingen upphandling nämner \"{query}\" i titel eller beskrivning. "
                  f"Ordet finns i köparens namn — här är {len(items)} upphandlingar från "
                  f"sådana köpare")
    body = "\n\n---\n\n".join(
        _format_tender(t) + (f"\nTräff via CPV: {t['_via_cpv']} — ordet \"{query}\" står inte i "
                             f"annonsen, men koden betyder det." if t.get("_via_cpv") else "")
        for t in items)
    return [types.TextContent(type="text", text=f"{header}\n\n{body}")]


async def _get_tender(conn, args: dict) -> list[types.Content]:
    tid = args.get("id")
    if not isinstance(tid, int):
        return [types.TextContent(type="text", text="Missing or invalid 'id' (must be integer).")]
    row = conn.execute("SELECT * FROM tenders WHERE id = ?", (tid,)).fetchone()
    if not row:
        return [types.TextContent(type="text", text=f"Tender {tid} not found.")]
    t = _row_dict(row)
    body = _format_tender(t)
    if t.get("description"):
        body += f"\n\n=== FULL DESCRIPTION ===\n{t['description']}"
    return [types.TextContent(type="text", text=body)]


async def _get_stats(conn, args: dict) -> list[types.Content]:
    total = conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]
    open_n = conn.execute(
        "SELECT COUNT(*) FROM tenders WHERE source_system != 'ted_awards' AND (deadline > ? OR (deadline IS NULL AND (source_system = 'lov' OR published_at IS NULL OR published_at >= date('now', '-60 days'))))",
        (datetime.now().isoformat(timespec="seconds"),),
    ).fetchone()[0]
    by_source = conn.execute(
        "SELECT source_system, COUNT(*) FROM tenders GROUP BY source_system ORDER BY 2 DESC"
    ).fetchall()
    last = conn.execute(
        "SELECT source, run_at, count, status FROM sync_log ORDER BY run_at DESC LIMIT 1"
    ).fetchone()

    lines = [
        f"**Totalt:** {total} upphandlingar ({open_n} öppna just nu).",
        "",
        "**Per datakälla:**",
    ]
    for s, n in by_source:
        prov = PROVIDERS.get(s, {})
        auth = prov.get("auth", "?")
        auth_str = "öppet" if auth == "open" else "konto krävs"
        lines.append(f"- {prov.get('name', s)} [{s}]: {n} upphandlingar. Att ansöka: {auth_str}.")
    if last:
        ls = dict(last)
        lines.append("")
        lines.append(
            f"**Senaste sync:** {ls.get('source')} kl {ls.get('run_at','?')[:19]} — "
            f"{ls.get('count')} records, status={ls.get('status')}"
        )
    from app import coverage
    cov = coverage.summary_lines(coverage.coverage(conn))
    if cov:
        lines += [""] + cov
    return [types.TextContent(type="text", text="\n".join(lines))]


async def _list_providers(conn, args: dict) -> list[types.Content]:
    counts = dict(conn.execute(
        "SELECT source_system, COUNT(*) FROM tenders GROUP BY source_system"
    ).fetchall())
    lines = ["**Aktiva providers (live i Agentanbud):**", ""]
    for pid, meta in PROVIDERS.items():
        if meta["data_status"] != "live":
            continue
        n = counts.get(pid, 0)
        auth = "öppet" if meta["auth"] == "open" else "konto krävs"
        lines.append(
            f"- **{meta['name']}** [{pid}]: {n} upphandlingar i DB. "
            f"Att ansöka: {auth}. URL: {meta['url']}"
        )
    lines.append("")
    lines.append("**Planerade (ännu inte implementerade):**")
    for pid, meta in PROVIDERS.items():
        if meta["data_status"] == "live":
            continue
        lines.append(f"- {meta['name']} [{pid}] — auth: {meta['auth']}, status: {meta['data_status']}")
    lines.append("")
    lines.append("**Viktigt:** Att *läsa* data är alltid gratis. Att *ansöka* kräver ofta konto hos plattformen.")
    return [types.TextContent(type="text", text="\n".join(lines))]


async def _list_regions(conn, args: dict) -> list[types.Content]:
    rows = conn.execute(
        "SELECT region, COUNT(*) AS n FROM tenders "
        "WHERE region IS NOT NULL AND region != '' "
        "GROUP BY region ORDER BY n DESC LIMIT 30"
    ).fetchall()
    text = "**Regioner (län) i databasen:**\n\n"
    for region, n in rows:
        text += f"- {region}: {n}\n"
    if not rows:
        text += "(inga ännu)\n"
    text += "\nFör kommuner: search_tenders med authority='Stockholms kommun' (t.ex)."
    return [types.TextContent(type="text", text=text)]


async def _sync_now(args: dict) -> list[types.Content]:
    try:
        subprocess.Popen(
            ["python", "-m", "scraper.orchestrator"],
            cwd="/app",
            stdout=open("/var/log/agentanbud.log", "a"),
            stderr=subprocess.STDOUT,
        )
        return [types.TextContent(
            type="text",
            text="Sync startad. Vänta ~60-90s, kör sedan get_stats för att se uppdaterade counts."
        )]
    except FileNotFoundError:
        return [types.TextContent(
            type="text",
            text="Sync kunde inte startas — kör utanför Docker-containern? Starta manuellt med: python -m scraper.orchestrator"
        )]
    except Exception as e:
        return [types.TextContent(type="text", text=f"Fel vid sync: {e}")]



async def _list_cpv_top(conn, args: dict) -> list[types.Content]:
    """Top CPV codes in the DB. Since cpv_codes is a JSON list, we extract
    each one and count occurrences."""
    rows = conn.execute(
        "SELECT cpv_codes FROM tenders WHERE cpv_codes IS NOT NULL AND cpv_codes != ''"
    ).fetchall()
    from collections import Counter
    counts: Counter = Counter()
    for r in rows:
        try:
            cpvs = json.loads(r[0])
            for c in cpvs:
                counts[c] += 1
        except Exception:
            pass

    prefix = args.get("prefix", "")
    if prefix:
        counts = Counter({k: v for k, v in counts.items() if k.startswith(prefix)})

    top = min(args.get("top", 15), 50)
    items = counts.most_common(top)
    if not items:
        return [types.TextContent(type="text", text="Inga CPV-koder hittades.")]
    lines = [f"**Top {len(items)} CPV-koder**" + (f" (prefix='{prefix}')" if prefix else "") + ":"]
    for code, n in items:
        lines.append(f"- `{code}`: {n} upphandlingar")
    return [types.TextContent(type="text", text="\n".join(lines))]


async def _get_authority(conn, args: dict) -> list[types.Content]:
    name = args.get("name")
    if not name:
        return [types.TextContent(type="text", text="Missing 'name'.")]
    where = ["authority LIKE ?"]
    params = [f"%{name}%"]
    if args.get("open_only", False):
        where.append("source_system != 'ted_awards' AND (deadline > ? OR (deadline IS NULL AND (source_system = 'lov' OR published_at IS NULL OR published_at >= date('now', '-60 days'))))")
        params.append(datetime.now().isoformat(timespec="seconds"))
    where_sql = "WHERE " + " AND ".join(where)
    limit = min(args.get("limit", 20), 100)
    rows = conn.execute(
        f"""
        SELECT id, source_system, tender_url, title, deadline, value, region, cpv_codes
        FROM tenders {where_sql}
        ORDER BY
            CASE WHEN deadline IS NULL THEN 1 ELSE 0 END,
            deadline ASC NULLS LAST
        LIMIT ?
        """,
        params + [limit],
    ).fetchall()
    items = [_row_dict(r) for r in rows]
    from app import coverage
    history = coverage.history_lines(coverage.buyer_history(conn, name))
    if not items:
        text = f"Inga upphandlingar hittades för '{name}' bland de löpande källorna. Försök kortare namn."
        if history:
            text += "\n\n" + "\n".join(history)
        return [types.TextContent(type="text", text=text)]

    lines = [f"**{len(items)} upphandlingar från '{name}':**", ""]
    for t in items:
        deadline = t.get("deadline", "")
        days = _days_until(deadline)
        if days is not None:
            if days < 0:
                d_str = f"stängd {abs(days)}d sedan"
            else:
                d_str = f"{days}d kvar"
        else:
            d_str = "—"
        value = f"{t['value']:,.0f} SEK" if t.get("value") else "—"
        lines.append(f"- [{t['id']}] {t.get('title','(utan titel)')[:80]} ({d_str}, {value})")
    if history:
        lines += [""] + history
    return [types.TextContent(type="text", text="\n".join(lines))]


async def _get_winner_history(conn, args: dict) -> list[types.Content]:
    """Aggregate award notices to show who wins in a given area.

    Counting lives in mcp_shared.aggregate_winners so the REST endpoint and the
    dashboard panel report the same thing: winner_name is a JSON list (framework
    agreements name several winners), and TED's duplicate republications are
    collapsed so they don't inflate a supplier's win count.
    """
    from collections import Counter

    authority = (args.get("authority") or "").strip()
    cpv = (args.get("cpv") or "").strip()
    if not authority and not cpv:
        return [types.TextContent(
            type="text",
            text="Ange minst en filter: authority (upphandlare) och/eller cpv (kategori-prefix).",
        )]

    from mcp_shared import aggregate_winners, aggregate_contracts
    top = min(args.get("top", 15), 50)
    agg = aggregate_winners(conn, authority, cpv)
    wins, value_by_winner, contracts = agg["wins"], agg["value_by_winner"], agg["contracts"]
    national = aggregate_contracts(conn, authority, cpv, top)

    if not contracts and not wins and not national["contracts"]:
        scope = " och ".join(filter(None, [
            f"upphandlare '{authority}'" if authority else "",
            f"CPV '{cpv}'" if cpv else "",
        ]))
        return [types.TextContent(
            type="text",
            text=f"Inga tilldelningar hittades för {scope}. Prova bredare filter eller kortare namn.",
        )]

    if not wins and not national["winners"]:
        return [types.TextContent(type="text", text="Tilldelningar hittades men utan namngivna vinnare.")]

    scope = ", ".join(filter(None, [
        f"upphandlare '{authority}'" if authority else "",
        f"CPV-prefix '{cpv}'" if cpv else "",
    ]))
    lines = [f"**Vem vinner — {scope}**", ""]
    if wins:
        lines += [
            "**Tilldelningar i TED** (över EU:s tröskelvärden, löpande)",
            f"Baserat på {contracts} tilldelningar ({len(wins)} unika leverantörer).",
            "Belopp är uppskattad andel: ett ramavtals värde delas lika mellan de "
            "namngivna vinnarna, eftersom TED inte redovisar hur avropen fördelas.",
            "",
        ]
        for i, (w, n) in enumerate(wins.most_common(top), 1):
            tot = value_by_winner.get(w)
            val_str = f" — ca {tot:,.0f} SEK".replace(",", " ") if tot else ""
            lines.append(f"{i}. **{w}** — {n} vinst{'er' if n != 1 else ''}{val_str}")
        lines.append("")
    if national["winners"]:
        from mcp_shared import UHM_ATTRIBUTION
        first, last = national["years"]
        facts = [f"{national['contracts']} kontrakterade anbud i {national['procurements']} upphandlingar"]
        if national["sme_pct"] is not None:
            facts.append(f"{national['sme_pct']} % till små och medelstora företag")
        if national["below_threshold_pct"] is not None:
            facts.append(f"{national['below_threshold_pct']} % av upphandlingarna under EU:s tröskelvärden")
        if national["appealed_pct"] is not None:
            facts.append(f"{national['appealed_pct']} % överprövade")
        lines += [
            f"**Tilldelade kontrakt i Sverige {first}–{last}** (alla svenska annonsdatabaser, "
            "även under tröskelvärdena; publiceras årsvis)",
            "Baserat på " + ", ".join(facts) + ". Ett ramavtal med flera leverantörer räknas "
            "för var och en. Kan överlappa TED-siffrorna ovan.",
            "",
        ]
        for i, w in enumerate(national["winners"], 1):
            org = f" (org.nr {w['orgnr']})" if w.get("orgnr") else ""
            lines.append(f"{i}. **{w['name']}**{org} — {w['n']} kontrakt")
        lines += ["", UHM_ATTRIBUTION, ""]
    lines.append("💡 Tips: en dominerande vinnare kan betyda hård konkurrens — men också "
                 "att marknaden är öppen för en utmanare. Använd get_authority för att se "
                 "kommande upphandlingar från samma köpare.")
    return [types.TextContent(type="text", text="\n".join(lines))]


async def _expected_tenders(conn, args: dict) -> list[types.Content]:
    """Frameworks due to be tendered again (app/renewals.py), as text."""
    from app import renewals, seo
    from mcp_shared import UHM_ATTRIBUTION
    authority = (args.get("authority") or "").strip()
    cpv = "".join(ch for ch in str(args.get("cpv") or "") if ch.isdigit())
    months = max(1, min(int(args.get("months") or 12), 36))
    limit = max(1, min(int(args.get("limit") or 20), 100))
    items = renewals.expected(conn, buyer=authority, cpv=cpv, within_months=months, limit=limit)
    total = renewals.count(conn, buyer=authority, cpv=cpv, within_months=months)
    scope = ", ".join(filter(None, [f"köpare '{authority}'" if authority else "", f"CPV '{cpv}'" if cpv else ""]))
    if not items:
        return [types.TextContent(type="text", text=(
            f"Inga ramavtal{' för ' + scope if scope else ''} väntas upphandlas igen inom {months} månader "
            "enligt vår data. Prova ett längre months, en kortare CPV-prefix eller köparens namn som "
            "Upphandlingsmyndigheten skriver det."))]
    lines = [f"**Väntas upphandlas{' — ' + scope if scope else ''}**",
             f"{total} avtal och ramavtal löper ut och ska upphandlas igen inom {months} månader; "
             f"de {len(items)} som går ut först:", ""]
    for x in items:
        held = ", ".join(s["name"] for s in x["incumbents"])
        more = x["suppliers"] - len(x["incumbents"])
        held += f" och {more} till" if more > 0 and held else ""
        if x["open_id"]:
            lines.append(f"- **Ute nu:** {x['open_title']} — {x['buyer']} ({seo.SITE_URL}/tenders/{x['open_id']}). "
                         f"Förra: {x['title']}, {x['published_text']}.")
        elif x["exact"]:
            more = (f", med förlängningar till {x['final_text']}" if x["final_text"] else
                    f", kan förlängas {x['renewals']} gång{'er' if x['renewals'] != 1 else ''}" if x["renewals"] else "")
            lines.append(f"- **{x['title']}** — {x['buyer']}. Avtalet löper till {x['end_text']}{more} "
                         f"(enligt TED-annonsen {seo.SITE_URL}/tenders/{x['tender_id']}, CPV {x['cpv']}).")
        else:
            lines.append(f"- **{x['title']}** — {x['buyer']}. Senast {x['latest_text']} "
                         f"(uppskattning; förra publicerades {x['published_text']}, CPV {x['cpv']}).")
        if held:
            lines.append(f"  Har avtalet: {held}.")
    lines += ["", renewals.CAVEAT, f"Lista: {seo.SITE_URL}/upphandlingar/vantas",
              "Uppgifter: TED (EU) och Upphandlingsmyndigheten | Bearbetning: Agentanbud"]
    return [types.TextContent(type="text", text="\n".join(lines))]


def _sector_arg(args: dict):
    """(hub, error) from sector or cpv. hub has .slug, .match and .phrase."""
    from types import SimpleNamespace
    from app import hubs
    sector = (args.get("sector") or "").strip()
    cpv = "".join(ch for ch in str(args.get("cpv") or "") if ch.isdigit())
    if sector:
        low = sector.casefold()
        hub = hubs.find("bransch", low) or next(
            (h for h in hubs.SECTORS if h.name.casefold() == low or low in h.name.casefold()), None)
        if hub is None:
            return None, ("Okänd bransch '" + sector + "'. Välj en av: "
                          + ", ".join(h.slug for h in hubs.SECTORS) + ", eller ange cpv.")
        return hub, None
    if cpv:
        return SimpleNamespace(slug=f"cpv-{cpv}", match=(cpv,), phrase=f"inom CPV {cpv}", path=None), None
    return None, None


async def _what_changed(conn, args: dict) -> list[types.Content]:
    """Signals (app/signals.py) for an industry, a CPV prefix or a buyer, as text."""
    from types import SimpleNamespace
    from app import renewals, seo, signals
    authority = (args.get("authority") or "").strip()
    days = max(1, min(int(args.get("days") or 7), 90))
    limit = max(1, min(int(args.get("limit") or 10), 50))
    hub, err = _sector_arg(args)
    if err:
        return [types.TextContent(type="text", text=err)]
    per = {k: limit for k in signals.PER_KIND}
    cpv = tuple(hub.match) if hub is not None else ()
    expected = renewals.expected(conn, buyer=authority, cpv=cpv, within_months=12, limit=200)
    if authority:
        sig = signals.for_buyer(conn, authority, expected, days=days, per_kind=per, within=hub)
        if not sig["found"]:
            return [types.TextContent(type="text", text=(
                f"Hittar ingen köpare som heter '{authority}' i Agentanbuds data. Skriv namnet som i "
                "annonserna, t.ex. 'Region Skåne' eller 'Göteborgs Stad', eller sök med "
                f"get_authority(name='{authority}')."))]
        scope = "hos " + authority + (f" {hub.phrase}" if hub is not None else "")
    else:
        hub = hub or SimpleNamespace(slug="alla", match=("",), phrase="i hela Sverige", path=None)
        sig = signals.for_sector(conn, hub, expected, days=days, per_kind=per)
        scope = hub.phrase
    head = f"**Vad som hänt {scope} — senaste {days} dagarna (publicerat {sig['since']} och senare)**"
    if not sig["count"]:
        return _with_freshness(conn, [types.TextContent(type="text", text=(
            f"{head}\n\nInget nytt: inga tilldelningar, förhandsannonser eller väntade avtal som kommit ut. "
            "Prova fler days, en bredare bransch eller köparens namn som det står i annonserna."))])
    url = seo.SITE_URL
    lines = [head, sig["summary"], ""]

    def who(x):
        return "" if authority else f" — {x['buyer']}"

    L = sig["lists"]
    if L["renewal"]:
        lines.append("**Väntade avtal ute igen**")
        for x in L["renewal"]:
            held = ", ".join(s["name"] for s in x["incumbents"])
            more = x["suppliers"] - len(x["incumbents"])
            held += f" och {more} till" if more > 0 and held else ""
            lines.append(f"- {x['title']}{who(x)} ({url}/tenders/{x['id']}). Förra: {x['prev_title']}, "
                         f"{x['prev_text']}." + (f" Har avtalet: {held}." if held else ""))
        lines.append("")
    if L["award"]:
        lines.append("**Tilldelat**")
        for x in L["award"]:
            won = ", ".join(x["winners"]) + (f" och {x['more']} till" if x["more"] else "")
            val = f", {x['value_text']}" if x["value_text"] else ""
            lines.append(f"- {x['date_text']}: {x['title']}{who(x)} → {won}{val} ({url}/tenders/{x['id']})")
            if x["prev"]:
                p = x["prev"]
                pw = ", ".join(p["winners"]) + (f" och {p['more']} till" if p["more"] else "")
                tag = "samma leverantör igen" if x["same"] else "ny leverantör"
                lines.append(f"  Förra gången ({p['month_text']}, {p['title']}): {pw} — {tag}.")
        lines.append("")
    if L["pin"]:
        lines.append("**Förhandsannonser (det som kommer)**")
        for x in L["pin"]:
            lines.append(f"- {x['date_text']}: {x['title']}{who(x)} ({url}/tenders/{x['id']})")
        lines.append("")
    if L["new"]:
        lines.append("**Nya köpare i branschen**" if hub is not None and hub.slug != "alla"
                     else "**Nya köpare (första annonsen hos oss)**")
        for x in L["new"]:
            lines.append(f"- {x['date_text']}: {x['buyer']} — {x['title']} ({url}/tenders/{x['id']})")
        lines.append("")
    lines += [
        "\"Förra gången\" är köparens senaste tilldelning i TED minst ett halvår tidigare med samma CPV-kategori "
        "och ett gemensamt ord i titeln: ett köp av samma slag, inte säkert samma avtal. \"Ny köpare\": ingen "
        f"tidigare annons eller tilldelning i branschen hos oss (tilldelningar sedan {sig['since_text']}).",
        "Fråga igen om en vecka med days=7 för det som kommit sedan dess.",
        "Uppgifter: TED (EU), Mercell, Kommersannons och Upphandlingsmyndigheten | Bearbetning: Agentanbud",
    ]
    return _with_freshness(conn, [types.TextContent(type="text", text="\n".join(lines))])


async def _get_supplier(conn, args: dict) -> list[types.Content]:
    """A supplier's page as text: what it has won, from whom and in what.

    Same data and rules as /leverantor/{slug} (app/suppliers.py), including
    that only a legal entity — never a number that could be a person's — is
    found or shown.
    """
    from app import seo, suppliers
    from mcp_shared import UHM_ATTRIBUTION
    q = (args.get("name") or "").strip()
    if not q:
        return [types.TextContent(type="text", text="Ange name: företagsnamn (del av) eller organisationsnummer.")]
    hits = suppliers.find(conn, q, 6)
    if not hits:
        return [types.TextContent(type="text", text=(
            f"Ingen leverantör med minst {suppliers.PAGE_MIN_CONTRACTS} tilldelade kontrakt matchar '{q}'. "
            "Prova en kortare del av namnet, eller organisationsnumret. Använd get_winner_history för "
            "att se vem som vinner hos en viss köpare eller i en bransch."))]
    exact = [h for h in hits if h["name"].casefold() == q.casefold()]
    if len(hits) > 1 and not exact:
        lines = [f"Flera leverantörer matchar '{q}' — ange organisationsnumret för en av dem:", ""]
        lines += [f"- **{h['name']}** (org.nr {h['orgnr']}) — {h['n']} kontrakt hos {h['buyers']} köpare"
                  for h in hits]
        return [types.TextContent(type="text", text="\n".join(lines))]
    page = suppliers.supplier_page(conn, (exact or hits)[0]["orgnr"])
    if not page:
        return [types.TextContent(type="text", text="Leverantören hittades inte.")]
    lines = [f"**{page['name']}** (org.nr {page['orgnr']}{', ' + page['size'].lower() if page['size'] else ''})",
             "", suppliers.supplier_answer(page), ""]
    facts = []
    if page["frameworks_pct"] is not None:
        facts.append(f"{page['frameworks_pct']} % ramavtal")
    if page["below_threshold_pct"] is not None:
        facts.append(f"{page['below_threshold_pct']} % under EU:s tröskelvärden")
    if page["appealed_pct"]:
        facts.append(f"{page['appealed_pct']} % i överprövade upphandlingar")
    if facts:
        line = ", ".join(facts)
        lines += [line[:1].upper() + line[1:] + ".", ""]
    if page["buyers"]:
        lines.append("**Köpare**")
        lines += [f"- {b['name']} — {b['n']} kontrakt" for b in page["buyers"]]
        lines.append("")
    if page["usual"]:
        lines.append("**Branscher (CPV)**")
        lines += [f"- {u['label']} ({u['code']}) — {u['n']}" for u in page["usual"]]
        lines.append("")
    if page["recent"]:
        lines.append("**Senaste tilldelningarna**")
        lines += [f"- {r['title']} — {r['buyer']}, {r['date']}" for r in page["recent"][:10]]
        lines.append("")
    lines += [f"Sida: {seo.SITE_URL}/leverantor/{page['slug']}",
              "Statistiken publiceras årsvis; de senaste månadernas kontrakt finns inte med än.",
              UHM_ATTRIBUTION]
    return [types.TextContent(type="text", text="\n".join(lines))]


def _as_cpv_list(raw) -> list:
    """Normalise a cpv_codes cell (JSON string or list) to a list of str."""
    if isinstance(raw, list):
        return [str(c) for c in raw]
    if isinstance(raw, str) and raw:
        try:
            return [str(c) for c in json.loads(raw)]
        except Exception:
            return []
    return []


async def _similar_tenders(conn, args: dict) -> list[types.Content]:
    """Find tenders similar to a given one by shared CPV codes + same buyer."""
    tid = args.get("id")
    if not isinstance(tid, int):
        return [types.TextContent(type="text", text="Missing or invalid 'id' (must be integer).")]
    src_row = conn.execute(
        "SELECT id, title, authority, cpv_codes FROM tenders WHERE id = ?", (tid,)
    ).fetchone()
    if not src_row:
        return [types.TextContent(type="text", text=f"Tender {tid} not found.")]
    src = _row_dict(src_row)
    src_cpvs = _as_cpv_list(src.get("cpv_codes"))
    src_auth = (src.get("authority") or "").strip()

    # Candidate fetch: share a CPV group (first 4 digits) OR same buyer.
    prefixes = sorted({c[:4] for c in src_cpvs if c})
    clauses, params = [], []
    for p in prefixes:
        clauses.append("cpv_codes LIKE ?")
        params.append(f'%"{p}%')
    if src_auth:
        clauses.append("authority = ?")
        params.append(src_auth)
    if not clauses:
        return [types.TextContent(
            type="text",
            text=f"Upphandling #{tid} saknar CPV-koder och upphandlare — går inte att hitta liknande.")]

    where = f"({' OR '.join(clauses)}) AND id != ?"
    params.append(tid)
    if args.get("open_only", True):
        where += " AND source_system != 'ted_awards' AND (deadline > ? OR (deadline IS NULL AND (source_system = 'lov' OR published_at IS NULL OR published_at >= date('now', '-60 days'))))"
        params.append(datetime.now().isoformat(timespec="seconds"))

    rows = conn.execute(
        f"""SELECT id, source_system, source_id, tender_url, title, authority,
                   cpv_codes, deadline, value, region
            FROM tenders WHERE {where} LIMIT 300""",
        params,
    ).fetchall()

    src_set = set(src_cpvs)
    scored = []
    for r in rows:
        t = _row_dict(r)
        shared = len(src_set & set(_as_cpv_list(t.get("cpv_codes"))))
        score = shared * 2 + (3 if (t.get("authority") or "").strip() == src_auth and src_auth else 0)
        if score > 0:
            scored.append((score, t))
    scored.sort(key=lambda x: x[0], reverse=True)
    limit = min(args.get("limit", 10), 30)
    top = [t for _, t in scored[:limit]]

    if not top:
        return [types.TextContent(
            type="text",
            text=f"Inga liknande upphandlingar hittades för #{tid}. Prova open_only=false för att inkludera stängda.")]

    header = f"{len(top)} upphandlingar liknande #{tid} — {src.get('title') or '(utan titel)'}"[:120]
    body = "\n\n---\n\n".join(_format_tender(t) for t in top)
    return [types.TextContent(type="text", text=f"{header}\n\n{body}")]


async def _deadline_calendar(conn, args: dict) -> list[types.Content]:
    """Upcoming deadlines within N days, soonest first, with urgency buckets."""
    days = min(max(int(args.get("days", 30)), 1), 365)
    now = datetime.now()
    cutoff = (now + timedelta(days=days)).isoformat(timespec="seconds")

    where = ["deadline IS NOT NULL", "deadline > ?", "deadline <= ?"]
    params: list = [now.isoformat(timespec="seconds"), cutoff]
    cpv = (args.get("cpv") or "").strip()
    authority = (args.get("authority") or "").strip()
    if cpv:
        where.append("cpv_codes LIKE ?")
        params.append(f'%"{cpv}%')
    if authority:
        where.append("authority LIKE ?")
        params.append(f"%{authority}%")

    limit = min(int(args.get("limit", 25)), 100)
    rows = conn.execute(
        f"""SELECT id, source_system, source_id, tender_url, title, authority,
                   cpv_codes, deadline, value, region
            FROM tenders WHERE {' AND '.join(where)}
            ORDER BY deadline ASC LIMIT ?""",
        params + [limit],
    ).fetchall()

    scope = ", ".join(filter(None, [
        f"CPV '{cpv}'" if cpv else "",
        f"upphandlare '{authority}'" if authority else "",
    ]))
    scope_str = f" ({scope})" if scope else ""
    if not rows:
        return _with_freshness(conn, [types.TextContent(
            type="text",
            text=f"Inga upphandlingar stänger inom {days} dagar{scope_str}.")])

    week = month = 0
    tender_lines = []
    for r in rows:
        t = _row_dict(r)
        d = _days_until(t.get("deadline"))
        if d is None:
            continue
        if d <= 7:
            week += 1
        if d <= 30:
            month += 1
        flag = "⚠️ " if d <= 3 else ""
        value = f" · {t['value']:,.0f} SEK".replace(",", " ") if t.get("value") else ""
        tender_lines.append(
            f"- {flag}**{d}d** — {(t.get('title') or '(utan titel)')[:70]} "
            f"[{t.get('authority') or '—'}]{value}  (#{t['id']})"
        )
    lines = [
        f"**Deadlines inom {days} dagar{scope_str}** — {len(tender_lines)} upphandlingar, snarast först:",
        f"⏰ {week} stänger inom en vecka, {month} inom en månad.",
        "",
        *tender_lines,
    ]
    return _with_freshness(conn, [types.TextContent(type="text", text="\n".join(lines))])


# ----- Blog tools -----------------------------------------------------------

def _post_engagement(conn, slug: str) -> tuple[int, int]:
    r = conn.execute(
        "SELECT SUM(CASE WHEN pe.kind='view' THEN 1 ELSE 0 END), "
        "       SUM(CASE WHEN pe.kind='read' THEN 1 ELSE 0 END) "
        "FROM posts p LEFT JOIN post_events pe ON pe.post_id = p.id WHERE p.slug = ?",
        (slug,),
    ).fetchone()
    return (r[0] or 0, r[1] or 0) if r else (0, 0)


async def _list_posts(conn, args: dict) -> list[types.Content]:
    limit = min(int(args.get("limit", 20)), 50)
    tag = (args.get("tag") or "").strip()
    rows = conn.execute(
        "SELECT slug, title, summary, tags, published_at FROM posts "
        "WHERE status = 'published' ORDER BY published_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    items = []
    for r in rows:
        d = _row_dict(r)
        try:
            tags = json.loads(d.get("tags") or "[]")
        except Exception:
            tags = []
        if tag and tag not in tags:
            continue
        items.append((d, tags))
    if not items:
        return [types.TextContent(type="text", text="Inga blogginlägg ännu.")]
    lines = [f"**{len(items)} blogginlägg:**", ""]
    for d, tags in items:
        tagstr = f" [{', '.join(tags)}]" if tags else ""
        lines.append(f"- {(d.get('published_at') or '')[:10]} — **{d['title']}** (`{d['slug']}`){tagstr}")
        if d.get("summary"):
            lines.append(f"    {d['summary']}")
    return [types.TextContent(type="text", text="\n".join(lines))]


async def _get_post(conn, args: dict) -> list[types.Content]:
    slug = (args.get("slug") or "").strip()
    if not slug:
        return [types.TextContent(type="text", text="Ange 'slug'.")]
    row = conn.execute(
        "SELECT slug, title, summary, body_md, author, published_at FROM posts WHERE slug = ?",
        (slug,),
    ).fetchone()
    if not row:
        return [types.TextContent(type="text", text=f"Inget inlägg med slug '{slug}'.")]
    d = _row_dict(row)
    views, reads = _post_engagement(conn, slug)
    body = (
        f"# {d['title']}\n\n_{(d.get('published_at') or '')[:10]} · {d.get('author')}_\n\n"
        f"{d.get('body_md') or ''}\n\n---\n📊 {views} visningar · {reads} läste hela."
    )
    return [types.TextContent(type="text", text=body)]


async def _list_synonyms(conn, args: dict) -> list[types.Content]:
    """The learned synonyms (app/learned.py), for an agent to review."""
    from app import learned
    status = (args.get("status") or "suggested").strip().lower()
    limit = max(1, min(int(args.get("limit") or 50), 200))
    rows = [r for r in learned.listing(conn, 5000) if r["alt"]]
    counts = {k: sum(r["status"] == k for r in rows) for k in ("suggested", "active", "dormant", "rejected")}
    pick = rows if status == "all" else [r for r in rows if r["status"] == status]
    head = (f"**Synonymer:** {counts['suggested']} väntar på granskning, {counts['active']} söks med, "
            f"{counts['dormant']} vilande (prövas igen varje natt), {counts['rejected']} avvisade.")
    if not pick:
        return [types.TextContent(type="text", text=head + f"\n\nInga med status '{status}'.")]
    lines = [head, "", f"**{status}** ({min(len(pick), limit)} av {len(pick)}), sökning → föreslaget ord:", ""]
    for r in pick[:limit]:
        tag = "" if status != "all" else f"[{r['status']}] "
        lines.append(f"- {tag}`{r['term']}` → `{r['alt']}` · {r['open_hits'] or 0} öppna träffar · {r['reason'] or ''}")
    if status in ("suggested", "all") and counts["suggested"]:
        lines += ["", "Granska med review_synonym(term, alt, decision='active' | 'rejected'). Godkänn bara ett ord "
                  "som betyder samma sak som sökningen; avvisa bredare kategorier och andra betydelser. "
                  "Ett beslut går att ändra genom att anropa igen."]
    return [types.TextContent(type="text", text="\n".join(lines))]


async def _review_synonym(conn, args: dict) -> list[types.Content]:
    from app import learned
    term, alt = (args.get("term") or "").strip(), (args.get("alt") or "").strip()
    decision = (args.get("decision") or "").strip().lower()
    if not term or not alt or decision not in ("active", "rejected"):
        return [types.TextContent(type="text", text="Ange term, alt och decision ('active' eller 'rejected').")]
    try:
        found = learned.set_status(conn, term, alt, decision)
    except learned.Refused as exc:
        return [types.TextContent(type="text", text=(
            f"Spärrad: `{term}` → `{alt}` kan inte godkännas ({exc}). Ordet hittar annonser i fel bransch, "
            f"för många annonser eller är inget ord, och skulle göra sökningen sämre. Avvisa det i stället."))]
    if not found:
        return [types.TextContent(type="text", text=f"Hittade inget förslag `{term}` → `{alt}`. Se list_synonyms.")]
    what = "söks nu med" if decision == "active" else "söks inte med"
    return [types.TextContent(type="text", text=f"✅ `{term}` → `{alt}`: {decision}. `{alt}` {what} när någon söker `{term}` (inom tio minuter).")]


async def _get_post_stats(conn, args: dict) -> list[types.Content]:
    slug = (args.get("slug") or "").strip()
    if slug:
        rows = conn.execute(
            "SELECT slug, title FROM posts WHERE slug = ?", (slug,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT slug, title FROM posts WHERE status = 'published' "
            "ORDER BY published_at DESC LIMIT 30"
        ).fetchall()
    if not rows:
        return [types.TextContent(type="text", text="Inga inlägg att visa statistik för.")]
    lines = ["**Engagemang per inlägg** (visningar · läste hela · läs-grad):", ""]
    for r in rows:
        views, reads = _post_engagement(conn, r["slug"])
        rate = f"{100 * reads // views}%" if views else "—"
        lines.append(f"- **{r['title']}** — {views} visningar · {reads} läste hela · {rate}  (`{r['slug']}`)")
    lines.append("")
    lines.append("💡 Använd läs-graden för att välja ämnen som engagerar till nästa inlägg.")
    return [types.TextContent(type="text", text="\n".join(lines))]


async def _create_post(conn, args: dict) -> list[types.Content]:
    title = (args.get("title") or "").strip()
    body_md = (args.get("body_md") or "").strip()
    if not title or not body_md:
        return [types.TextContent(type="text", text="Ange både 'title' och 'body_md'.")]
    res = _db_create_post(conn, {
        "title": title, "body_md": body_md,
        "summary": args.get("summary"), "tags": args.get("tags"),
        "image_url": args.get("image_url"),
    })
    return [types.TextContent(
        type="text",
        text=f"✅ Publicerat: **{title}**\nURL: https://www.agentanbud.se/blogg/{res['slug']}\nslug: `{res['slug']}`",
    )]


async def _update_post(conn, args: dict) -> list[types.Content]:
    slug = (args.get("slug") or "").strip()
    if not slug:
        return [types.TextContent(type="text", text="Ange 'slug'.")]
    fields = {k: args[k] for k in ("title", "summary", "body_md", "tags", "image_url", "status") if k in args}
    ok = _db_update_post(conn, slug, fields)
    msg = f"✅ Uppdaterat inlägg '{slug}'." if ok else f"Hittade inget inlägg '{slug}' att uppdatera."
    return [types.TextContent(type="text", text=msg)]


def profile_rows(conn, args: dict) -> list:
    """The rows for a profile: any keyword, any CPV prefix, every region,
    open only by default, soonest deadline first. Shared by match_profile
    and GET /api/profile."""
    where = []
    params: list = []

    keywords = args.get("keywords", [])
    if keywords:
        kw_ors = " OR ".join(["(title LIKE ? OR description LIKE ?)" for _ in keywords])
        where.append(f"({kw_ors})")
        for kw in keywords:
            params.extend([f"%{kw}%", f"%{kw}%"])

    cpv_prefixes = args.get("cpv_prefixes", [])
    if cpv_prefixes:
        cpv_ors = " OR ".join(["cpv_codes LIKE ?" for _ in cpv_prefixes])
        where.append(f"({cpv_ors})")
        for pfx in cpv_prefixes:
            params.append(f'%"{pfx}%')

    regions = args.get("regions", [])
    if regions:
        reg_ands = " AND ".join(["region LIKE ?" for _ in regions])
        where.append(f"({reg_ands})")
        for r in regions:
            params.append(f"%{r}%")

    if args.get("open_only", True):
        where.append("source_system != 'ted_awards' AND (deadline > ? OR (deadline IS NULL AND (source_system = 'lov' OR published_at IS NULL OR published_at >= date('now', '-60 days'))))")
        params.append(datetime.now().isoformat(timespec="seconds"))

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    limit = min(args.get("limit", 20), 50)
    rows = conn.execute(
        f"""
        SELECT id, source_system, tender_url, title, authority, deadline, value, region, cpv_codes
        FROM tenders {where_sql}
        ORDER BY
            CASE WHEN deadline IS NULL THEN 1 ELSE 0 END,
            deadline ASC NULLS LAST
        LIMIT ?
        """,
        params + [limit],
    ).fetchall()
    return rows


async def _match_profile(conn, args: dict) -> list[types.Content]:
    """Match tenders against a profile: keywords (any-match) + CPV prefixes + regions."""
    keywords, cpv_prefixes, regions = (args.get(k, []) for k in ("keywords", "cpv_prefixes", "regions"))
    items = [_row_dict(r) for r in profile_rows(conn, args)]
    if not items:
        profile_str = ", ".join(filter(None, [
            f"keywords={keywords}" if keywords else "",
            f"cpv={cpv_prefixes}" if cpv_prefixes else "",
            f"regions={regions}" if regions else "",
        ]))
        return _with_freshness(conn, [types.TextContent(
            type="text", text=f"Inga matchande upphandlingar för {profile_str}.")])

    header = f"**{len(items)} matchande upphandlingar** (profil: {args})"
    body = "\n\n---\n\n".join(_format_tender(t) for t in items)
    return _with_freshness(conn, [types.TextContent(type="text", text=f"{header}\n\n{body}")])


def _format_knowledge(k: dict) -> str:
    """Format one knowledge item for LLM consumption."""
    type_label = "Kriterium" if k["source_system"] == "criteria" else "Fråga"
    lines = [f"**[{k['id']}] {type_label}: {k.get('title', '(ingen titel)')}**"]
    if k.get("category"):
        lines.append(f"Kategori: {k['category']}")
    if k.get("subcategory") and k.get("subcategory") != k.get("category"):
        lines.append(f"Subkategori: {k['subcategory']}")
    if k.get("tags"):
        lines.append(f"Taggar: {', '.join(k['tags'][:5])}")
    if k.get("excerpt"):
        lines.append(f"\n{k['excerpt'][:500]}")
    if k.get("url"):
        lines.append(f"\nLäs mer: {k['url']}")
    return "\n".join(lines)


async def _search_knowledge(conn, args: dict) -> list[types.Content]:
    """Search the knowledge base — criteria or Q&A."""
    where = []
    params: list = []
    q = args.get("q", "")
    if not q:
        return [types.TextContent(type="text", text="Missing 'q' (search term).")]
    where.append("(title LIKE ? OR excerpt LIKE ? OR tags LIKE ?)")
    params.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
    if args.get("source"):
        where.append("source_system = ?")
        params.append(args["source"])
    if args.get("category"):
        where.append("(category = ? OR subcategory = ?)")
        params.extend([args["category"], args["category"]])
    where_sql = "WHERE " + " AND ".join(where)
    limit = min(args.get("limit", 10), 50)
    rows = conn.execute(
        f"""
        SELECT id, source_system, source_id, url, title, category, subcategory,
               tags, excerpt
        FROM knowledge {where_sql}
        ORDER BY source_system, id
        LIMIT ?
        """,
        params + [limit],
    ).fetchall()
    items = [_row_dict(r) for r in rows]
    if not items:
        return [types.TextContent(
            type="text",
            text=f"Inga kunskapsresultat för '{q}'. Prova andra termer eller ta bort filter."
        )]
    src_label = args.get("source", "alla typer")
    header = f"**{len(items)} kunskapsresultat för '{q}'** (typ: {src_label})"
    body = "\n\n---\n\n".join(_format_knowledge(k) for k in items)
    return [types.TextContent(type="text", text=f"{header}\n\n{body}")]


async def _get_knowledge(conn, args: dict) -> list[types.Content]:
    """Get full details of a single knowledge item."""
    kid = args.get("id")
    if not isinstance(kid, int):
        return [types.TextContent(type="text", text="Missing or invalid 'id' (must be integer).")]
    row = conn.execute(
        "SELECT id, source_system, source_id, url, title, category, subcategory, "
        "tags, excerpt, body, fetched_at FROM knowledge WHERE id = ?",
        (kid,),
    ).fetchone()
    if not row:
        return [types.TextContent(type="text", text=f"Knowledge item {kid} not found.")]
    k = _row_dict(row)
    return [types.TextContent(type="text", text=_format_knowledge(k))]



async def _get_usage_stats(conn, args: dict) -> list[types.Content]:
    """Site-usage figures, formatted for an agent about to write about them.
    Aggregate only — nothing here identifies a visitor."""
    days = args.get("days")
    try:
        days = int(days) if days is not None else None
    except (TypeError, ValueError):
        days = None
    if days is not None:
        days = max(1, min(365, days))
    # The same cache as /analytics: a scan of usage_log takes tens of seconds,
    # and an operator agent polling this tool must not start one per call.
    from app import usage_cache
    summary = usage_cache.for_db(DB_PATH).get(days)
    if not summary["events_total"]:
        return [types.TextContent(
            type="text",
            text="Ingen användning loggad för den perioden. "
                 "Prova utan days-parameter för hela perioden.",
        )]
    return [types.TextContent(type="text", text=format_usage_markdown(summary))]


# ----- Server registration (mcp 1.x / 2.x) ----------------------------------
# Both branches expose the same tools and call the same implementations —
# only the way handlers attach to Server changed between major versions.

if MCP_V1:
    try:
        server = Server("agentanbud", instructions=mcp_shared.MONITORING_HINT)
    except TypeError:  # mcp releases before server instructions
        server = Server("agentanbud")

    @server.list_tools()
    async def _list_tools_v1() -> list[types.Tool]:
        return _tool_objects()

    @server.call_tool()
    async def _call_tool_v1(name: str, arguments: dict) -> list[types.Content]:
        return await call_tool(name, arguments)

else:
    async def _on_list_tools(ctx, params) -> types.ListToolsResult:
        return types.ListToolsResult(tools=_tool_objects())

    async def _on_call_tool(ctx, params) -> types.CallToolResult:
        content = await call_tool(params.name, params.arguments or {})
        return types.CallToolResult(content=list(content))

    server = Server(
        "agentanbud",
        instructions=mcp_shared.MONITORING_HINT,
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
    )


# ----- Entry point ----------------------------------------------------------

async def main():
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
