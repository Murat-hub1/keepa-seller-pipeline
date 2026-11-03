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

# --- Marketplace ------------------------------------------------------------
KEEPA_DOMAIN = _env("KEEPA_DOMAIN", 1)  # 1 = Amazon.com

# --- Who we target (Keepa Seller Finder filters) ----------------------------
BUY_BOX_MIN = _env("BUY_BOX_MIN", 90)          # Buy Box share >= 90%
RATINGS_LIFETIME_MIN = _env("RATINGS_LIFETIME_MIN", 0)
RATINGS_LIFETIME_MAX = _env("RATINGS_LIFETIME_MAX", 100)  # <= 100 lifetime ratings

SELLER_FILTERS = {
    "addressCountry": ["us"],
    "buyBoxNewOwnershipRate_gte": BUY_BOX_MIN,
    "activeOnly": True,
}
# The lifetime-ratings range is applied per discovery bucket (one query per
# ratings value), so it is not part of SELLER_FILTERS.

# --- Discovery --------------------------------------------------------------
DISCOVERY_PER_PAGE = _env("DISCOVERY_PER_PAGE", 500)
KEEPA_RESULT_CAP = 10_000          # Keepa returns at most 10,000 per query
DISCOVERY_INTERVAL_DAYS = _env("DISCOVERY_INTERVAL_DAYS", 7)

# --- Token split between stages (shares are relative) -----------------------
SHARE_ENRICHMENT = _env("SHARE_ENRICHMENT", 70)
SHARE_DETAILS = _env("SHARE_DETAILS", 20)
SHARE_DISCOVERY = _env("SHARE_DISCOVERY", 10)

# --- Seller details ---------------------------------------------------------
DETAILS_BATCH = _env("DETAILS_BATCH", 20)   # sellers per request (max 100)

# --- Enrichment -------------------------------------------------------------
BEST_PRODUCT_CANDIDATES = _env("BEST_PRODUCT_CANDIDATES", 3)  # top ASINs looked up
COMPETITOR_RESULTS = _env("COMPETITOR_RESULTS", 20)           # top N search results
MAX_ATTEMPTS = _env("MAX_ATTEMPTS", 3)
OPENAI_MODEL = _env("OPENAI_MODEL", "gpt-4.1-mini")

# --- Web page ---------------------------------------------------------------
WEB_PORT = _env("WEB_PORT", 8080)
DOMAIN_RESERVE_MINUTES = _env("DOMAIN_RESERVE_MINUTES", 15)
DAILY_TARGET = _env("DAILY_TARGET", 800)

# --- Health thresholds --------------------------------------------------------
HEARTBEAT_SECONDS = 30
HEARTBEAT_STALE_MINUTES = 10
