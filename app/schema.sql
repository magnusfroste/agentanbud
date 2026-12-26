-- Agentanbud schema — mirrors the public fields of offentlig.ai's `tenders`
-- table so we can ingest Mercell / TED records directly.

CREATE TABLE IF NOT EXISTS tenders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_system TEXT NOT NULL,           -- 'mercell' | 'ted' | ...
    source_id TEXT NOT NULL,               -- unique ID within source (Mercell id, TED publication-number, ...)
    tender_url TEXT,                       -- canonical deeplink to the source
    title TEXT,
    authority TEXT,                        -- contracting authority / buyer
    cpv_codes TEXT,                        -- JSON list of CPV codes
    deadline TEXT,                         -- ISO8601
    published_at TEXT,                     -- ISO8601 date
    description TEXT,
    value REAL,                            -- estimated value in SEK
    procedure TEXT,                        -- e.g. "Open procedure"
    contract_type TEXT,
    document_type TEXT,
    region TEXT,
    winner_name TEXT,                      -- JSON list of awarded suppliers (ted_awards only)
    raw_json TEXT,                         -- full source record (for debugging)
    fetched_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_system, source_id)
);

CREATE INDEX IF NOT EXISTS idx_tenders_pubdate ON tenders(published_at);
CREATE INDEX IF NOT EXISTS idx_tenders_source ON tenders(source_system);
CREATE INDEX IF NOT EXISTS idx_tenders_authority ON tenders(authority);
CREATE INDEX IF NOT EXISTS idx_tenders_deadline ON tenders(deadline);

CREATE TABLE IF NOT EXISTS sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    status TEXT NOT NULL,                  -- 'ok' | 'error'
    count INTEGER NOT NULL DEFAULT 0,
    message TEXT,
    run_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_synclog_source_time ON sync_log(source, run_at DESC);

-- Knowledge base — sustainability criteria + Q&A from Upphandlingsmyndigheten.
-- Separate from tenders: these are reference material, not active procurements.
-- Same shape: (source_system, source_id) for upsert deduplication.
CREATE TABLE IF NOT EXISTS knowledge (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_system TEXT NOT NULL,           -- 'criteria' | 'questions'
    source_id TEXT NOT NULL,
    url TEXT,
    title TEXT,
    category TEXT,                          -- primary category (from breadcrumb level 3 or first tag)
    subcategory TEXT,                       -- secondary
    tags TEXT,                              -- JSON list of all categories / tags
    excerpt TEXT,                            -- short summary / question text
    body TEXT,                              -- full text if available (currently same as excerpt)
    raw_json TEXT,
    fetched_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_system, source_id)
);

CREATE INDEX IF NOT EXISTS idx_knowledge_source ON knowledge(source_system);
CREATE INDEX IF NOT EXISTS idx_knowledge_category ON knowledge(category);
CREATE INDEX IF NOT EXISTS idx_knowledge_subcategory ON knowledge(subcategory);

-- Blog — agent-authored posts about Swedish public procurement.
-- An AI agent (with the admin key) creates posts via MCP/REST; the public
-- reads them. body_md is Markdown, rendered to HTML at request time.
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,              -- URL slug, e.g. 'nya-lou-troskelvarden-2026'
    title TEXT NOT NULL,
    summary TEXT,                           -- short excerpt (list view + og:description)
    body_md TEXT NOT NULL,                  -- Markdown source
    tags TEXT,                              -- JSON list of tags
    image_url TEXT,                         -- optional hero image (https URL)
    author TEXT DEFAULT 'Agentanbud AI',
    status TEXT DEFAULT 'published',        -- 'published' | 'draft'
    published_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_posts_status_pub ON posts(status, published_at DESC);

-- Engagement events — privacy-preserving: no IP, no cookies, no PII.
-- 'view' = post page loaded; 'read' = reader scrolled to the end.
CREATE TABLE IF NOT EXISTS post_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                     -- 'view' | 'read'
    day TEXT,                               -- YYYY-MM-DD (for daily aggregation)
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_post_events ON post_events(post_id, kind);

-- Usage log — every search/tool-call, tagged by channel (browser/mcp/api).
-- Powers /analytics: what's being searched for, and how Agentanbud is used.
-- Privacy-preserving: no IP, no cookies, no user-agent stored (only a bot
-- boolean in meta).
CREATE TABLE IF NOT EXISTS usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,                 -- 'browser' | 'mcp' | 'api'
    action TEXT NOT NULL,                  -- 'search' | 'view' | 'tool:search_tenders' | ...
    query TEXT,                            -- search term (or path for views)
    meta TEXT,                             -- JSON with extra filters (source, cpv, results, bot, ...)
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_usage_log_time ON usage_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_log_channel ON usage_log(channel);

-- Aggregated counters — one row per (day, kind) instead of one row per event.
-- Crawlers generate ~97% of pageviews; storing each one bloated usage_log
-- (98k rows / 143 MB in three weeks) without adding any information beyond
-- "how many". Bot views are counted here; human/search/agent events stay in
-- usage_log because their detail (query, segment, session) is the signal.
CREATE TABLE IF NOT EXISTS daily_counters (
    day TEXT NOT NULL,                     -- YYYY-MM-DD
    kind TEXT NOT NULL,                    -- 'bot_view'
    n INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, kind)
);

-- Full-text index over tenders. External-content table: the rows live in
-- `tenders`, this stores only the inverted index. unicode61 with
-- remove_diacritics=2 folds case for non-ASCII too, so UNDERHÅLLSPLANERING
-- and underhallsplanering both match underhållsplanering — plain LIKE folds
-- ASCII only and missed both.
CREATE VIRTUAL TABLE IF NOT EXISTS tenders_fts USING fts5(
    title,
    description,
    authority,
    content='tenders',
    content_rowid='id',
    tokenize="unicode61 remove_diacritics 2"
);

-- Keep the index in step with the table. upsert_tender() uses INSERT ... ON
-- CONFLICT DO UPDATE, which fires the update trigger, so both paths are
-- covered. External-content tables need the 'delete' row written with the
-- OLD values before the new one is inserted.
CREATE TRIGGER IF NOT EXISTS tenders_fts_ai AFTER INSERT ON tenders BEGIN
    INSERT INTO tenders_fts(rowid, title, description, authority)
    VALUES (new.id, new.title, new.description, new.authority);
END;

CREATE TRIGGER IF NOT EXISTS tenders_fts_ad AFTER DELETE ON tenders BEGIN
    INSERT INTO tenders_fts(tenders_fts, rowid, title, description, authority)
    VALUES ('delete', old.id, old.title, old.description, old.authority);
END;

CREATE TRIGGER IF NOT EXISTS tenders_fts_au AFTER UPDATE ON tenders BEGIN
    INSERT INTO tenders_fts(tenders_fts, rowid, title, description, authority)
    VALUES ('delete', old.id, old.title, old.description, old.authority);
    INSERT INTO tenders_fts(rowid, title, description, authority)
    VALUES (new.id, new.title, new.description, new.authority);
END;

-- ---------------------------------------------------------------------------
-- Operations (/ops). Both tables are small and written off the request path.

-- One row per process start: which build ran, from when. This is the
-- deployment history — the build stamp alone only says what is running now.
CREATE TABLE IF NOT EXISTS deploys (
    started_at  TEXT PRIMARY KEY,
    version     TEXT,
    commit_sha  TEXT,
    built_at    TEXT
);

-- Requests per hour, by kind (page/api/mcp/asset/ops) and status class
-- (2/3/4/5). Counted in memory and flushed once a minute by a background
-- thread, never one write per request: per-request writes are what held the
-- database lock before.
CREATE TABLE IF NOT EXISTS request_hourly (
    hour        TEXT NOT NULL,      -- 'YYYY-MM-DDTHH' UTC
    kind        TEXT NOT NULL,
    status      INTEGER NOT NULL,   -- status // 100
    n           INTEGER NOT NULL DEFAULT 0,
    ms_total    REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, kind, status)
);

-- One random salt per UTC day for the visitor id (app/visitors.py). The row
-- for an earlier day is deleted as soon as today's exists, so an id from a
-- past day cannot be recomputed by anyone.
-- Visitor ids (the same daily hash usage_log holds) whose browser ran the
-- page script that day: a pageview from an id never seen here is a program
-- with a browser's user agent, not a person (app/browsers.py). Pruned with
-- usage_log.
CREATE TABLE IF NOT EXISTS browser_js (
    day      TEXT NOT NULL,
    v        TEXT NOT NULL,
    first_at TEXT NOT NULL,
    PRIMARY KEY (day, v)
);

-- Visitor ids moved out of browser_js because they arrived in a robot wave
-- (app/browsers.waves): kept so a wave is still seen as one when it is looked
-- at again. Pruned with usage_log.
CREATE TABLE IF NOT EXISTS browser_wave (
    day      TEXT NOT NULL,
    v        TEXT NOT NULL,
    first_at TEXT NOT NULL,
    PRIMARY KEY (day, v)
);

CREATE TABLE IF NOT EXISTS visitor_salt (
    day   TEXT PRIMARY KEY,
    salt  TEXT NOT NULL
);

-- Logins to /ops: who tried, from where, with what result. A security log,
-- so it keeps 90 days. The client is the same one-way hash the lockout uses,
-- never the address; the country is Cloudflare's CF-IPCountry.
CREATE TABLE IF NOT EXISTS ops_logins (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S', 'now')),
    outcome     TEXT NOT NULL,     -- inloggad | fel nyckel | spärrad | fel ursprung | ingen nyckel | utloggad
    client      TEXT,
    country     TEXT,
    user_agent  TEXT
);
CREATE INDEX IF NOT EXISTS idx_ops_logins_at ON ops_logins(at DESC);

-- One row per day of usage, for the growth page on /ops. usage_log keeps 30
-- days; growth needs longer memory, so each finished day is summarised here
-- and kept. Small: one row a day. Visitor ids change every day by design, so
-- a week's visitors can only be averaged per day, never counted as unique.
CREATE TABLE IF NOT EXISTS daily_usage (
    day             TEXT PRIMARY KEY,   -- YYYY-MM-DD, UTC
    visitors        INTEGER NOT NULL DEFAULT 0,   -- unique that day (0 before ids existed)
    human_views     INTEGER NOT NULL DEFAULT 0,
    web_searches    INTEGER NOT NULL DEFAULT 0,
    api_searches    INTEGER NOT NULL DEFAULT 0,
    agent_calls     INTEGER NOT NULL DEFAULT 0,
    agent_clients   TEXT                          -- JSON list of client names that did a handshake
);

-- ---------------------------------------------------------------------------
-- Contracts awarded in Sweden, one row per supplier per lot, from
-- Upphandlingsmyndigheten's open statistics (scraper/uhm_contracts.py). Every
-- registered advertising database reports here — e-Avrop and Clira too, which
-- we cannot read directly — and below the EU thresholds as well, where TED
-- has nothing. Published once a year, so this is history, not open tenders.
CREATE TABLE IF NOT EXISTS contracts (
    lot_id          TEXT NOT NULL,      -- anbudsområdes-id
    supplier_key    TEXT NOT NULL,      -- organisation number, or anon:N for a sole trader
    supplier_name   TEXT,               -- NULL when Upphandlingsmyndigheten anonymised it
    supplier_orgnr  TEXT,
    supplier_size   TEXT,               -- Mikroföretag | Små företag | Medelstora företag | Stora företag
    procurement_id  TEXT,               -- upphandlings-id
    title           TEXT,
    buyer_name      TEXT,
    buyer_key       TEXT,               -- buyer_name case-folded, for matching
    buyer_orgnr     TEXT,
    buyer_sector    TEXT,
    cpv             TEXT,               -- main CPV code, eight digits
    published       TEXT,
    year            INTEGER,
    kind            TEXT,               -- Kontrakt | Ramavtal
    procedure       TEXT,
    ad_database     TEXT,
    above_threshold INTEGER,            -- 1 directive-governed, 0 not, NULL unknown
    appealed        INTEGER,            -- 1 the procurement was appealed
    run             INTEGER,            -- import that last saw the row
    PRIMARY KEY (lot_id, supplier_key)
);
CREATE INDEX IF NOT EXISTS idx_contracts_buyer ON contracts(buyer_key);
CREATE INDEX IF NOT EXISTS idx_contracts_supplier ON contracts(supplier_key);
CREATE INDEX IF NOT EXISTS idx_contracts_cpv ON contracts(cpv);
CREATE INDEX IF NOT EXISTS idx_contracts_procurement ON contracts(procurement_id);
-- A tender page's "Förra gången" (app/related.previous_awards) looks up the
-- buyer by the name Upphandlingsmyndigheten writes: without this, every page
-- view scanned all contracts.
CREATE INDEX IF NOT EXISTS idx_contracts_buyer_name ON contracts(buyer_name, cpv);

-- Every advertised procurement in Sweden, from every registered advertising
-- database (scraper/uhm_notices.py): Upphandlingsmyndigheten's yearly open
-- statistics, one row per notice. No deadline and no link, so never a tender
-- to bid on — what was bought, by whom, and through which database, used for
-- buyers' history and to measure what the live sources miss.
CREATE TABLE IF NOT EXISTS uhm_notices (
    procurement_id  TEXT PRIMARY KEY,   -- upphandlings-id, unique across databases
    year            INTEGER,
    published       TEXT,
    title           TEXT,
    buyer_name      TEXT,
    buyer_key       TEXT,               -- buyer_name case-folded, for matching
    buyer_orgnr     TEXT,
    buyer_sector    TEXT,
    cpv             TEXT,               -- main CPV code, eight digits
    category        TEXT,               -- Tjänster | Varor | Byggentreprenad
    kind            TEXT,               -- Kontrakt | Ramavtal
    procedure       TEXT,
    ad_database     TEXT,
    above_threshold INTEGER,            -- 1 directive-governed, 0 not, NULL unknown
    run             INTEGER
);
CREATE INDEX IF NOT EXISTS idx_uhm_notices_buyer ON uhm_notices(buyer_key);
CREATE INDEX IF NOT EXISTS idx_uhm_notices_year ON uhm_notices(year, ad_database);

-- Synonyms learned at night (app/learned.py, scraper/synonyms.py): a search
-- that found nothing, a word the notices use instead, and whether it passed
-- the checks. Only status 'active' is searched with.
CREATE TABLE IF NOT EXISTS learned_terms (
    term        TEXT NOT NULL,          -- the search, case-folded
    alt         TEXT NOT NULL,          -- the suggested word ('' when none came)
    status      TEXT NOT NULL,          -- suggested | active | dormant | rejected
    open_hits   INTEGER,
    reason      TEXT,
    model       TEXT,
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at  TEXT DEFAULT CURRENT_TIMESTAMP,
    reviewed    INTEGER DEFAULT 0,      -- 1 once a person or agent set the status
    PRIMARY KEY (term, alt)
);

-- What a source last delivered, for sources that publish a whole file now
-- and then: an unchanged file is not downloaded again.
CREATE TABLE IF NOT EXISTS source_state (
    source      TEXT PRIMARY KEY,
    value       TEXT,
    updated_at  TEXT DEFAULT CURRENT_TIMESTAMP
);
