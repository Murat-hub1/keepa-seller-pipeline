"""Find one email per seller website with the Hunter.io Domain Search API.

For each domain the seller's website is on (found by Serper or entered by the team):
1. Domain Search without filters (up to 10 emails, ~1 credit).
2. Only when Hunter knows more than 10 emails for the domain and none of the first 10
   is a decision maker: one more search filtered to executives.
3. Pick one email: a decision maker (CEO, founder, owner, president, managing
   director, principal) > a generic inbox (info@, sales@, ...). Nobody else is picked.
   Within a tier, Hunter-verified "valid" beats the rest, then higher confidence.
   Emails Hunter marks invalid are never picked.

Each domain is searched once (cached in hunter_cache), so sellers sharing a website,
re-runs and re-checks cost nothing.
"""

import datetime as dt
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from app import config, db, usage

log = logging.getLogger("emails")

HUNTER_URL = "https://api.hunter.io/v2/domain-search"

TOP_ROLES = re.compile(
    r"\b(ceo|chief executive|founder|co ?founder|owner|co ?owner|(?<!vice )(?<!vp )president|managing director|"
    r"principal|proprietor|managing partner|managing member)\b")
GOOD_GENERIC = ("info", "hello", "contact", "sales", "hi", "team", "office", "admin", "inquiries",
                "enquiries", "business", "wholesale", "partners", "partnerships", "marketing", "support")
BAD_GENERIC = ("noreply", "no-reply", "donotreply", "do-not-reply", "abuse", "postmaster", "privacy",
               "legal", "dmca", "unsubscribe", "bounce", "jobs", "careers", "hr", "billing", "accounting")


class HunterStop(Exception):
    """Invalid key or monthly quota used up: pause instead of failing every domain."""


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def tier(e):
    """Lower is better. None = never pick."""
    status = ((e.get("verification") or {}).get("status") or "").lower()
    if status == "invalid":
        return None
    local = (e.get("value") or "").split("@")[0].lower()
    if any(local.startswith(b) for b in BAD_GENERIC):
        return None
    pos = _norm(e.get("position"))
    seniority = (e.get("seniority") or "").lower()
    if e.get("type") != "generic":
        if TOP_ROLES.search(pos):
            return 0
        return None  # only decision makers; other executives and staff are not wanted
    if not config.EMAIL_ALLOW_GENERIC:
        return None
    return 4 if local in GOOD_GENERIC or any(local.startswith(g) for g in GOOD_GENERIC) else 5


def pick_email(emails):
    ranked = []
    for e in emails:
        t = tier(e)
        if t is None or not e.get("value"):
            continue
        status = ((e.get("verification") or {}).get("status") or "").lower()
        ranked.append((t, 0 if status == "valid" else 1, -(e.get("confidence") or 0), e["value"], e))
    if not ranked:
        return None
    ranked.sort(key=lambda x: x[:4])
    best = ranked[0]
    return dict(best[4], tier=best[0])


TIER_LABELS = {0: "CEO / founder / owner", 4: "general inbox", 5: "other inbox"}


class Hunter:
    def __init__(self, key, concurrency=5, per_second=10, session=None, sleep=time.sleep):
        self.key = key
        self.concurrency = concurrency
        self.per_second = per_second
        self.session = session or requests.Session()
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next = 0.0
        self.calls = 0          # requests that returned at least one email (what Hunter bills)

    def _throttle(self):
        with self._lock:
            now = time.monotonic()
            wait = self._next - now
            self._next = max(now, self._next) + 1.0 / max(self.per_second, 0.1)
        if wait > 0:
            self._sleep(wait)

    def domain_search(self, domain=None, company=None, **filters):
        params = {"limit": 10, "api_key": self.key}
        if domain:
            params["domain"] = domain
        else:
            params["company"] = company  # Hunter finds the company's website from its name
        params.update({k: v for k, v in filters.items() if v})
        delay = 2
        for attempt in range(6):
            self._throttle()
            try:
                resp = self.session.get(HUNTER_URL, params=params, timeout=30)
            except requests.RequestException as exc:
                err = type(exc).__name__
            else:
                text = resp.text[:400]
                if resp.status_code == 200:
                    body = resp.json()
                    data = body.get("data") or {}
                    emails = data.get("emails") or []
                    if emails:
                        with self._lock:
                            self.calls += 1
                    usage.record("hunter", 1 if emails else 0)
                    return {
                        "emails": [
                            {k: e.get(k) for k in ("value", "type", "confidence", "first_name", "last_name",
                                                   "position", "seniority", "department", "verification")}
                            for e in emails
                        ],
                        "total": (body.get("meta") or {}).get("results", len(emails)),
                        "organization": data.get("organization"),
                        "domain": data.get("domain"),
                    }
                low = text.lower()
                if resp.status_code == 401:
                    raise HunterStop("Hunter rejected the API key (HTTP 401). Check HUNTER_API_KEY in Railway.")
                rate_limited = "rate limit" in low or "spread your requests" in low
                out_of_searches = any(w in low for w in ("billing period", "searches per", "usage", "quota",
                                                         "credits", "upgrade", "included in your plan"))
                if rate_limited and not out_of_searches:
                    # Too fast (Hunter: 15/s and 500/min): every thread backs off, then retries.
                    with self._lock:
                        self._next = max(self._next, time.monotonic() + 15)
                    err = f"rate limit (HTTP {resp.status_code})"
                    log.warning("Hunter rate limit reached; slowing down")
                    if attempt == 5:
                        raise RuntimeError(f"Hunter failed after retries ({err})")
                    self._sleep(max(delay, 15))
                    delay = min(delay * 2, 60)
                    continue
                if resp.status_code in (402, 403, 429) and out_of_searches:
                    raise HunterStop(f"Hunter says the plan's searches are used up ({text})")
                if resp.status_code in (402, 403):
                    raise HunterStop(f"Hunter refused the request (HTTP {resp.status_code}): {text}")
                if resp.status_code not in (429, 500, 502, 503, 504):
                    # e.g. 400 invalid domain: an answer for this domain, not worth retrying
                    return {"emails": [], "total": 0, "organization": None, "domain": None,
                            "error": f"HTTP {resp.status_code}: {text}"}
                err = f"HTTP {resp.status_code}"
            if attempt == 5:
                raise RuntimeError(f"Hunter failed after retries ({err})")
            self._sleep(delay)
            delay = min(delay * 2, 60)

    def lookup(self, domain=None, company=None):
        """Up to two searches per domain (or company name); returns combined results."""
        first = self.domain_search(domain=domain, company=company)
        found_domain = domain or first.get("domain")
        emails = list(first["emails"])
        best = pick_email(emails)
        if found_domain and first.get("total", 0) > len(emails) and (best is None or best["tier"] > 0):
            more = self.domain_search(domain=found_domain, seniority="executive")
            seen = {e["value"] for e in emails}
            emails += [e for e in more["emails"] if e["value"] not in seen]
        return {"emails": emails, "total": first.get("total", 0), "organization": first.get("organization"),
                "domain": found_domain, "error": first.get("error")}


# ------------------------------------------------------------------ runner
DEFAULT_STATE = {"mode": "running", "test_size": config.EMAIL_TEST_SIZE, "test_checked": 0, "credits_used": 0,
                 "last_error": None, "last_error_at": None}


def auto_resume_due(state):
    """True when the API paused the run (no credits / key error) long enough ago to retry."""
    if not state.get("auto_paused") or not state.get("last_error_at"):
        return False
    since = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(state["last_error_at"])
    return since >= dt.timedelta(minutes=config.AUTO_RESUME_MINUTES)


def get_state():
    state = dict(DEFAULT_STATE)
    state.update(db.get_state("emails") or {})
    return state


def eligible_sql():
    # A seller needs a website; if the website changes later, the email is looked up again.
    # Only fully enriched sellers (the "Total leads processed" set), not every seller with a website.
    return ("status = 'enriched' AND domain_status = 'found' AND seller_domain IS NOT NULL "
            "AND (email_status IS NULL OR contact_domain IS DISTINCT FROM seller_domain)")


def company_eligible_sql():
    # Enriched leads that Serper could not find a verified website for (and the team hasn't
    # marked "not found"): Hunter searches the company name instead.
    return ("status = 'enriched' AND email_status IS NULL AND domain_status IS NULL "
            "AND website_status IN ('no_match', 'error', 'no_name')")


def waiting_sql():
    if not config.EMAIL_COMPANY_SEARCH:
        return f"({eligible_sql()})"
    return f"(({eligible_sql()}) OR ({company_eligible_sql()}))"


def company_names(row):
    from app.website import clean_key
    from app.worker import is_generic
    brand = row.get("top_brand") if row.get("top_brand") and not is_generic(row["top_brand"]) else row.get("seller_name")
    names, seen = [], set()
    for n in (brand, row.get("business_name"), row.get("seller_name")):
        n = (n or "").strip()
        if n and clean_key(n) and clean_key(n) not in seen:
            seen.add(clean_key(n))
            names.append(n)
    return names


def verify_domain(domain, names):
    """Accept Hunter's website only if it passes the website finder's name check (85+)."""
    from app.website import domain_match, is_blocked, name_variants, split_domain, tokens
    if not domain:
        return False
    reg, label, _ = split_domain(domain)
    for n in names:
        base, _ = domain_match(name_variants(n), tokens(n), label)
        if base >= 85 and not is_blocked(reg, label, exact=(base == 100)):
            return True
    return False


class EmailFinder:
    def __init__(self, hunter):
        self.hunter = hunter
        self.stop_event = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=max(1, hunter.concurrency), thread_name_prefix="hunter")

    def fetch(self, domains, companies=False):
        """Look up each domain (or company name) once; cached in hunter_cache."""
        from app.website import clean_key
        if companies:
            keys = {f"company:{clean_key(n)}": n for n in domains if n and clean_key(n)}
        else:
            keys = {d: d for d in domains if d}
        if not keys:
            return {}, None
        rows = db.query("SELECT domain, results FROM hunter_cache WHERE domain = ANY(%s)", (list(keys),))
        found = {r["domain"]: r["results"] for r in rows}
        missing = [k for k in keys if k not in found]
        futures = {k: self.pool.submit(self.hunter.lookup, **({"company": keys[k]} if companies else {"domain": k}))
                   for k in missing}
        stop = None
        for d, fut in futures.items():
            try:
                res = fut.result()
            except HunterStop as exc:
                stop = exc
                continue
            except Exception as exc:  # this domain only; retried on the next pass
                log.warning("Hunter lookup failed for %s: %s", d, exc)
                continue
            found[d] = res
            db.execute(
                """INSERT INTO hunter_cache (domain, results, fetched_at) VALUES (%s, %s, now())
                   ON CONFLICT (domain) DO UPDATE SET results = EXCLUDED.results, fetched_at = now()""",
                (d, db.jsonb(res)),
            )
        return found, stop

    def process(self, rows):
        results, stop = self.fetch(r["seller_domain"] for r in rows)
        outcome = {}
        for r in rows:
            domain = r["seller_domain"]
            res = results.get(domain)
            if res is None and stop:
                continue  # Hunter stopped (key/quota): leave it for later, no attempt counted
            if res is None:
                db.execute(
                    """UPDATE sellers SET email_attempts = email_attempts + 1,
                         email_status = CASE WHEN email_attempts + 1 >= 3 THEN 'error' ELSE email_status END,
                         contact_domain = CASE WHEN email_attempts + 1 >= 3 THEN seller_domain ELSE contact_domain END
                       WHERE seller_id = %s""",
                    (r["seller_id"],),
                )
                outcome[r["seller_id"]] = "error"
                continue
            outcome[r["seller_id"]] = self.save(r["seller_id"], res, domain)
        if stop:
            stop.outcome = outcome
            raise stop
        return outcome

    def save(self, seller_id, res, domain):
        best = pick_email(res.get("emails") or [])
        status = "found" if best else "none"
        name = " ".join(x for x in ((best or {}).get("first_name"), (best or {}).get("last_name")) if x) or None
        db.execute(
                """UPDATE sellers SET email_status = %(status)s, contact_email = %(email)s, contact_name = %(name)s,
                     contact_position = %(position)s, contact_seniority = %(seniority)s, contact_type = %(type)s,
                     contact_confidence = %(confidence)s, contact_verification = %(verification)s,
                     contact_role = %(role)s, contact_domain = %(domain)s, hunter_total = %(total)s,
                     email_checked_at = now(), email_attempts = 0
                   WHERE seller_id = %(sid)s""",
                {
                    "status": status,
                    "email": (best or {}).get("value"),
                    "name": name,
                    "position": (best or {}).get("position"),
                    "seniority": (best or {}).get("seniority"),
                    "type": (best or {}).get("type"),
                    "confidence": (best or {}).get("confidence"),
                    "verification": ((best or {}).get("verification") or {}).get("status"),
                    "role": TIER_LABELS.get((best or {}).get("tier")),
                    "domain": domain,
                    "total": res.get("total"),
                    "sid": seller_id,
                },
            )
        return status

    def process_companies(self, rows):
        """Leads without a website: Hunter finds it from the brand name, then the business name."""
        rows = [dict(r, _names=company_names(r)) for r in rows]
        outcome, stop = {}, None
        pending = {r["seller_id"]: r for r in rows if r["_names"]}
        for r in rows:
            if not r["_names"]:
                outcome[r["seller_id"]] = self.no_website(r["seller_id"])
        step = 0
        while pending and not stop and step < 3:
            names = {sid: r["_names"][step] for sid, r in pending.items() if len(r["_names"]) > step}
            results, stop = self.fetch(names.values(), companies=True)
            from app.website import clean_key
            for sid, name in names.items():
                r = pending[sid]
                res = results.get(f"company:{clean_key(name)}")
                if res is None:
                    continue  # stopped or failed: retried later
                if verify_domain(res.get("domain"), r["_names"]):
                    domain = res["domain"].lower()
                    db.execute(
                        """UPDATE sellers SET seller_domain = %s, domain_status = 'found', domain_by = 'Hunter (auto)',
                                  domain_at = now()
                           WHERE seller_id = %s AND domain_status IS NULL""",
                        (domain, sid),
                    )
                    outcome[sid] = self.save(sid, res, domain)
                    del pending[sid]
            # names with no more candidates and no match: no website
            for sid in [s for s, r in pending.items() if len(r["_names"]) <= step + 1 and s in names]:
                if f"company:{clean_key(names[sid])}" in results:
                    outcome[sid] = self.no_website(sid)
                    del pending[sid]
            step += 1
        if stop:
            stop.outcome = outcome
            raise stop
        return outcome

    def no_website(self, seller_id):
        db.execute("""UPDATE sellers SET email_status = 'no_website', email_checked_at = now(), contact_domain = NULL
                       WHERE seller_id = %s""", (seller_id,))
        return "no_website"

    def run_forever(self):
        log.info("Email finder started")
        while not self.stop_event.is_set():
            try:
                state = get_state()
                if state["mode"] == "paused" and auto_resume_due(state):
                    # Paused by the API itself (no credits): try again, so buying credits is enough.
                    log.info("Retrying after an automatic pause: %s", state.get("last_error"))
                    state.update(mode="running")
                    db.set_state("emails", state)
                if state["mode"] in ("paused", "test_done"):
                    self.stop_event.wait(10)
                    continue
                limit = config.EMAIL_BATCH
                if state["mode"] == "test":
                    limit = min(limit, state["test_size"] - state["test_checked"])
                    if limit <= 0:
                        state["mode"] = "test_done"
                        db.set_state("emails", state)
                        continue
                rows = db.query(
                    f"""SELECT seller_id, seller_domain FROM sellers WHERE {eligible_sql()}
                        ORDER BY EXISTS (SELECT 1 FROM hunter_cache h WHERE h.domain = seller_domain) DESC,
                                 (website_status = 'found') DESC,
                                 ratings_365d DESC NULLS LAST, domain_at
                        LIMIT %s""",
                    (limit,),
                )
                by_company = False
                if not rows and config.EMAIL_COMPANY_SEARCH:
                    rows = db.query(
                        f"""SELECT seller_id, seller_name, top_brand, business_name FROM sellers
                            WHERE {company_eligible_sql()}
                            ORDER BY ratings_365d DESC NULLS LAST, processed_at
                            LIMIT %s""",
                        (limit,),
                    )
                    by_company = True
                if not rows:
                    self.stop_event.wait(60)
                    continue
                before = self.hunter.calls
                try:
                    out = self.process_companies(rows) if by_company else self.process(rows)
                except HunterStop as exc:
                    state = get_state()
                    state.update(mode="paused", auto_paused=True, last_error=str(exc),
                                 last_error_at=dt.datetime.now(dt.timezone.utc).isoformat())
                    state["credits_used"] += self.hunter.calls - before
                    db.set_state("emails", state)
                    log.error("Email finder paused: %s", exc)
                    continue
                state = get_state()
                state["credits_used"] += self.hunter.calls - before
                if state["mode"] == "test":
                    state["test_checked"] += len(rows)
                    if state["test_checked"] >= state["test_size"]:
                        state["mode"] = "test_done"
                db.set_state("emails", state)
                log.info("Emails: %s sellers, %s found, %s Hunter searches", len(rows),
                         sum(1 for v in out.values() if v == "found"), self.hunter.calls - before)
            except Exception as exc:
                log.exception("Email finder step failed")
                try:
                    state = get_state()
                    state.update(last_error=str(exc)[:500], last_error_at=dt.datetime.now(dt.timezone.utc).isoformat())
                    db.set_state("emails", state)
                except Exception:
                    pass
                self.stop_event.wait(30)
