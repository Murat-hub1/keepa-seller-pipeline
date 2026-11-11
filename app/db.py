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
"""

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
