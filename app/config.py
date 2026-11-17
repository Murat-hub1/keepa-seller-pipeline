"""All settings in one place.

Change who the pipeline targets by editing SELLER_FILTERS below, or override
any value with a Railway variable of the same name.
"""

import os


def _env(name, default):
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    if isinstance(default, bool):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        return int(value)
    if isinstance(default, float):
        return float(value)
    return value


# --- Keys (set these in Railway -> Variables, never in code) ---------------
KEEPA_API_KEY = _env("KEEPA_API_KEY", "")
OPENAI_API_KEY = _env("OPENAI_API_KEY", "")
DATABASE_URL = _env("DATABASE_URL", "")
# Only while moving databases: the old database to copy everything from (see app/migrate.py).
OLD_DATABASE_URL = _env("OLD_DATABASE_URL", "")

# --- Marketplace ------------------------------------------------------------
KEEPA_DOMAIN = _env("KEEPA_DOMAIN", 1)  # 1 = Amazon.com

# --- Seller persona -----------------------------------------------------------
# 1. Amazon.com sellers                  -> KEEPA_DOMAIN = 1
# 2. US business address                 -> addressCountry = us
# 3. A brand                             -> Buy Box >= 90%, and sellers whose Keepa
#                                           brands are all "Generic" are skipped
# 4. Buy Box share over 90%              -> buyBoxNewOwnershipRate_gte = 90
# 5. Revenue $0-50k / month              -> no Keepa filter; covered by #6
# 6. Up to 100 ratings in last 365 days  -> ratingCount365 0..100
BUY_BOX_MIN = _env("BUY_BOX_MIN", 90)
RATINGS_365_MIN = _env("RATINGS_365_MIN", 0)
RATINGS_365_MAX = _env("RATINGS_365_MAX", 100)
REQUIRE_BRAND = _env("REQUIRE_BRAND", True)

SELLER_FILTERS = {
    "addressCountry": ["us"],
    "buyBoxNewOwnershipRate_gte": BUY_BOX_MIN,
    "activeOnly": True,
}
# The 365-day ratings range is applied per discovery group (one query per
# ratings value, 0..100), so it is not part of SELLER_FILTERS.
RATING_FIELD = "ratingCount365"

# --- Discovery --------------------------------------------------------------
DISCOVERY_PER_PAGE = _env("DISCOVERY_PER_PAGE", 500)
KEEPA_RESULT_CAP = 10_000          # Keepa returns at most 10,000 per query
DISCOVERY_INTERVAL_DAYS = _env("DISCOVERY_INTERVAL_DAYS", 7)

# --- Token split between stages (shares are relative) -----------------------
SHARE_ENRICHMENT = _env("SHARE_ENRICHMENT", 85)
SHARE_DETAILS = _env("SHARE_DETAILS", 10)
SHARE_DISCOVERY = _env("SHARE_DISCOVERY", 5)

# --- Seller details ---------------------------------------------------------
DETAILS_BATCH = _env("DETAILS_BATCH", 0)   # sellers per request (max 100); 0 = auto from Keepa plan

# --- Parallel lanes ---------------------------------------------------------
# 0 = auto: one lane per ~15 Keepa tokens/min (2 at 20/min, 4 at 60/min, 17 at 250/min), re-checked every minute.
WORKER_THREADS = _env("WORKER_THREADS", 0)

# --- Enrichment -------------------------------------------------------------
BEST_PRODUCT_CANDIDATES = _env("BEST_PRODUCT_CANDIDATES", 3)  # top ASINs looked up
COMPETITOR_RESULTS = _env("COMPETITOR_RESULTS", 20)           # top N search results
MAX_ATTEMPTS = _env("MAX_ATTEMPTS", 3)
OPENAI_MODEL = _env("OPENAI_MODEL", "gpt-4.1-mini")

# --- Website finder (Serper) ----------------------------------------------
# The Railway variable may be named SERPER_API_KEY or serper_API_key (any case).
def _find_key(service):
    """Accept SERVICE_API_KEY, service_API_key, "SERVICE_API_KEY " (stray space), SERVICE_KEY, ..."""
    exact, loose = None, None
    for name, value in os.environ.items():
        norm = "".join(ch for ch in name.upper() if ch.isalnum())
        value = (value or "").strip().strip('"').strip("'")
        if not value:
            continue
        if norm == f"{service}APIKEY":
            exact = value
        elif service in norm and "KEY" in norm:
            loose = loose or value
    return exact or loose or ""


SERPER_API_KEY = _find_key("SERPER")
# Names only (never values) of variables that look Serper-related, shown on the dashboard
SERPER_VARS_SEEN = sorted(k for k in os.environ if "SERPER" in k.upper())
SERPER_COUNTRY = _env("SERPER_COUNTRY", "us")           # Google results for one market
SERPER_CONCURRENCY = _env("SERPER_CONCURRENCY", 50)      # parallel requests
SERPER_PER_SECOND = _env("SERPER_PER_SECOND", 50)        # request rate cap (429s are retried)
WEBSITE_MIN_SCORE = _env("WEBSITE_MIN_SCORE", 85)        # 95 = exact domains only, 80 = looser
WEBSITE_ALWAYS_BOTH = _env("WEBSITE_ALWAYS_BOTH", False) # search brand AND business up front (~2x credits)
WEBSITE_BATCH = _env("WEBSITE_BATCH", 50)
WEBSITE_TEST_SIZE = _env("WEBSITE_TEST_SIZE", 200)       # first run checks this many, then waits for "Run all"

# --- Email finder (Hunter.io) ---------------------------------------------
HUNTER_API_KEY = _find_key("HUNTER")
HUNTER_VARS_SEEN = sorted(k for k in os.environ if "HUNTER" in k.upper())
HUNTER_CONCURRENCY = _env("HUNTER_CONCURRENCY", 5)
HUNTER_PER_SECOND = _env("HUNTER_PER_SECOND", 7)        # Hunter allows 15/s AND 500/min: 7/s = 420/min
# Search Hunter by company name for enriched leads Serper found no website for. Off by default.
EMAIL_COMPANY_SEARCH = _env("EMAIL_COMPANY_SEARCH", False)
EMAIL_ALLOW_GENERIC = _env("EMAIL_ALLOW_GENERIC", True)  # info@/sales@ when no person is found
EMAIL_BATCH = _env("EMAIL_BATCH", 25)
EMAIL_TEST_SIZE = _env("EMAIL_TEST_SIZE", 100)          # first run checks this many, then waits for "Run all"

# When Serper or Hunter stops for lack of credits (or a key problem), retry this often,
# so topping up credits is enough. A pause clicked on the dashboard is never undone.
AUTO_RESUME_MINUTES = _env("AUTO_RESUME_MINUTES", 10)

# --- Step 5: hero keyword + competitors with ChatGPT ------------------------
# Runs last, on enriched leads whose email was found. AI_FOR_ALL=true: every enriched lead.
AI_FOR_ALL = _env("AI_FOR_ALL", False)
AI_CONCURRENCY = _env("AI_CONCURRENCY", 10)
AI_BATCH = _env("AI_BATCH", 50)

# --- Web page ---------------------------------------------------------------
WEB_PORT = _env("WEB_PORT", 8080)
DOMAIN_RESERVE_MINUTES = _env("DOMAIN_RESERVE_MINUTES", 15)
# No daily limit: the worker runs continuously, as fast as Keepa tokens refill.

# --- Health thresholds --------------------------------------------------------
HEARTBEAT_SECONDS = 30
HEARTBEAT_STALE_MINUTES = 10
