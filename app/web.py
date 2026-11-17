"""Web page: Dashboard + Domain Finder tabs, and the small API behind them."""

import csv
import datetime as dt
import io
import re
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

from app import config, db
from app import ai, emails, migrate, website

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="Lead Pipeline", docs_url=None, redoc_url=None, openapi_url=None)

STARTUP_ERRORS = []

DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")

SELLER_CARD_FIELDS = """seller_id, status, seller_name, business_name, address, city, state, zip,
    phone, email, top_brand, buy_box_pct, ratings_lifetime, ratings_365d, rating_pct,
    storefront_asins, is_fba, storefront_url, products_url, best_asin, best_title, best_brand,
    best_product_url, hero_keyword, competitor_1, competitor_2, seller_domain, domain_status,
    domain_by, domain_at, website_status, website_domain, website_score, website_match_type,
    website_matched_on, website_evidence, email_status, contact_email, contact_name, contact_position,
    contact_role, contact_verification, contact_confidence"""


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/domains.html")
def old_domains():
    return RedirectResponse("/#domains")


@app.get("/health")
def health():
    return {"ok": True}


# ------------------------------------------------------------------ dashboard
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
        totals = db.query_one(
            """SELECT
                 count(*)                                                       AS found,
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
        discovery = db.get_state("discovery") or {}
        recent = db.query(
            """SELECT seller_id, seller_name, hero_keyword, competitor_1, competitor_2, processed_at
               FROM sellers WHERE status = 'enriched' ORDER BY processed_at DESC LIMIT 10"""
        )
        db_ok = True
    except Exception as exc:
        return JSONResponse({
            "health": "red",
            "problems": problems + [f"Can't reach the database: {exc}"],
            "warnings": [],
        })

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
    disc = {
        "status": discovery.get("status"),
        "groups_left": len(discovery.get("buckets") or []),
        "found": discovery.get("found"),
        "new": discovery.get("new"),
        "started_at": discovery.get("started_at"),
        "finished_at": discovery.get("finished_at"),
        "capped": discovery.get("capped"),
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
        "ai": {"waiting": ai_waiting, "for_all": config.AI_FOR_ALL, "model": config.OPENAI_MODEL},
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


# -------------------------------------------------------------- domain finder
class SaveDomain(BaseModel):
    seller_id: str
    name: str
    domain: str | None = None
    not_found: bool = False


class SkipSeller(BaseModel):
    seller_id: str
    name: str


def clean_name(name):
    name = (name or "").strip()[:60]
    if not name:
        raise HTTPException(400, "Enter your name first.")
    return name


def clean_domain(raw):
    d = (raw or "").strip().lower()
    d = re.sub(r"^[a-z][a-z0-9+.-]*://", "", d)
    d = d.split("/")[0].split("?")[0].split("#")[0].split("@")[-1].split(":")[0]
    d = d.strip(".")
    if d.startswith("www."):
        d = d[4:]
    if not DOMAIN_RE.match(d):
        raise HTTPException(400, f"\"{raw}\" isn't a valid domain, e.g. brand.com")
    if re.search(r"(^|\.)amazon\.[a-z.]+$", d) or d in ("amzn.to", "a.co"):
        raise HTTPException(400, "That's an Amazon link, not the seller's own website.")
    return d


def counters(name):
    row = db.query_one(
        """SELECT
             count(*) FILTER (WHERE domain_by = %s AND domain_at >= date_trunc('day', now())) AS you_today,
             count(*) FILTER (WHERE domain_at >= date_trunc('day', now()))                  AS team_today,
             count(*) FILTER (WHERE domain_status = 'found')                                AS found,
             count(*) FILTER (WHERE domain_status = 'not_found')                            AS not_found,
             count(*) FILTER (WHERE domain_status IS NULL AND detailed_at IS NOT NULL
                              AND status NOT IN ('not_found', 'not_brand'))                                    AS remaining
           FROM sellers""",
        (name,),
    )
    return row


@app.get("/api/next")
def next_seller(name: str):
    name = clean_name(name)
    minutes = config.DOMAIN_RESERVE_MINUTES
    with db.pool().connection() as conn:
        with conn.transaction():
            row = conn.execute(
                f"""SELECT {SELLER_CARD_FIELDS} FROM sellers
                    WHERE reserved_by = %s AND reserved_until > now() AND domain_status IS NULL
                    ORDER BY reserved_until DESC LIMIT 1""",
                (name,),
            ).fetchone()
            if not row:
                row = conn.execute(
                    f"""UPDATE sellers SET reserved_by = %s, reserved_until = now() + make_interval(mins => %s)
                        WHERE seller_id = (
                          SELECT seller_id FROM sellers
                          WHERE domain_status IS NULL AND detailed_at IS NOT NULL AND status NOT IN ('not_found', 'not_brand')
                            AND (reserved_until IS NULL OR reserved_until < now())
                          ORDER BY (website_status IS NOT NULL) DESC, (status = 'enriched') DESC, domain_skips, ratings_365d DESC NULLS LAST, detailed_at
                          LIMIT 1 FOR UPDATE SKIP LOCKED)
                        RETURNING {SELLER_CARD_FIELDS}""",
                    (name, minutes),
                ).fetchone()
    return {"seller": row, "counters": counters(name)}


@app.get("/api/seller/{seller_id}")
def get_seller(seller_id: str):
    row = db.query_one(f"SELECT {SELLER_CARD_FIELDS} FROM sellers WHERE seller_id = %s", (seller_id,))
    if not row:
        raise HTTPException(404, "Seller not found")
    return {"seller": row}


@app.post("/api/domain")
def save_domain(body: SaveDomain):
    name = clean_name(body.name)
    if body.not_found:
        domain, status = None, "not_found"
    else:
        domain, status = clean_domain(body.domain), "found"
    n = db.execute(
        """UPDATE sellers SET seller_domain = %s, domain_status = %s, domain_by = %s, domain_at = now(),
                  reserved_by = NULL, reserved_until = NULL, updated_at = now()
           WHERE seller_id = %s""",
        (domain, status, name, body.seller_id),
    )
    if not n:
        raise HTTPException(404, "Seller not found")
    return {"ok": True, "seller_id": body.seller_id, "domain": domain, "status": status,
            "counters": counters(name)}


@app.post("/api/skip")
def skip_seller(body: SkipSeller):
    name = clean_name(body.name)
    db.execute(
        """UPDATE sellers SET reserved_by = NULL, reserved_until = NULL, domain_skips = domain_skips + 1
           WHERE seller_id = %s AND domain_status IS NULL""",
        (body.seller_id,),
    )
    return {"ok": True, "counters": counters(name)}


@app.post("/api/release")
def release(body: SkipSeller):
    db.execute(
        """UPDATE sellers SET reserved_by = NULL, reserved_until = NULL
           WHERE seller_id = %s AND reserved_by = %s""",
        (body.seller_id, clean_name(body.name)),
    )
    return {"ok": True}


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
    "enriched": "status = 'enriched'",
    "domains": "domain_status = 'found'",
    "websites": "website_status = 'found'",
    "emails": "email_status = 'found'",
    "details": "detailed_at IS NOT NULL AND status <> 'not_brand'",
    "all": "TRUE",
}


@app.get("/export.csv")
def export_csv(scope: str = "enriched"):
    where = EXPORT_SCOPES.get(scope)
    if not where:
        raise HTTPException(400, f"scope must be one of {', '.join(EXPORT_SCOPES)}")

    def rows():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(EXPORT_COLUMNS)
        yield buf.getvalue()
        with db.pool().connection() as conn, conn.transaction():
            with conn.cursor(name="export") as cur:  # server-side cursor: streams rows
                cur.execute(
                    f"SELECT {', '.join(EXPORT_COLUMNS)} FROM sellers WHERE {where} "
                    "ORDER BY processed_at DESC NULLS LAST, detailed_at DESC NULLS LAST"
                )
                while True:
                    batch = cur.fetchmany(2000)
                    if not batch:
                        break
                    buf = io.StringIO()
                    writer = csv.writer(buf)
                    for r in batch:
                        writer.writerow(["" if r[c] is None else r[c] for c in EXPORT_COLUMNS])
                    yield buf.getvalue()

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    return StreamingResponse(
        rows(), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="sellers-{scope}-{stamp}.csv"'},
    )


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
