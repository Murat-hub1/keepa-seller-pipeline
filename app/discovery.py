"""Seller discovery with saved search profiles (Keepa Seller Finder), rotated automatically.

A search profile is a saved filter combination: Keepa filters (US address, Buy Box %,
storefront size, ...) plus a ratings range. Profiles take turns: the one that ran longest
ago (or that someone pressed "Run now" on) runs next. Each run is one or more Keepa queries:

- Keepa returns at most 10,000 sellers per query. A group with more is split: first the
  ratings range in halves (0-100 -> 0-50 + 51-100 ...), then single Buy Box % values, then
  tracking-date halves, until every group fits. Progress is saved after every query in
  search_runs.state, so a restart carries on where it stopped.
- New sellers are inserted with ON CONFLICT DO NOTHING on the seller ID (the primary key),
  so a seller is never duplicated; each one remembers the profile that found it first.
- A profile that finds 0 new sellers 3 runs in a row is paused automatically.
"""

import datetime as dt
import logging
import math
import time

from app import config, db
from app.keepa import KeepaError

log = logging.getLogger("discovery")

KEEPA_EPOCH_MINUTES = 21_564_000
RATING_FIELDS = ("ratingCount365", "ratingCountLifetime")
AUTO_PAUSE_AFTER = 3   # runs in a row with 0 new sellers


def keepa_now_minutes():
    return int(time.time() // 60) - KEEPA_EPOCH_MINUTES


def now():
    return dt.datetime.now(dt.timezone.utc)


# ------------------------------------------------------------------ profiles
def ensure_profiles():
    """First start with profiles: turn the current filters into "Core persona" (keeping its
    history) and add two wider starter profiles. Existing sellers are credited to Core."""
    if db.query_one("SELECT count(*) AS n FROM search_profiles")["n"]:
        return
    old = db.get_state("discovery") or {}
    finished = old.get("finished_at")
    core = db.query_one(
        """INSERT INTO search_profiles (name, notes, filters, rating_field, rating_min, rating_max,
                                        last_finished_at, runs)
           VALUES ('Core persona', 'US, Buy Box 90%%+, up to 100 ratings in 365 days (the original filters)',
                   %s, %s, %s, %s, %s, %s) RETURNING id""",
        (db.jsonb(config.SELLER_FILTERS), config.RATING_FIELD, config.RATINGS_365_MIN, config.RATINGS_365_MAX,
         finished, old.get("runs") or (1 if finished else 0)),
    )["id"]
    n = db.execute("UPDATE sellers SET source_profile_id = %s WHERE source_profile_id IS NULL", (core,))
    db.execute("UPDATE search_profiles SET total_new = %s WHERE id = %s", (n, core))
    us = {"addressCountry": ["us"], "activeOnly": True}
    db.execute(
        """INSERT INTO search_profiles (name, notes, filters, rating_field, rating_min, rating_max) VALUES
           ('Buy Box 80-89%%', 'Same as Core, but Buy Box 80-89%%', %s, 'ratingCount365', 0, 100),
           ('101-300 ratings', 'Same as Core, but 101-300 ratings in 365 days', %s, 'ratingCount365', 101, 300)""",
        (db.jsonb(dict(us, buyBoxNewOwnershipRate_gte=80, buyBoxNewOwnershipRate_lte=89)),
         db.jsonb(dict(us, buyBoxNewOwnershipRate_gte=90))),
    )
    log.info("Search profiles created; %s existing sellers credited to Core persona", n)


def due_profile_sql():
    # "Run now" works on paused profiles too (one run); otherwise enabled profiles take turns.
    return """(run_requested OR (enabled AND (last_finished_at IS NULL
                           OR last_finished_at + make_interval(days => interval_days) <= now())))"""


def running_run():
    return db.query_one("SELECT * FROM search_runs WHERE status = 'running' ORDER BY id LIMIT 1")


def due():
    if running_run():
        return True
    return bool(db.query_one(f"SELECT 1 AS x FROM search_profiles WHERE {due_profile_sql()} LIMIT 1"))


def start_run():
    p = db.query_one(
        f"""SELECT * FROM search_profiles WHERE {due_profile_sql()}
            ORDER BY run_requested DESC, last_finished_at NULLS FIRST, id LIMIT 1"""
    )
    if not p:
        return None
    rf = p["rating_field"] if p["rating_field"] in RATING_FIELDS else "ratingCount365"
    state = {
        "buckets": [{"f": {f"{rf}_gte": p["rating_min"], f"{rf}_lte": p["rating_max"]}, "page": 0, "level": "rating"}],
        "unsupported": [], "verified": [], "capped": 0,
    }
    run = db.query_one(
        """INSERT INTO search_runs (profile_id, state) VALUES (%s, %s) RETURNING *""",
        (p["id"], db.jsonb(state)),
    )
    db.execute("""UPDATE search_profiles SET status = 'running', run_requested = false, last_error = NULL,
                  last_run_at = now() WHERE id = %s""", (p["id"],))
    log.info("Discovery run %s started for profile %r", run["id"], p["name"])
    return run


def finish_run(run, profile, status="done", error=None):
    db.execute(
        """UPDATE search_runs SET status = %s, finished_at = now(), error = %s, state = %s WHERE id = %s""",
        (status, error, db.jsonb({k: v for k, v in run["state"].items() if k != "buckets"}), run["id"]),
    )
    if status != "done":
        db.execute("""UPDATE search_profiles SET status = 'error', last_error = %s, last_finished_at = now()
                      WHERE id = %s""", (error, profile["id"]))
        return
    zero = profile["consecutive_zero"] + 1 if run["new"] == 0 else 0
    paused = zero >= AUTO_PAUSE_AFTER
    db.execute(
        """UPDATE search_profiles SET status = %s, last_finished_at = now(), runs = runs + 1,
                  last_found = %s, last_new = %s, total_new = total_new + %s, consecutive_zero = %s,
                  enabled = enabled AND NOT %s
           WHERE id = %s""",
        ("auto-paused: no new sellers in 3 runs" if paused else "idle",
         run["found"], run["new"], run["new"], zero, paused, profile["id"]),
    )
    log.info("Discovery run %s (%s) finished: %s sellers seen, %s new%s", run["id"], profile["name"],
             run["found"], run["new"], " - profile auto-paused" if paused else "")


# ------------------------------------------------------------------ splitting
def split_bucket(bucket, profile, unsupported):
    """Split a group with more than 10,000 sellers into smaller groups."""
    f, level = bucket["f"], bucket["level"]
    rf = profile["rating_field"]
    lo, hi = f.get(f"{rf}_gte", 0), f.get(f"{rf}_lte", 0)
    filters = profile["filters"] or {}
    children = []
    if level == "rating" and hi > lo:
        mid = (lo + hi) // 2
        children = [{"f": dict(f, **{f"{rf}_gte": lo, f"{rf}_lte": mid}), "page": 0, "level": "rating"},
                    {"f": dict(f, **{f"{rf}_gte": mid + 1, f"{rf}_lte": hi}), "page": 0, "level": "rating"}]
        return children  # ratings ranges always narrow results: no "parent" fallback needed
    bb_lo = filters.get("buyBoxNewOwnershipRate_gte", 0)
    bb_hi = filters.get("buyBoxNewOwnershipRate_lte", 100)
    if level == "rating" and "buybox" not in unsupported and bb_hi > bb_lo:
        children = [{"f": dict(f, buyBoxNewOwnershipRate_gte=x, buyBoxNewOwnershipRate_lte=x), "page": 0,
                     "level": "buybox"} for x in range(bb_lo, bb_hi + 1)]
    elif level in ("rating", "buybox", "tracked") and "tracked" not in unsupported:
        t_lo = f.get("trackedSince_gte", 0)
        t_hi = f.get("trackedSince_lte", keepa_now_minutes())
        if t_hi - t_lo > 24 * 60:  # don't split below one day
            mid = (t_lo + t_hi) // 2
            children = [{"f": dict(f, trackedSince_gte=t_lo, trackedSince_lte=mid), "page": 0, "level": "tracked"},
                        {"f": dict(f, trackedSince_gte=mid + 1, trackedSince_lte=t_hi), "page": 0, "level": "tracked"}]
    for c in children:
        c["parent"] = {"f": f, "level": level}
    return children


def save_sellers(ids, profile, rating_hint=None, run_id=None):
    """Insert new sellers only. Returns how many were new."""
    if not ids:
        return 0
    with db.pool().connection() as conn:
        new = conn.execute(
            """INSERT INTO sellers (seller_id, ratings_365d, source_profile_id, source_run_id, in_funnel)
               SELECT unnest(%s::text[]), %s, %s, %s, %s
               ON CONFLICT (seller_id) DO NOTHING""",
            (ids, rating_hint, profile["id"] if profile else None, run_id,
             bool(profile["send_to_funnel"]) if profile else True),
        ).rowcount
        if profile and profile["send_to_funnel"]:
            # Found before by a collect-only profile: now it goes through the funnel too.
            conn.execute("UPDATE sellers SET in_funnel = true WHERE seller_id = ANY(%s) AND NOT in_funnel", (ids,))
    return new


def _fallback_to_parent(state, bucket):
    kind = bucket["level"]
    state["unsupported"] = sorted(set(state.get("unsupported", [])) | {kind})
    parent = bucket["parent"]
    state["buckets"] = [b for b in state["buckets"] if b.get("parent") != parent]
    state["buckets"].insert(0, {"f": parent["f"], "page": 1, "level": parent["level"], "nosplit": True})


def _save_run(run):
    db.execute("UPDATE search_runs SET state = %s, found = %s, new = %s, tokens = %s, queries = %s WHERE id = %s",
               (db.jsonb(run["state"]), run["found"], run["new"], run["tokens"], run["queries"], run["id"]))


# ------------------------------------------------------------------ one step
def step(keepa):
    """Run one Keepa query of the current discovery run. Returns tokens spent."""
    run = running_run() or start_run()
    if not run:
        return 0
    profile = db.query_one("SELECT * FROM search_profiles WHERE id = %s", (run["profile_id"],))
    if not profile:
        db.execute("UPDATE search_runs SET status = 'cancelled', finished_at = now() WHERE id = %s", (run["id"],))
        return 0
    state = run["state"]
    if not state["buckets"]:
        finish_run(run, profile)
        return 0

    bucket = state["buckets"][0]
    rf = profile["rating_field"]
    per_page = config.DISCOVERY_PER_PAGE
    selection = dict(profile["filters"] or {})
    selection.update(bucket["f"])
    selection["sort"] = [[rf, "desc"]]
    selection["perPage"] = per_page
    selection["page"] = bucket["page"]
    cost = 10 + math.ceil(per_page / 100)

    try:
        data, spent = keepa.seller_finder(selection, cost=cost)
    except KeepaError as exc:
        if exc.status == 400 and bucket.get("parent"):
            log.warning("Keepa rejected the %s split (%s); paging the parent group instead", bucket["level"], exc.message)
            _fallback_to_parent(state, bucket)
            run["tokens"] += 10
            _save_run(run)
            return 10
        if exc.status == 400:
            # The profile's own filters are invalid: stop this run and show why on the dashboard.
            finish_run(run, profile, status="failed", error=f"Keepa rejected these filters: {exc.message}")
            return 0
        raise

    run["tokens"] += spent
    run["queries"] += 1
    ids = data.get("sellerIdList") or []
    total = data.get("totalResults", len(ids)) or 0
    kind = bucket["level"]
    if bucket.get("parent") and bucket["page"] == 0 and kind not in state.setdefault("verified", []):
        if total >= bucket.get("ptotal", 0) > 0:
            log.warning("The %s split had no effect; paging the parent group instead", kind)
            _fallback_to_parent(state, bucket)
            _save_run(run)
            return spent
        state["verified"].append(kind)

    lo, hi = bucket["f"].get(f"{rf}_gte"), bucket["f"].get(f"{rf}_lte")
    hint = lo if rf == "ratingCount365" and lo == hi else None
    new = save_sellers(ids, profile, hint, run["id"])
    run["found"] += len(ids)
    run["new"] += new
    log.info("Discovery %r %s page %s: %s IDs (%s new), group total %s",
             profile["name"], _describe(bucket["f"], rf), bucket["page"], len(ids), new, total)

    state["buckets"].pop(0)
    if bucket["page"] == 0 and total > config.KEEPA_RESULT_CAP and not bucket.get("nosplit"):
        children = split_bucket(bucket, profile, state.get("unsupported", []))
        if len(state["buckets"]) > 5000:
            children = []  # safety valve against runaway splitting
        for c in children:
            c["ptotal"] = total
        if children:
            state["buckets"][0:0] = children
            _save_run(run)
            return spent
        state["capped"] = state.get("capped", 0) + (total - config.KEEPA_RESULT_CAP)
        log.warning("Group %s has %s sellers; Keepa caps at %s and it can't be split further",
                    _describe(bucket["f"], rf), total, config.KEEPA_RESULT_CAP)
    pages = math.ceil(min(total, config.KEEPA_RESULT_CAP) / per_page)
    if bucket["page"] + 1 < pages and ids:
        state["buckets"].insert(0, dict(bucket, page=bucket["page"] + 1))
    _save_run(run)
    return spent


def _describe(f, rf):
    parts = []
    if f"{rf}_gte" in f:
        parts.append(f"ratings={f[f'{rf}_gte']}-{f.get(f'{rf}_lte')}")
    if "buyBoxNewOwnershipRate_gte" in f and "buyBoxNewOwnershipRate_lte" in f:
        parts.append(f"buybox={f['buyBoxNewOwnershipRate_gte']}")
    if "trackedSince_gte" in f:
        parts.append(f"tracked={f['trackedSince_gte']}-{f['trackedSince_lte']}")
    return "[" + " ".join(parts) + "]"
