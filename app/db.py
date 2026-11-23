"""Database connection and schema. Tables are created automatically on start."""

import json
import logging
import os

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app import config

log = logging.getLogger("db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sellers (
    seller_id         text PRIMARY KEY,
    status            text NOT NULL DEFAULT 'discovered',
    discovered_at     timestamptz NOT NULL DEFAULT now(),
    detailed_at       timestamptz,
    processed_at      timestamptz,
    updated_at        timestamptz NOT NULL DEFAULT now(),
    attempts          int NOT NULL DEFAULT 0,
    last_error        text,

    seller_name       text,
    business_name     text,
    address           text,
    city              text,
    state             text,
    zip               text,
    phone             text,
    email             text,
    top_brand         text,
    buy_box_pct       int,
    ratings_lifetime  int,
    ratings_365d      int,
    rating_pct        int,
    storefront_asins  int,
    is_fba            boolean,
    storefront_url    text,
    products_url      text,

    best_asin         text,
    best_title        text,
    best_brand        text,
    best_category     text,
    best_sales_rank   int,
    best_monthly_sold int,
    best_product_url  text,

    hero_keyword      text,
    competitor_1      text,
    competitor_2      text,
    seller_position   int,

    seller_domain     text,
    domain_status     text,
    domain_by         text,
    domain_at         timestamptz,
    domain_skips      int NOT NULL DEFAULT 0,
    reserved_by       text,
    reserved_until    timestamptz
);

CREATE INDEX IF NOT EXISTS sellers_status_idx       ON sellers (status);
CREATE INDEX IF NOT EXISTS sellers_discovered_at_idx ON sellers (discovered_at);
CREATE INDEX IF NOT EXISTS sellers_detailed_at_idx  ON sellers (detailed_at);
CREATE INDEX IF NOT EXISTS sellers_processed_at_idx ON sellers (processed_at);
CREATE INDEX IF NOT EXISTS sellers_domain_at_idx    ON sellers (domain_at);
CREATE INDEX IF NOT EXISTS sellers_domain_queue_idx ON sellers (domain_status, status);

ALTER TABLE sellers ADD COLUMN IF NOT EXISTS website_status     text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS website_url        text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS website_domain     text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS website_score      int;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS website_match_type text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS website_matched_on text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS website_evidence   text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS website_checked_at timestamptz;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS website_attempts   int NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS sellers_website_status_idx ON sellers (website_status);
CREATE INDEX IF NOT EXISTS sellers_website_checked_idx ON sellers (website_checked_at);

ALTER TABLE sellers ADD COLUMN IF NOT EXISTS email_status text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS contact_email text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS contact_name text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS contact_position text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS contact_seniority text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS contact_type text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS contact_confidence int;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS contact_verification text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS contact_role text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS contact_domain text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS hunter_total int;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS email_checked_at timestamptz;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS email_attempts int NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS sellers_email_status_idx ON sellers (email_status);
CREATE INDEX IF NOT EXISTS sellers_email_checked_idx ON sellers (email_checked_at);

ALTER TABLE sellers ADD COLUMN IF NOT EXISTS ai_status   text;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS ai_at       timestamptz;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS ai_attempts int NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS sellers_ai_status_idx ON sellers (ai_status);

-- Search profiles: saved Keepa filter combinations, rotated automatically (app/discovery.py)
CREATE TABLE IF NOT EXISTS search_profiles (
    id               serial PRIMARY KEY,
    name             text NOT NULL UNIQUE,
    notes            text,
    filters          jsonb NOT NULL DEFAULT '{}'::jsonb,
    rating_field     text NOT NULL DEFAULT 'ratingCount365',
    rating_min       int NOT NULL DEFAULT 0,
    rating_max       int NOT NULL DEFAULT 100,
    enabled          boolean NOT NULL DEFAULT true,
    send_to_funnel   boolean NOT NULL DEFAULT true,
    interval_days    int NOT NULL DEFAULT 7,
    run_requested    boolean NOT NULL DEFAULT false,
    status           text NOT NULL DEFAULT 'idle',
    last_error       text,
    last_run_at      timestamptz,
    last_finished_at timestamptz,
    runs             int NOT NULL DEFAULT 0,
    last_found       int NOT NULL DEFAULT 0,
    last_new         int NOT NULL DEFAULT 0,
    total_new        int NOT NULL DEFAULT 0,
    consecutive_zero int NOT NULL DEFAULT 0,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS search_runs (
    id          serial PRIMARY KEY,
    profile_id  int REFERENCES search_profiles(id) ON DELETE SET NULL,
    status      text NOT NULL DEFAULT 'running',
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    found       int NOT NULL DEFAULT 0,
    new         int NOT NULL DEFAULT 0,
    tokens      int NOT NULL DEFAULT 0,
    queries     int NOT NULL DEFAULT 0,
    error       text,
    state       jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS search_runs_status_idx ON search_runs (status);

ALTER TABLE sellers ADD COLUMN IF NOT EXISTS source_profile_id int;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS source_run_id     int;
ALTER TABLE sellers ADD COLUMN IF NOT EXISTS in_funnel         boolean NOT NULL DEFAULT true;
CREATE INDEX IF NOT EXISTS sellers_source_profile_idx ON sellers (source_profile_id);

-- API usage per day (app/usage.py)
CREATE TABLE IF NOT EXISTS api_usage (
    day    date NOT NULL,
    api    text NOT NULL,
    calls  int NOT NULL DEFAULT 0,
    units  bigint NOT NULL DEFAULT 0,
    ok     int NOT NULL DEFAULT 0,
    errors int NOT NULL DEFAULT 0,
    PRIMARY KEY (day, api)
);

CREATE TABLE IF NOT EXISTS hunter_cache (
    domain     text PRIMARY KEY,
    results    jsonb NOT NULL,
    fetched_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS serper_cache (
    name_key   text PRIMARY KEY,
    query      text NOT NULL,
    results    jsonb NOT NULL,
    fetched_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS keyword_cache (
    keyword    text PRIMARY KEY,
    results    jsonb NOT NULL,
    fetched_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pipeline_state (
    key        text PRIMARY KEY,
    value      jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Supabase exposes tables in "public" through its web API: Row Level Security with no
-- policies blocks that API completely. The app connects as the database owner, so it is
-- not affected. (Harmless on any other Postgres.)
ALTER TABLE sellers        ENABLE ROW LEVEL SECURITY;
ALTER TABLE keyword_cache  ENABLE ROW LEVEL SECURITY;
ALTER TABLE serper_cache   ENABLE ROW LEVEL SECURITY;
ALTER TABLE hunter_cache   ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE search_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE search_runs     ENABLE ROW LEVEL SECURITY;
ALTER TABLE api_usage       ENABLE ROW LEVEL SECURITY;
"""


VIEWS = """
-- Easy views for browsing in the Supabase Table Editor. Rebuilt on every start.
-- security_invoker: the views follow the tables' Row Level Security, so Supabase's
-- public web API can't read them either.
DROP VIEW IF EXISTS v_guide, v_enriched_leads, v_leads_with_email, v_leads_need_website, v_leads;

CREATE VIEW v_leads WITH (security_invoker = on) AS
SELECT
    CASE status
        WHEN 'discovered'  THEN '1. Found (no details yet)'
        WHEN 'detailed'    THEN '2. Details fetched'
        WHEN 'enriching'   THEN '3. Being enriched now'
        WHEN 'enriched'    THEN '4. Enriched (Keepa products)'
        WHEN 'no_products' THEN 'Skipped: no products on Amazon'
        WHEN 'failed'      THEN 'Skipped: enrichment failed'
        WHEN 'not_brand'   THEN 'Skipped: not a brand'
        WHEN 'not_found'   THEN 'Skipped: seller gone from Keepa'
        ELSE status END                                        AS lead_stage,
    seller_name, top_brand AS brand, business_name,
    seller_domain                                              AS website,
    CASE WHEN domain_status = 'found' THEN coalesce(domain_by, 'team')
         WHEN domain_status = 'not_found' THEN 'Team: no website'
         WHEN website_status = 'no_match' THEN 'Serper: no verified match'
         WHEN website_status IS NULL THEN 'Not searched yet'
         ELSE website_status END                               AS website_source,
    contact_email                                              AS email,
    CASE email_status
        WHEN 'found'      THEN coalesce(contact_role, 'found')
        WHEN 'none'       THEN 'Hunter: no decision maker or inbox'
        WHEN 'no_website' THEN 'Hunter: no website found'
        WHEN 'error'      THEN 'Hunter: error'
        ELSE CASE WHEN seller_domain IS NULL THEN 'Needs a website first' ELSE 'Not looked up yet' END
    END                                                        AS email_result,
    contact_name, contact_position,
    hero_keyword, competitor_1, competitor_2,
    CASE WHEN ai_status = 'done' THEN 'ChatGPT' WHEN ai_status = 'error' THEN 'ChatGPT: failed'
         WHEN hero_keyword IS NOT NULL THEN 'Keepa search (earlier method)'
         ELSE 'Not yet (step 5 runs after the email is found)' END AS keyword_source,
    seller_position AS seller_rank_in_top_20,
    best_title AS best_product, best_product_url, best_monthly_sold,
    phone, email AS keepa_email, address, city, state, zip,
    ratings_365d, ratings_lifetime, buy_box_pct, storefront_asins,
    storefront_url, products_url,
    seller_id, status, website_status, domain_status, email_status, ai_status,
    processed_at AS enriched_at, detailed_at, discovered_at
FROM sellers;

CREATE VIEW v_enriched_leads WITH (security_invoker = on) AS
SELECT * FROM v_leads WHERE status = 'enriched';

CREATE VIEW v_leads_with_email WITH (security_invoker = on) AS
SELECT * FROM v_leads WHERE status = 'enriched' AND email_status = 'found';

CREATE VIEW v_leads_need_website WITH (security_invoker = on) AS
SELECT * FROM v_leads WHERE status = 'enriched' AND website IS NULL AND domain_status IS NULL;

CREATE VIEW v_guide WITH (security_invoker = on) AS
WITH meanings(field, value, meaning, sort) AS (VALUES
    ('status', 'discovered',  'Found by Keepa Seller Finder, details not fetched yet', 1),
    ('status', 'detailed',    'Name, address, brand fetched; waiting for enrichment', 2),
    ('status', 'enriching',   'Being enriched right now', 3),
    ('status', 'enriched',    'Keepa enrichment done: best product (step 2)', 4),
    ('status', 'no_products', 'Skipped: Keepa shows no products for this seller', 5),
    ('status', 'failed',      'Skipped: enrichment failed 3 times', 6),
    ('status', 'not_brand',   'Skipped: all its brands are Generic (not a brand)', 7),
    ('status', 'not_found',   'Skipped: Keepa no longer has this seller', 8),
    ('website_status', 'found',    'Serper found a verified website (score 85+)', 1),
    ('website_status', 'no_match', 'Serper searched, no verified website', 2),
    ('website_status', 'error',    'Serper search failed 3 times', 3),
    ('website_status', 'no_name',  'No brand or business name to search', 4),
    ('website_status', NULL,       'Not searched by Serper yet', 5),
    ('domain_status', 'found',     'Website known (Serper, Hunter or team)', 1),
    ('domain_status', 'not_found', 'Team marked: no website', 2),
    ('domain_status', NULL,        'No website yet', 3),
    ('email_status', 'found',      'Email found (decision maker or general inbox)', 1),
    ('email_status', 'none',       'Hunter: no decision maker or general inbox', 2),
    ('email_status', 'no_website', 'Hunter: no website found by company name', 3),
    ('email_status', 'error',      'Hunter lookup failed 3 times', 4),
    ('email_status', NULL,         'Not looked up yet (needs a website, enriched leads only)', 5),
    ('ai_status', 'done',  'Step 5 done: ChatGPT wrote hero keyword + competitors', 1),
    ('ai_status', 'error', 'Step 5 failed 3 times', 2),
    ('ai_status', NULL,    'Step 5 not run (runs after the email is found)', 3),
    ('contact_role', 'CEO / founder / owner', 'Email belongs to a decision maker', 1),
    ('contact_role', 'general inbox', 'info@, sales@, hello@ ... (no decision maker found)', 2),
    ('contact_role', 'other inbox',   'Another shared inbox', 3)
),
counts AS (
    SELECT 'status' AS field, status AS value, count(*) AS n FROM sellers GROUP BY 2
    UNION ALL SELECT 'website_status', website_status, count(*) FROM sellers GROUP BY 2
    UNION ALL SELECT 'domain_status', domain_status, count(*) FROM sellers GROUP BY 2
    UNION ALL SELECT 'email_status', email_status, count(*) FROM sellers GROUP BY 2
    UNION ALL SELECT 'ai_status', ai_status, count(*) FROM sellers GROUP BY 2
    UNION ALL SELECT 'contact_role', contact_role, count(*) FROM sellers WHERE contact_role IS NOT NULL GROUP BY 2
)
SELECT m.field AS column_name, coalesce(m.value, '(empty)') AS value_to_filter, m.meaning,
       coalesce(c.n, 0) AS sellers
FROM meanings m LEFT JOIN counts c ON c.field = m.field AND c.value IS NOT DISTINCT FROM m.value
ORDER BY m.field, m.sort;

COMMENT ON VIEW v_leads IS 'All sellers with easy column names. See v_guide for every filter value.';
COMMENT ON VIEW v_enriched_leads IS 'Enriched leads only (Total leads processed).';
COMMENT ON VIEW v_leads_with_email IS 'Enriched leads that have an email.';
COMMENT ON VIEW v_leads_need_website IS 'Enriched leads with no website yet (for the team).';
COMMENT ON VIEW v_guide IS 'Every value of each status column, what it means, and how many sellers have it.';
COMMENT ON COLUMN sellers.status IS 'discovered, detailed, enriching, enriched, no_products, failed, not_brand, not_found (see v_guide)';
COMMENT ON COLUMN sellers.website_status IS 'found, no_match, error, no_name, or empty = not searched (see v_guide)';
COMMENT ON COLUMN sellers.domain_status IS 'found, not_found, or empty (see v_guide)';
COMMENT ON COLUMN sellers.email_status IS 'found, none, no_website, error, or empty = not looked up (see v_guide)';
COMMENT ON COLUMN sellers.seller_domain IS 'The seller website used for emails (Serper, Hunter or team)';
COMMENT ON COLUMN sellers.contact_email IS 'Email from Hunter: decision maker, else general inbox';
"""

VIEWS_STATUS = {"ok": None, "error": None}
_pool = None


def _normalize_url(url):
    # Railway gives postgresql://; some tools give postgres://. psycopg takes both.
    return url.strip()


def pool():
    global _pool
    if _pool is None:
        if not config.DATABASE_URL:
            raise RuntimeError("DATABASE_URL is not set")
        url = _normalize_url(config.DATABASE_URL)
        # Supabase's session pooler allows only a small number of connections per project.
        default_max = 10 if "pooler.supabase.com" in url else 40
        _pool = ConnectionPool(
            url,
            min_size=1,
            max_size=int(os.environ.get("DB_POOL_MAX") or default_max),
            timeout=120,
            kwargs={"row_factory": dict_row, "autocommit": True},
            open=True,
        )
    return _pool


def describe_url(url):
    """Host, port, user and database of a connection string, never the password."""
    try:
        from psycopg.conninfo import conninfo_to_dict
        d = conninfo_to_dict(url)
        return f"host={d.get('host')} port={d.get('port') or 5432} user={d.get('user')} db={d.get('dbname')}"
    except Exception as exc:
        return f"(the connection string can't be read: {type(exc).__name__})"


def check_connection(url=None):
    """One direct connection attempt with a short timeout, to surface the real error."""
    import psycopg
    url = _normalize_url(url or config.DATABASE_URL)
    try:
        with psycopg.connect(url, connect_timeout=15) as conn:
            conn.execute("SELECT 1")
        return None
    except Exception as exc:
        msg = str(exc).strip().replace("\n", " ")
        try:
            from psycopg.conninfo import conninfo_to_dict
            pw = conninfo_to_dict(url).get("password")
            if pw:
                msg = msg.replace(pw, "***")
        except Exception:
            pass
        return f"{msg[:400]} [{describe_url(url)}]"


def init_schema():
    with pool().connection() as conn:
        conn.execute(SCHEMA)
    try:
        with pool().connection() as conn:
            conn.execute(VIEWS)
        VIEWS_STATUS["ok"], VIEWS_STATUS["error"] = True, None
    except Exception as exc:  # views are a convenience; never block the pipeline on them
        VIEWS_STATUS["ok"], VIEWS_STATUS["error"] = False, str(exc)[:300]
        log.warning("Couldn't create the browsing views: %s", exc)
    log.info("Database schema ready")


def query(sql, params=None):
    with pool().connection() as conn:
        return conn.execute(sql, params or ()).fetchall()


def query_one(sql, params=None):
    with pool().connection() as conn:
        return conn.execute(sql, params or ()).fetchone()


def execute(sql, params=None):
    with pool().connection() as conn:
        cur = conn.execute(sql, params or ())
        return cur.rowcount


def get_state(key, default=None):
    row = query_one("SELECT value FROM pipeline_state WHERE key = %s", (key,))
    return row["value"] if row else default


def set_state(key, value):
    execute(
        """INSERT INTO pipeline_state (key, value, updated_at) VALUES (%s, %s, now())
           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
        (key, Jsonb(value)),
    )


def jsonb(value):
    return Jsonb(value)


def dumps(value):
    return json.dumps(value, default=str)
