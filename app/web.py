"""Web page: Dashboard, Discovery, Sellers, API usage and Settings tabs, and the API behind them."""

import csv
import datetime as dt
import io
import json
import re
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

from app import config, db
from app import ai, discovery, emails, migrate, settings, usage, website

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="Lead Pipeline", docs_url=None, redoc_url=None, openapi_url=None)

STARTUP_ERRORS = []

@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/domains.html")
def old_domains():
    return RedirectResponse("/")  # the manual Domain Finder was removed


@app.get("/static/chart.umd.js")
def chart_js():
    # Chart.js 4.4.1 (MIT licence), served by the app itself so the dashboard needs no outside CDN.
    return FileResponse(STATIC / "chart.umd.js", media_type="application/javascript",
                        headers={"Cache-Control": "public, max-age=604800"})


@app.get("/health")
def health():
    return {"ok": True}


# ------------------------------------------------------------------ dashboard
_CACHE = {}


def cached(key, seconds, fn):
    """Heavy counts over all sellers are computed at most once per `seconds`."""
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < seconds:
        return hit[1]
    value = fn()
    _CACHE[key] = (time.monotonic(), value)
    return value


@app.get("/api/stats")
def stats():
    problems, warnings = list(STARTUP_ERRORS), []
    if STARTUP_ERRORS:
        # The worker didn't start: report why right away instead of waiting on the database.
        return JSONResponse({"health": "red", "problems": problems, "warnings": []})
    moving = migrate.status_message()
    if moving:
        return JSONResponse({"health": "amber", "problems": problems, "warnings": [moving]})
    try:
        return cached("stats", 30, _stats)
    except Exception as exc:
        return JSONResponse({
            "health": "red",
            "problems": problems + [f"Can't reach the database: {exc}"],
            "warnings": [],
        })


def _stats():
    problems, warnings = [], []
    totals = db.query_one(
        """SELECT
             count(*)                                                       AS found,
             count(*) FILTER (WHERE NOT in_funnel)                          AS out_of_funnel,
             count(*) FILTER (WHERE discovered_at >= now() - interval '1 day') AS discovered_day,
             count(*) FILTER (WHERE status = 'discovered')                  AS queue_details,
             count(*) FILTER (WHERE status = 'detailed')                    AS queue_enrichment,
             count(*) FILTER (WHERE detailed_at IS NOT NULL)                AS with_details,
             count(*) FILTER (WHERE status = 'enriched')                    AS enriched,
             count(*) FILTER (WHERE status = 'no_products')                 AS no_products,
             count(*) FILTER (WHERE status = 'failed')                      AS failed,
             count(*) FILTER (WHERE status = 'not_brand')                   AS not_brand,
             count(*) FILTER (WHERE processed_at >= date_trunc('day', now())) AS processed_today,
             count(*) FILTER (WHERE processed_at >= now() - interval '1 hour') AS processed_hour,
             count(*) FILTER (WHERE status = 'enriched' AND processed_at >= now() - interval '1 hour') AS enriched_hour,
             count(*) FILTER (WHERE domain_status = 'found')                AS domains_found,
             count(*) FILTER (WHERE domain_status = 'found' AND domain_by = 'Serper (auto)') AS domains_auto,
             count(*) FILTER (WHERE website_status = 'found')               AS web_found,
             count(*) FILTER (WHERE website_status = 'no_match')            AS web_no_match,
             count(*) FILTER (WHERE website_status IN ('error', 'no_name')) AS web_error,
             count(*) FILTER (WHERE website_matched_on = 'Brand name' AND website_status = 'found') AS web_brand,
             count(*) FILTER (WHERE website_status IS NOT NULL
                              AND website_checked_at >= now() - interval '1 hour') AS web_hour,
             count(*) FILTER (WHERE email_status = 'found')                 AS em_found,
             count(*) FILTER (WHERE status = 'enriched' AND seller_domain IS NOT NULL) AS f_websites,
             count(*) FILTER (WHERE status = 'enriched' AND email_status = 'found') AS f_emails,
             count(*) FILTER (WHERE status = 'enriched' AND email_status = 'found'
                              AND hero_keyword IS NOT NULL)                AS f_keywords,
             count(*) FILTER (WHERE ai_status = 'done')                     AS ai_done,
             count(*) FILTER (WHERE ai_status = 'error')                    AS ai_error,
             count(*) FILTER (WHERE ai_at >= now() - interval '1 hour')     AS ai_hour,
             count(*) FILTER (WHERE email_status = 'found' AND contact_type = 'generic') AS em_person,
             count(*) FILTER (WHERE email_status = 'found' AND contact_role = 'CEO / founder / owner') AS em_top,
             count(*) FILTER (WHERE email_status = 'none')                  AS em_none,
             count(*) FILTER (WHERE email_status = 'no_website')            AS em_nosite,
             count(*) FILTER (WHERE domain_by = 'Hunter (auto)')            AS em_hunter_sites,
             count(*) FILTER (WHERE email_status = 'error')                 AS em_error,
             count(*) FILTER (WHERE email_status IS NOT NULL
                              AND email_checked_at >= now() - interval '1 hour') AS em_hour,
             count(*) FILTER (WHERE domain_status = 'not_found')            AS domains_not_found,
             count(*) FILTER (WHERE domain_status IS NULL AND detailed_at IS NOT NULL
                              AND status NOT IN ('not_found', 'not_brand'))                    AS domains_remaining
           FROM sellers"""
    )
    daily = db.query(
        """WITH days AS (
             SELECT generate_series(date_trunc('day', now()) - interval '14 days',
                                    date_trunc('day', now()), interval '1 day') AS day)
           SELECT to_char(d.day, 'YYYY-MM-DD') AS day,
             (SELECT count(*) FROM sellers WHERE status = 'enriched'
                 AND processed_at >= d.day AND processed_at < d.day + interval '1 day') AS enriched,
             (SELECT count(*) FROM sellers WHERE status = 'no_products'
                 AND processed_at >= d.day AND processed_at < d.day + interval '1 day') AS no_products,
             (SELECT count(*) FROM sellers WHERE status = 'failed'
                 AND processed_at >= d.day AND processed_at < d.day + interval '1 day') AS failed,
             (SELECT count(*) FROM sellers
                 WHERE detailed_at >= d.day AND detailed_at < d.day + interval '1 day') AS details,
             (SELECT count(*) FROM sellers
                 WHERE discovered_at >= d.day AND discovered_at < d.day + interval '1 day') AS discovered,
             (SELECT count(*) FROM sellers WHERE domain_status = 'found'
                 AND domain_at >= d.day AND domain_at < d.day + interval '1 day') AS domains,
             (SELECT count(*) FROM sellers WHERE website_status = 'found'
                 AND website_checked_at >= d.day AND website_checked_at < d.day + interval '1 day') AS websites,
             (SELECT count(*) FROM sellers WHERE email_status = 'found'
                 AND email_checked_at >= d.day AND email_checked_at < d.day + interval '1 day') AS emails,
             (SELECT count(*) FROM sellers WHERE ai_status = 'done'
                 AND ai_at >= d.day AND ai_at < d.day + interval '1 day') AS keywords
           FROM days d ORDER BY d.day DESC"""
    )
    heartbeat = db.get_state("heartbeat") or {}
    web_state = website.get_state()
    em_state = emails.get_state()
    ai_waiting = db.query_one(f"SELECT count(*) AS n FROM sellers WHERE {ai.eligible_sql()}")["n"]
    em_remaining = db.query_one(f"SELECT count(*) AS n FROM sellers WHERE {emails.waiting_sql()}")["n"]
    web_remaining = db.query_one(f"SELECT count(*) AS n FROM sellers WHERE {website.eligible_sql()}")["n"]
    run = db.query_one(
        """SELECT r.*, p.name AS profile FROM search_runs r LEFT JOIN search_profiles p ON p.id = r.profile_id
           ORDER BY r.id DESC LIMIT 1""")
    profiles = db.query_one(
        """SELECT count(*) FILTER (WHERE enabled) AS enabled, count(*) AS total,
                  min(last_finished_at + make_interval(days => interval_days)) FILTER (WHERE enabled) AS next_due
           FROM search_profiles""")
    recent = db.query(
        """SELECT seller_id, seller_name, hero_keyword, competitor_1, competitor_2, processed_at
           FROM sellers WHERE status = 'enriched' ORDER BY processed_at DESC LIMIT 10"""
    )
    db_ok = True

    now = dt.datetime.now(dt.timezone.utc)
    hb_age = None
    if heartbeat.get("at"):
        hb_age = (now - dt.datetime.fromisoformat(heartbeat["at"])).total_seconds()
    if hb_age is None:
        problems.append("The worker has never reported in.")
    elif hb_age > config.HEARTBEAT_STALE_MINUTES * 60:
        problems.append(f"The worker hasn't reported in for {int(hb_age // 60)} minutes.")

    if heartbeat.get("last_error_at"):
        err_age = (now - dt.datetime.fromisoformat(heartbeat["last_error_at"])).total_seconds()
        if err_age < 15 * 60:
            warnings.append(f"Recent error: {heartbeat.get('last_error')}")
    if hb_age is not None and hb_age < 600 and totals["queue_enrichment"] > 0 and totals["processed_hour"] == 0:
        uptime = (now - dt.datetime.fromisoformat(heartbeat["started_at"])).total_seconds() if heartbeat.get("started_at") else 0
        if uptime > 3600:
            warnings.append("No leads processed in the last hour.")

    if config.SERPER_API_KEY and web_state.get("last_error_at"):
        age = (now - dt.datetime.fromisoformat(web_state["last_error_at"])).total_seconds()
        if age < 15 * 60 or web_state.get("mode") == "paused":
            warnings.append(f"Website finder: {web_state.get('last_error')}")

    if config.HUNTER_API_KEY and em_state.get("last_error_at"):
        age = (now - dt.datetime.fromisoformat(em_state["last_error_at"])).total_seconds()
        if age < 15 * 60 or em_state.get("mode") == "paused":
            warnings.append(f"Email finder: {em_state.get('last_error')}")

    if ai.STATE.get("last_error_at"):
        age = (now - dt.datetime.fromisoformat(ai.STATE["last_error_at"])).total_seconds()
        if age < 15 * 60:
            warnings.append(f"Keyword + competitor step (ChatGPT): {ai.STATE.get('last_error')}")

    health = "red" if problems else ("amber" if warnings else "green")
    if run and run["status"] == "failed" and run["finished_at"] and (now - run["finished_at"]).total_seconds() < 6 * 3600:
        warnings.append(f"Discovery profile {run['profile']!r}: {run['error']}")
    disc = {
        "status": "running" if run and run["status"] == "running" else "idle",
        "profile": run and run["profile"],
        "groups_left": len(((run or {}).get("state") or {}).get("buckets") or []) if run and run["status"] == "running" else 0,
        "found": run and run["found"],
        "new": run and run["new"],
        "started_at": run and run["started_at"].isoformat(),
        "finished_at": run and run["finished_at"] and run["finished_at"].isoformat(),
        "profiles_enabled": profiles["enabled"],
        "profiles_total": profiles["total"],
        "next_due": profiles["next_due"] and profiles["next_due"].isoformat(),
    }
    return {
        "health": health,
        "problems": problems,
        "warnings": warnings,
        "now": now.isoformat(),
        "db_ok": db_ok,
        "totals": totals,
        "processed_total": totals["enriched"] + totals["no_products"] + totals["failed"],
        "daily": daily,
        "heartbeat": heartbeat,
        "heartbeat_age": hb_age,
        "discovery": disc,
        "recent": recent,
        "database": {
            "host": db.describe_url(config.DATABASE_URL).split(" ")[0].replace("host=", ""),
            "migration": db.get_state("migration"),
            "views": db.VIEWS_STATUS,
        },
        "websites": {
            "enabled": bool(config.SERPER_API_KEY),
            "vars_seen": config.SERPER_VARS_SEEN,
            "mode": web_state["mode"],
            "auto_paused": bool(web_state.get("auto_paused")),
            "retry_minutes": config.AUTO_RESUME_MINUTES,
            "test_size": web_state["test_size"],
            "test_checked": web_state["test_checked"],
            "credits_used": web_state["credits_used"],
            "last_error": web_state.get("last_error"),
            "last_error_at": web_state.get("last_error_at"),
            "remaining": web_remaining,
            "min_score": config.WEBSITE_MIN_SCORE,
            "country": config.SERPER_COUNTRY,
        },
        "ai": {"waiting": ai_waiting, "for_all": config.AI_FOR_ALL, "model": config.OPENAI_MODEL,
               "last_error": ai.STATE.get("last_error"), "last_error_at": ai.STATE.get("last_error_at")},
        "emails": {
            "enabled": bool(config.HUNTER_API_KEY),
            "vars_seen": config.HUNTER_VARS_SEEN,
            "mode": em_state["mode"],
            "auto_paused": bool(em_state.get("auto_paused")),
            "retry_minutes": config.AUTO_RESUME_MINUTES,
            "test_size": em_state["test_size"],
            "test_checked": em_state["test_checked"],
            "credits_used": em_state["credits_used"],
            "last_error": em_state.get("last_error"),
            "last_error_at": em_state.get("last_error_at"),
            "remaining": em_remaining,
            "allow_generic": config.EMAIL_ALLOW_GENERIC,
        },
    }


# ---------------------------------------------------------------------- export
EXPORT_COLUMNS = [
    "seller_id", "status", "seller_name", "business_name", "address", "city", "state", "zip", "phone",
    "email", "top_brand", "buy_box_pct", "ratings_lifetime", "ratings_365d", "rating_pct",
    "storefront_asins", "is_fba", "storefront_url", "products_url", "best_asin", "best_title",
    "best_brand", "best_category", "best_sales_rank", "best_monthly_sold", "best_product_url",
    "hero_keyword", "competitor_1", "competitor_2", "seller_position", "seller_domain",
    "domain_status", "domain_by", "domain_at", "website_status", "website_url", "website_domain",
    "website_score", "website_match_type", "website_matched_on", "website_evidence",
    "email_status", "contact_email", "contact_name", "contact_position", "contact_role", "contact_type",
    "contact_confidence", "contact_verification", "hunter_total",
    "discovered_at", "detailed_at", "processed_at",
]

EXPORT_SCOPES = {
    "enriched": "s.status = 'enriched'",
    "domains": "s.domain_status = 'found'",
    "websites": "s.website_status = 'found'",
    "emails": "s.email_status = 'found'",
    "details": "s.detailed_at IS NOT NULL AND s.status <> 'not_brand'",
    "all": "TRUE",
}


# --------------------------------------------------------------- website finder
class WebsiteControl(BaseModel):
    action: str  # run | pause | test | rescore


@app.post("/api/websites")
def website_control(body: WebsiteControl):
    if not config.SERPER_API_KEY:
        raise HTTPException(400, "Add SERPER_API_KEY in Railway -> Variables first.")
    state = website.get_state()
    if body.action == "run":
        state.update(mode="running", auto_paused=False, last_error=None, last_error_at=None)
    elif body.action == "pause":
        state.update(mode="paused", auto_paused=False)  # paused by a person: stays paused
    elif body.action == "rescore":
        # Re-check already-searched sellers with the current rules, from the saved Serper
        # results (no new credits, except a business-name search a row never needed before).
        # Only what Serper itself wrote is cleared; the team's own answers are kept.
        n = db.execute(
            """UPDATE sellers SET
                 seller_domain = CASE WHEN domain_by = 'Serper (auto)' THEN NULL ELSE seller_domain END,
                 domain_status = CASE WHEN domain_by = 'Serper (auto)' THEN NULL ELSE domain_status END,
                 domain_at     = CASE WHEN domain_by = 'Serper (auto)' THEN NULL ELSE domain_at END,
                 domain_by     = CASE WHEN domain_by = 'Serper (auto)' THEN NULL ELSE domain_by END,
                 website_status = NULL, website_url = NULL, website_domain = NULL, website_score = NULL,
                 website_match_type = NULL, website_matched_on = NULL, website_evidence = NULL,
                 website_checked_at = NULL, website_attempts = 0
               WHERE website_status IS NOT NULL"""
        )
        if state["mode"] in ("paused", "test_done"):
            state["mode"] = "running"
        state.update(last_error=None, last_error_at=None)
        db.set_state("websites", state)
        return {"ok": True, "mode": state["mode"], "reset": n}
    elif body.action == "test":
        state.update(mode="test", test_checked=0, last_error=None, last_error_at=None)
    else:
        raise HTTPException(400, "action must be run, pause, test or rescore")
    db.set_state("websites", state)
    return {"ok": True, "mode": state["mode"]}


# ----------------------------------------------------------------- email finder
@app.post("/api/emails")
def email_control(body: WebsiteControl):
    if not config.HUNTER_API_KEY:
        raise HTTPException(400, "Add HUNTER_API_KEY in Railway -> Variables first.")
    state = emails.get_state()
    if body.action == "run":
        state.update(mode="running", auto_paused=False, last_error=None, last_error_at=None)
    elif body.action == "pause":
        state.update(mode="paused", auto_paused=False)  # paused by a person: stays paused
    elif body.action == "test":
        state.update(mode="test", test_checked=0, last_error=None, last_error_at=None)
    elif body.action == "rescore":
        # Re-pick from saved Hunter results (no credits), e.g. after changing EMAIL_ALLOW_GENERIC.
        n = db.execute("UPDATE sellers SET email_status = NULL WHERE email_status IN ('found', 'none')")
        if state["mode"] in ("paused", "test_done"):
            state["mode"] = "running"
        db.set_state("emails", state)
        return {"ok": True, "mode": state["mode"], "reset": n}
    else:
        raise HTTPException(400, "action must be run, pause, test or rescore")
    db.set_state("emails", state)
    return {"ok": True, "mode": state["mode"]}


# ------------------------------------------------------------- seller filters
# Shared by the Sellers table and the CSV export, so an export matches what's on screen.
SORTS = {"discovered": "s.discovered_at", "enriched": "s.processed_at", "name": "s.seller_name",
         "ratings": "s.ratings_365d", "sold": "s.best_monthly_sold", "email_date": "s.email_checked_at",
         "seller_id": "s.seller_id"}
STAGES = ("discovered", "detailed", "enriching", "enriched", "no_products", "failed", "not_brand", "not_found")


def seller_where(q=None, stage=None, website=None, email=None, profile=None, funnel=None,
                 discovered_from=None, discovered_to=None, enriched_from=None, enriched_to=None,
                 exclude_empty=False):
    where, args = ["TRUE"], []
    if q and q.strip():
        like = f"%{q.strip()}%"
        where.append("""(s.seller_name ILIKE %s OR s.business_name ILIKE %s OR s.top_brand ILIKE %s
                         OR s.seller_domain ILIKE %s OR s.contact_email ILIKE %s OR s.seller_id ILIKE %s
                         OR s.hero_keyword ILIKE %s)""")
        args += [like] * 7
    if stage:
        stages = [x for x in stage.split(",") if x in STAGES]
        if stages:
            where.append("s.status = ANY(%s)")
            args.append(stages)
    if website == "yes":
        where.append("s.seller_domain IS NOT NULL AND s.domain_status = 'found'")
    elif website == "no":
        where.append("(s.seller_domain IS NULL OR s.domain_status IS DISTINCT FROM 'found')")
    elif website == "no_match":
        where.append("s.website_status = 'no_match' AND s.seller_domain IS NULL")
    elif website == "not_searched":
        where.append("s.website_status IS NULL AND s.seller_domain IS NULL")
    if email == "found":
        where.append("s.email_status = 'found'")
    elif email == "decision_maker":
        where.append("s.email_status = 'found' AND s.contact_role = 'CEO / founder / owner'")
    elif email == "inbox":
        where.append("s.email_status = 'found' AND s.contact_role IS DISTINCT FROM 'CEO / founder / owner'")
    elif email == "none":
        where.append("s.email_status IN ('none', 'no_website', 'error')")
    elif email == "not_checked":
        where.append("s.email_status IS NULL")
    if profile:
        where.append("s.source_profile_id = %s")
        args.append(int(profile))
    if funnel == "in":
        where.append("s.in_funnel")
    elif funnel == "out":
        where.append("NOT s.in_funnel")
    for col, value, op in (("discovered_at", discovered_from, ">="), ("discovered_at", discovered_to, "<"),
                           ("processed_at", enriched_from, ">="), ("processed_at", enriched_to, "<")):
        if value:
            day = dt.date.fromisoformat(value)
            if op == "<":
                day += dt.timedelta(days=1)  # "to" includes that whole day
            where.append(f"s.{col} {op} %s")
            args.append(day)
    if exclude_empty:
        where.append("s.detailed_at IS NOT NULL")  # leave out sellers with only an ID so far
    return " AND ".join(where), args


def _filter_args(request):
    p = request.query_params
    try:
        return seller_where(
            q=p.get("q"), stage=p.get("stage"), website=p.get("website"), email=p.get("email"),
            profile=p.get("profile") or None, funnel=p.get("funnel"),
            discovered_from=p.get("discovered_from"), discovered_to=p.get("discovered_to"),
            enriched_from=p.get("enriched_from"), enriched_to=p.get("enriched_to"),
            exclude_empty=p.get("exclude_empty") in ("1", "true", "on"),
        )
    except ValueError as exc:
        raise HTTPException(400, f"Invalid filter: {exc}")


def _order(request, default="discovered", default_dir="asc"):
    sort = SORTS.get(request.query_params.get("sort") or default, SORTS[default])
    direction = "DESC" if (request.query_params.get("dir") or default_dir).lower() == "desc" else "ASC"
    # seller_id breaks ties, so the order is always the same and ranges never overlap or skip.
    return f"{sort} {direction} NULLS LAST, s.seller_id ASC"


@app.get("/api/sellers")
def list_sellers(request: Request, page: int = 1, per_page: int = 50):
    where, args = _filter_args(request)
    per_page = max(10, min(per_page, 500))
    page = max(1, page)
    total = db.query_one(f"SELECT count(*) AS n FROM sellers s WHERE {where}", args)["n"]
    rows = db.query(
        f"""SELECT s.seller_id, s.seller_name, s.top_brand, s.business_name, s.status, s.in_funnel,
                   s.seller_domain, s.domain_by, s.website_status, s.email_status, s.contact_email, s.contact_name,
                   s.contact_position, s.contact_role, s.hero_keyword, s.competitor_1, s.competitor_2,
                   s.best_title, s.best_product_url, s.best_monthly_sold, s.ratings_365d, s.buy_box_pct,
                   s.city, s.state, s.phone, s.storefront_url, s.discovered_at, s.processed_at,
                   p.name AS source_profile
            FROM sellers s LEFT JOIN search_profiles p ON p.id = s.source_profile_id
            WHERE {where} ORDER BY {_order(request, 'discovered', 'desc')}
            LIMIT %s OFFSET %s""",
        args + [per_page, (page - 1) * per_page],
    )
    return {"total": total, "page": page, "per_page": per_page, "pages": max(1, -(-total // per_page)), "rows": rows}


# ---------------------------------------------------------------------- export
EXTRA_COLUMNS = ["source_profile", "in_funnel", "ai_status", "website_checked_at", "email_checked_at"]
EXTRA_SQL = {"source_profile": "p.name AS source_profile"}


def _export_columns(columns):
    if not columns:
        return list(EXPORT_COLUMNS)
    allowed = set(EXPORT_COLUMNS) | set(EXTRA_COLUMNS)
    cols = [c for c in columns.split(",") if c in allowed]
    if not cols:
        raise HTTPException(400, "Pick at least one column")
    return cols


def _range(start, end):
    start = max(1, start or 1)
    if end is not None and end < start:
        raise HTTPException(400, "The range end must be after the start")
    return start - 1, (None if end is None else end - start + 1)


@app.get("/api/export/count")
def export_count(request: Request, start: int = 1, end: int | None = None):
    where, args = _filter_args(request)
    total = db.query_one(f"SELECT count(*) AS n FROM sellers s WHERE {where}", args)["n"]
    offset, limit = _range(start, end)
    n = max(0, total - offset)
    if limit is not None:
        n = min(n, limit)
    return {"matching": total, "exporting": n}


@app.get("/export.csv")
def export_csv(request: Request, scope: str | None = None, columns: str | None = None,
               start: int = 1, end: int | None = None):
    if scope and len(request.query_params) == 1:
        # The original quick-download buttons: same columns and order as always.
        where = EXPORT_SCOPES.get(scope)
        if not where:
            raise HTTPException(400, f"scope must be one of {', '.join(EXPORT_SCOPES)}")
        cols, args, offset, limit = list(EXPORT_COLUMNS), [], 0, None
        order = "s.processed_at DESC NULLS LAST, s.detailed_at DESC NULLS LAST, s.seller_id"
        name = scope
    else:
        where, args = _filter_args(request)
        if scope in EXPORT_SCOPES:
            where += " AND " + EXPORT_SCOPES[scope]
        cols = _export_columns(columns)
        order = _order(request)
        offset, limit = _range(start, end)
        name = f"filtered-{start}-{end or 'end'}"
    select = ", ".join(EXTRA_SQL.get(c, f"s.{c}") for c in cols)
    sql = (f"SELECT {select} FROM sellers s LEFT JOIN search_profiles p ON p.id = s.source_profile_id "
           f"WHERE {where} ORDER BY {order} OFFSET %s" + (" LIMIT %s" if limit is not None else ""))
    params = args + [offset] + ([limit] if limit is not None else [])

    def rows():
        buf = io.StringIO()
        csv.writer(buf).writerow(cols)
        yield buf.getvalue()
        with db.pool().connection() as conn, conn.transaction():
            with conn.cursor(name="export") as cur:  # server-side cursor: streams rows, no timeouts
                cur.execute(sql, params)
                while True:
                    batch = cur.fetchmany(2000)
                    if not batch:
                        break
                    buf = io.StringIO()
                    writer = csv.writer(buf)
                    for r in batch:
                        writer.writerow(["" if r[c] is None else r[c] for c in cols])
                    yield buf.getvalue()

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    return StreamingResponse(
        rows(), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="sellers-{name}-{stamp}.csv"'},
    )


@app.get("/api/export/columns")
def export_columns():
    return {"default": EXPORT_COLUMNS, "extra": EXTRA_COLUMNS}


# ----------------------------------------------------------------- search profiles
class Profile(BaseModel):
    name: str
    notes: str | None = None
    filters: dict = {}
    rating_field: str = "ratingCount365"
    rating_min: int = 0
    rating_max: int = 100
    enabled: bool = True
    send_to_funnel: bool = True
    interval_days: int = 7


RESERVED_KEYS = {"perPage", "page", "sort"}


def _check_profile(p):
    name = (p.name or "").strip()
    if not name or len(name) > 80:
        raise HTTPException(400, "Give the profile a name (up to 80 characters)")
    if p.rating_field not in discovery.RATING_FIELDS:
        raise HTTPException(400, f"Ratings field must be one of {', '.join(discovery.RATING_FIELDS)}")
    if not (0 <= p.rating_min <= p.rating_max <= 1_000_000):
        raise HTTPException(400, "Ratings: the minimum must be 0 or more and not above the maximum")
    if not (1 <= p.interval_days <= 365):
        raise HTTPException(400, "Repeat every 1 to 365 days")
    filters = {}
    for k, v in (p.filters or {}).items():
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{1,60}", str(k)):
            raise HTTPException(400, f"Invalid Keepa filter name: {k!r}")
        if k in RESERVED_KEYS or k.startswith(("ratingCount365_", "ratingCountLifetime_")):
            raise HTTPException(400, f"{k} is set by the profile itself; remove it from the filters")
        if v is None or v == "":
            continue
        filters[k] = v
    bb_lo, bb_hi = filters.get("buyBoxNewOwnershipRate_gte"), filters.get("buyBoxNewOwnershipRate_lte")
    if bb_lo is not None and bb_hi is not None and int(bb_lo) > int(bb_hi):
        raise HTTPException(400, "Buy Box: the minimum can't be above the maximum")
    json.dumps(filters)
    return name, filters


@app.get("/api/profiles")
def list_profiles():
    def load():
        counts = {r["source_profile_id"]: r for r in db.query(
            """SELECT source_profile_id, count(*) AS sellers,
                      count(*) FILTER (WHERE detailed_at IS NOT NULL) AS detailed,
                      count(*) FILTER (WHERE status = 'enriched') AS enriched,
                      count(*) FILTER (WHERE seller_domain IS NOT NULL AND domain_status = 'found') AS websites,
                      count(*) FILTER (WHERE email_status = 'found') AS emails
               FROM sellers GROUP BY source_profile_id""")}
        return {str(k): v for k, v in counts.items()}
    counts = cached("profile_counts", 60, load)
    rows = db.query("""SELECT *, last_finished_at + make_interval(days => interval_days) AS next_run_at
                       FROM search_profiles ORDER BY id""")
    run = db.query_one("SELECT * FROM search_runs WHERE status = 'running' ORDER BY id LIMIT 1")
    out = []
    for r in rows:
        c = counts.get(str(r["id"]), {})
        r = dict(r, sellers=c.get("sellers", 0), detailed=c.get("detailed", 0), enriched=c.get("enriched", 0),
                 websites=c.get("websites", 0), emails=c.get("emails", 0))
        if run and run["profile_id"] == r["id"]:
            r["running"] = {"found": run["found"], "new": run["new"], "queries": run["queries"],
                            "groups_left": len((run["state"] or {}).get("buckets") or []),
                            "started_at": run["started_at"]}
        out.append(r)
    total = db.query_one("SELECT count(*) AS n FROM sellers")["n"]
    return {"profiles": out, "unique_sellers": total, "rating_fields": discovery.RATING_FIELDS}


@app.post("/api/profiles")
def create_profile(p: Profile):
    name, filters = _check_profile(p)
    try:
        row = db.query_one(
            """INSERT INTO search_profiles (name, notes, filters, rating_field, rating_min, rating_max, enabled,
                                            send_to_funnel, interval_days, run_requested)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (name, p.notes, db.jsonb(filters), p.rating_field, p.rating_min, p.rating_max, p.enabled,
             p.send_to_funnel, p.interval_days, p.enabled),
        )
    except Exception as exc:
        if "unique" in str(exc).lower():
            raise HTTPException(400, f"A profile called {name!r} already exists")
        raise
    _CACHE.pop("stats", None)
    return {"ok": True, "id": row["id"]}


@app.put("/api/profiles/{pid}")
def update_profile(pid: int, p: Profile):
    name, filters = _check_profile(p)
    old = db.query_one("SELECT * FROM search_profiles WHERE id = %s", (pid,))
    if not old:
        raise HTTPException(404, "Profile not found")
    search_changed = (old["filters"] != filters or old["rating_field"] != p.rating_field
                      or old["rating_min"] != p.rating_min or old["rating_max"] != p.rating_max)
    if search_changed:
        # Stop a run with the old filters; the new filters run next.
        db.execute("""UPDATE search_runs SET status = 'cancelled', finished_at = now(),
                      error = 'filters changed' WHERE profile_id = %s AND status = 'running'""", (pid,))
    try:
        db.execute(
            """UPDATE search_profiles SET name = %s, notes = %s, filters = %s, rating_field = %s, rating_min = %s,
                      rating_max = %s, enabled = %s, send_to_funnel = %s, interval_days = %s, updated_at = now(),
                      run_requested = run_requested OR (%s AND %s),
                      consecutive_zero = CASE WHEN %s OR (%s AND NOT enabled) THEN 0 ELSE consecutive_zero END,
                      status = CASE WHEN %s OR (%s AND NOT enabled) THEN 'idle' ELSE status END
               WHERE id = %s""",
            (name, p.notes, db.jsonb(filters), p.rating_field, p.rating_min, p.rating_max, p.enabled,
             p.send_to_funnel, p.interval_days, search_changed, p.enabled,
             search_changed, p.enabled, search_changed, p.enabled, pid),
        )
    except Exception as exc:
        if "unique" in str(exc).lower():
            raise HTTPException(400, f"A profile called {name!r} already exists")
        raise
    if p.send_to_funnel and not old["send_to_funnel"]:
        db.execute("UPDATE sellers SET in_funnel = true WHERE source_profile_id = %s AND NOT in_funnel", (pid,))
    _CACHE.pop("stats", None)
    return {"ok": True}


@app.post("/api/profiles/{pid}/run")
def run_profile(pid: int):
    if not db.execute("UPDATE search_profiles SET run_requested = true, updated_at = now() WHERE id = %s", (pid,)):
        raise HTTPException(404, "Profile not found")
    return {"ok": True}


@app.delete("/api/profiles/{pid}")
def delete_profile(pid: int):
    n = db.query_one("SELECT count(*) AS n FROM sellers WHERE source_profile_id = %s", (pid,))["n"]
    if n:
        raise HTTPException(400, f"This profile found {n:,} sellers, so it can't be deleted. "
                                 "Switch it off instead; its sellers are kept either way.")
    db.execute("UPDATE search_runs SET status = 'cancelled', finished_at = now() WHERE profile_id = %s AND status = 'running'", (pid,))
    db.execute("DELETE FROM search_profiles WHERE id = %s", (pid,))
    return {"ok": True}


@app.get("/api/runs")
def list_runs(limit: int = 30):
    rows = db.query(
        """SELECT r.id, r.profile_id, p.name AS profile, r.status, r.started_at, r.finished_at, r.found, r.new,
                  r.tokens, r.queries, r.error
           FROM search_runs r LEFT JOIN search_profiles p ON p.id = r.profile_id
           ORDER BY r.id DESC LIMIT %s""", (max(1, min(limit, 200)),))
    return {"runs": rows}


# ------------------------------------------------------------ analytics & usage
@app.get("/api/analytics")
def analytics():
    def load():
        series = {}
        for key, col, cond in (("discovered", "discovered_at", "TRUE"), ("details", "detailed_at", "TRUE"),
                               ("enriched", "processed_at", "status = 'enriched'"),
                               ("websites", "website_checked_at", "website_status = 'found'"),
                               ("emails", "email_checked_at", "email_status = 'found'"),
                               ("keywords", "ai_at", "ai_status = 'done'")):
            rows = db.query(f"""SELECT to_char(date_trunc('day', {col}), 'YYYY-MM-DD') AS day, count(*) AS n
                                FROM sellers WHERE {col} >= current_date - 29 AND {cond} GROUP BY 1""")
            series[key] = {r["day"]: r["n"] for r in rows}
        days = [(dt.date.today() - dt.timedelta(days=i)).isoformat() for i in range(29, -1, -1)]
        r = db.query_one(
            """SELECT count(*) FILTER (WHERE status = 'enriched') AS enriched,
                      count(*) FILTER (WHERE status IN ('enriched', 'no_products', 'failed')) AS processed,
                      count(*) FILTER (WHERE status = 'enriched' AND website_status IS NOT NULL) AS web_checked,
                      count(*) FILTER (WHERE status = 'enriched' AND seller_domain IS NOT NULL
                                       AND domain_status = 'found') AS with_site,
                      count(*) FILTER (WHERE status = 'enriched' AND email_status IS NOT NULL) AS email_checked,
                      count(*) FILTER (WHERE status = 'enriched' AND email_status = 'found') AS emails,
                      count(*) FILTER (WHERE status = 'enriched' AND email_status = 'found'
                                       AND contact_role = 'CEO / founder / owner') AS decision_makers,
                      count(*) FILTER (WHERE status = 'enriched' AND email_status = 'found'
                                       AND hero_keyword IS NOT NULL) AS keywords
               FROM sellers""")

        def pct(a, b):
            return round(100 * a / b, 1) if b else None
        rates = [
            {"label": "Keepa enrichment found products", "pct": pct(r["enriched"], r["processed"]),
             "of": r["processed"]},
            {"label": "Website found (of enriched leads checked)", "pct": pct(r["with_site"], r["web_checked"]),
             "of": r["web_checked"]},
            {"label": "Email found (of leads checked by Hunter)", "pct": pct(r["emails"], r["email_checked"]),
             "of": r["email_checked"]},
            {"label": "Email is a decision maker", "pct": pct(r["decision_makers"], r["emails"]), "of": r["emails"]},
            {"label": "Keyword + competitors done (of leads with email)", "pct": pct(r["keywords"], r["emails"]),
             "of": r["emails"]},
        ]
        return {"days": days, "series": {k: [v.get(d, 0) for d in days] for k, v in series.items()}, "rates": rates}
    return cached("analytics", 300, load)


@app.get("/api/usage")
def api_usage():
    usage.flush()
    data = usage.summary()
    hb = db.get_state("heartbeat") or {}
    bal = db.get_state("balances") or {}
    data["keepa"]["balance"] = {"tokens_left": hb.get("tokens_left"), "refill_per_min": hb.get("refill_rate"),
                                "lanes": hb.get("lanes")}
    data["hunter"]["balance"] = bal.get("hunter")
    data["serper"]["balance"] = None
    data["openai"]["balance"] = None
    return data


# ----------------------------------------------------------------- settings
@app.get("/api/settings")
def get_settings():
    return {"settings": settings.describe()}


@app.post("/api/settings")
def save_settings(changes: dict):
    try:
        settings.update(changes)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc))
    _CACHE.clear()
    return {"ok": True, "settings": settings.describe()}
