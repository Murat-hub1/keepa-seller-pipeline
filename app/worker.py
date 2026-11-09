"""The 24/7 worker: discovery -> seller details -> enrichment.

All three stages share the Keepa tokens continuously. Each step, the
scheduler picks the stage that is furthest behind its share (70/20/10 by
default) among the stages that currently have work.
"""

import copy
import datetime as dt
import logging
import math
import re
import threading
import time
import traceback

from app import config, db
from app.keepa import KeepaError

log = logging.getLogger("worker")

GENERIC_BRANDS = {"", "generic", "unbranded", "unknown", "na", "n a", "none", "no brand", "nobrand"}
KEEPA_EPOCH_MINUTES = 21_564_000


def keepa_now_minutes():
    return int(time.time() // 60) - KEEPA_EPOCH_MINUTES


def norm_brand(value):
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def is_generic(value):
    return norm_brand(value) in GENERIC_BRANDS


def auto_lanes(refill_rate):
    """One lane per ~20 tokens/min: each enrichment takes a few seconds of API calls,
    so a bigger Keepa plan needs more sellers in flight to use every token."""
    return max(1, min(32, math.ceil((refill_rate or 20) / 20)))


def details_batch(refill_rate):
    if config.DETAILS_BATCH:
        return max(1, min(config.DETAILS_BATCH, 100))
    return max(20, min(100, refill_rate or 20))


def filters_signature():
    """Changes whenever the persona filters change, which restarts discovery."""
    return db.dumps({
        "filters": config.SELLER_FILTERS,
        "field": config.RATING_FIELD,
        "range": [config.RATINGS_365_MIN, config.RATINGS_365_MAX],
        "domain": config.KEEPA_DOMAIN,
    })


def is_brand(s):
    """Persona #3. Keepa has no brand flag: a seller counts as a brand unless every
    brand Keepa lists for it is Generic/unbranded. No brand data -> benefit of the doubt."""
    brands = [b.get("brand") for b in (s.get("sellerBrandStatistics") or []) if b and b.get("brand")]
    if not brands:
        return True
    return any(not is_generic(b) for b in brands)


# ---------------------------------------------------------------- parsing
def parse_address(lines):
    lines = [str(x).strip() for x in (lines or []) if x and str(x).strip()]
    if not lines:
        return None, None, None, None
    if len(lines[-1]) == 2 and lines[-1].isalpha():
        lines = lines[:-1]  # drop country code
    city = state = zip_code = None
    zip_idx = None
    for i in range(len(lines) - 1, -1, -1):
        if re.fullmatch(r"\d{5}(-\d{4})?", lines[i]):
            zip_code, zip_idx = lines[i], i
            break
    if zip_idx is not None:
        if zip_idx >= 1 and re.fullmatch(r"[A-Za-z]{2}", lines[zip_idx - 1]):
            state = lines[zip_idx - 1].upper()
            if zip_idx >= 2:
                city = lines[zip_idx - 2]
        elif zip_idx >= 1:
            city = lines[zip_idx - 1]
    return ", ".join(lines), city, state, zip_code


def _at(values, idx):
    if isinstance(values, list) and len(values) > idx:
        v = values[idx]
        return v if isinstance(v, (int, float)) and v >= 0 else None
    return None


def parse_seller(seller_id, s):
    address, city, state, zip_code = parse_address(s.get("address"))
    brands = [b for b in (s.get("sellerBrandStatistics") or []) if b and b.get("brand")]
    brands.sort(key=lambda b: b.get("productCount") or 0, reverse=True)
    non_generic = [b for b in brands if not is_generic(b["brand"])]
    top_brand = (non_generic or brands or [{}])[0].get("brand")
    storefront = s.get("totalStorefrontAsins")
    return {
        "seller_name": s.get("sellerName"),
        "business_name": s.get("businessName"),
        "address": address,
        "city": city,
        "state": state,
        "zip": zip_code,
        "phone": s.get("phoneNumber"),
        "email": s.get("email"),
        "top_brand": top_brand,
        "buy_box_pct": s.get("buyBoxNewOwnershipRate"),
        "ratings_lifetime": _at(s.get("ratingCount"), 3) if s.get("ratingCount") else s.get("currentRatingCount"),
        "ratings_365d": _at(s.get("ratingCount"), 2),
        "rating_pct": _at(s.get("positiveRating"), 3) if s.get("positiveRating") else s.get("currentRating"),
        "storefront_asins": _at(storefront, 1),
        "is_fba": s.get("hasFBA"),
        "storefront_url": f"https://www.amazon.com/sp?seller={seller_id}",
        "products_url": f"https://www.amazon.com/s?me={seller_id}",
    }


def parse_product(p):
    tree = p.get("categoryTree") or []
    category = " > ".join(c.get("name", "") for c in tree if c and c.get("name")) or None
    rank = None
    csv = p.get("csv") or []
    if len(csv) > 3 and csv[3] and len(csv[3]) >= 2 and csv[3][-1] is not None and csv[3][-1] >= 0:
        rank = csv[3][-1]
    if rank is None:
        ranks = p.get("salesRanks") or {}
        for hist in ranks.values():
            if hist and len(hist) >= 2 and hist[-1] >= 0:
                rank = hist[-1] if rank is None else min(rank, hist[-1])
    return {
        "asin": p.get("asin"),
        "title": p.get("title"),
        "brand": p.get("brand"),
        "category": category,
        "sales_rank": rank,
        "monthly_sold": p.get("monthlySold") if (p.get("monthlySold") or 0) > 0 else None,
    }


def pick_best_product(products, own_brands):
    """Products arrive sorted by sales rank. Prefer the seller's own brand."""
    parsed = [parse_product(p) for p in products if p and p.get("asin")]
    if not parsed:
        return None
    own = {norm_brand(b) for b in own_brands if b and not is_generic(b)}
    for p in parsed:
        if own and norm_brand(p["brand"]) in own:
            return p
    for p in parsed:
        if not is_generic(p["brand"]):
            return p
    return parsed[0]


def find_competitors(results, own_brands, top_n):
    """First 2 other brands in the top N results, and where the seller's brand appears."""
    own = {norm_brand(b) for b in own_brands if b and not is_generic(b)}
    competitors, seen, position = [], set(), None
    for idx, r in enumerate(results[:top_n], start=1):
        b = norm_brand(r.get("brand"))
        if not b or b in GENERIC_BRANDS:
            continue
        if b in own:
            if position is None:
                position = idx
            continue
        if b in seen:
            continue
        seen.add(b)
        if len(competitors) < 2:
            competitors.append(r.get("brand").strip())
    while len(competitors) < 2:
        competitors.append(None)
    return competitors[0], competitors[1], position


# ---------------------------------------------------------------- worker
class Worker:
    STAGES = ("enrichment", "details", "discovery")

    def __init__(self, keepa, hero):
        self.keepa = keepa
        self.hero = hero
        self.stage = "starting"
        self.started_at = dt.datetime.now(dt.timezone.utc)
        self.last_error = None
        self.last_error_at = None
        self.spent = {s: 0.0 for s in self.STAGES}
        self.shares = {
            "enrichment": max(config.SHARE_ENRICHMENT, 0),
            "details": max(config.SHARE_DETAILS, 0),
            "discovery": max(config.SHARE_DISCOVERY, 0),
        }
        self.stop_event = threading.Event()
        self.keepa.stop_event = self.stop_event
        self._lock = threading.Lock()
        self.busy = {}          # lane name -> stage it is running
        self.lanes = 1
        # Discovery and details each run in one lane at a time; enrichment runs in all lanes.
        self.exclusive = {"discovery", "details"}

    # ------------------------------------------------------------ helpers
    def _record_error(self, message):
        self.last_error = message[:1000]
        self.last_error_at = dt.datetime.now(dt.timezone.utc)

    def heartbeat(self):
        waiting = self.keepa.waiting_for
        db.set_state("heartbeat", {
            "at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "stage": self.stage_summary(),
            "lanes": self.lanes,
            "started_at": self.started_at.isoformat(),
            "tokens_left": self.keepa.available(),
            "refill_rate": self.keepa.refill_rate,
            "waiting": {"tokens": waiting[0], "seconds": waiting[1]} if waiting else None,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at.isoformat() if self.last_error_at else None,
            "spent": {k: round(v) for k, v in self.spent.items()},
        })

    def stage_summary(self):
        with self._lock:
            stages = list(self.busy.values())
        if not stages:
            return self.stage
        counts = {s: stages.count(s) for s in dict.fromkeys(stages)}
        return ", ".join(f"{s} x{n}" if n > 1 else s for s, n in counts.items())

    def heartbeat_loop(self):
        while not self.stop_event.is_set():
            try:
                self.heartbeat()
            except Exception as exc:  # never let the heartbeat kill anything
                log.warning("Heartbeat failed: %s", exc)
            self.stop_event.wait(config.HEARTBEAT_SECONDS)

    # ------------------------------------------------------------ scheduling
    def has_work(self):
        work = {}
        work["discovery"] = self.discovery_due()
        row = db.query_one(
            """SELECT count(*) FILTER (WHERE status = 'discovered') AS discovered,
                      count(*) FILTER (WHERE status = 'detailed')   AS detailed
               FROM sellers WHERE status IN ('discovered', 'detailed')"""
        )
        work["details"] = (row["discovered"] or 0) > 0
        work["enrichment"] = (row["detailed"] or 0) > 0
        return work

    def pick_stage(self, work):
        busy = set(self.busy.values())
        active = [s for s in self.STAGES if work.get(s) and self.shares[s] > 0
                  and not (s in self.exclusive and s in busy)]
        if not active:
            return None
        ratios = {s: self.spent[s] / self.shares[s] for s in active}
        floor = min(ratios.values())
        # A stage that had no work must not "catch up" by hogging all tokens later.
        for s in self.STAGES:
            if s not in active and self.shares[s] > 0:
                self.spent[s] = max(self.spent[s], floor * self.shares[s])
        return min(active, key=lambda s: (ratios[s], self.STAGES.index(s)))

    def run_forever(self):
        log.info("Worker started")
        threading.Thread(target=self.heartbeat_loop, daemon=True, name="heartbeat").start()
        try:
            status = self.keepa.refresh_status()
            log.info("Keepa tokens: %s left, refill %s/min", status.get("tokensLeft"), status.get("refillRate"))
        except Exception as exc:
            log.error("Keepa check failed: %s", exc)
            self._record_error(f"Keepa check failed: {exc}")
        # Sellers left half-done by a restart go back in the queue.
        n = db.execute("UPDATE sellers SET status = 'detailed' WHERE status = 'enriching'")
        if n:
            log.info("Re-queued %s sellers that were mid-enrichment", n)
        self.lanes = config.WORKER_THREADS or auto_lanes(self.keepa.refill_rate)
        log.info("Running %s parallel lane(s) for %s Keepa tokens/min", self.lanes, self.keepa.refill_rate)
        threads = [threading.Thread(target=self.lane, args=(f"lane-{i + 1}",), daemon=True, name=f"lane-{i + 1}")
                   for i in range(self.lanes)]
        for t in threads:
            t.start()
            time.sleep(0.2)
        for t in threads:
            t.join()
        log.info("Worker stopped")

    def lane(self, name):
        while not self.stop_event.is_set():
            stage = None
            try:
                work = self.has_work()
                with self._lock:
                    stage = self.pick_stage(work)
                    if stage is not None:
                        self.busy[name] = stage
                if stage is None:
                    self.stage = "idle"
                    self.stop_event.wait(30)
                    continue
                self.stage = stage
                spent = getattr(self, f"step_{stage}")()
                with self._lock:
                    self.spent[stage] += spent or 0
            except KeyboardInterrupt:
                break
            except Exception as exc:
                log.error("Step failed: %s\n%s", exc, traceback.format_exc())
                self._record_error(f"{stage or self.stage}: {exc}")
                self.stop_event.wait(15)
            finally:
                with self._lock:
                    self.busy.pop(name, None)

    # ------------------------------------------------------------ discovery
    def discovery_due(self):
        state = db.get_state("discovery")
        if not state:
            return True
        if state.get("signature") != filters_signature():
            return True  # filters changed: run discovery again now
        if state.get("status") == "running":
            return True
        finished = state.get("finished_at")
        if not finished:
            return True
        finished = dt.datetime.fromisoformat(finished)
        return dt.datetime.now(dt.timezone.utc) - finished > dt.timedelta(days=config.DISCOVERY_INTERVAL_DAYS)

    def new_discovery_state(self, previous=None):
        buckets = [
            {"f": {f"{config.RATING_FIELD}_gte": r, f"{config.RATING_FIELD}_lte": r}, "page": 0, "level": "rating"}
            for r in range(config.RATINGS_365_MIN, config.RATINGS_365_MAX + 1)
        ]
        return {
            "status": "running",
            "signature": filters_signature(),
            "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "finished_at": None,
            "buckets": buckets,
            "found": 0,
            "new": 0,
            "unsupported": (previous or {}).get("unsupported", []),
            "capped": 0,
            "runs": (previous or {}).get("runs", 0),
        }

    def split_bucket(self, bucket, unsupported):
        """Split a group with more than 10,000 sellers into smaller groups."""
        f = bucket["f"]
        level = bucket["level"]
        children = []
        if level == "rating" and "buybox" not in unsupported and config.BUY_BOX_MIN < 100:
            for x in range(config.BUY_BOX_MIN, 101):
                cf = dict(f, buyBoxNewOwnershipRate_gte=x, buyBoxNewOwnershipRate_lte=x)
                children.append({"f": cf, "page": 0, "level": "buybox"})
        elif level in ("rating", "buybox", "tracked") and "tracked" not in unsupported:
            lo = f.get("trackedSince_gte", 0)
            hi = f.get("trackedSince_lte", keepa_now_minutes())
            if hi - lo > 24 * 60:  # don't split below one day
                mid = (lo + hi) // 2
                children.append({"f": dict(f, trackedSince_gte=lo, trackedSince_lte=mid), "page": 0, "level": "tracked"})
                children.append({"f": dict(f, trackedSince_gte=mid + 1, trackedSince_lte=hi), "page": 0, "level": "tracked"})
        for c in children:
            c["parent"] = {"f": f, "level": level}
        return children

    def save_discovered(self, ids, rating_hint):
        if not ids:
            return 0
        with db.pool().connection() as conn:
            cur = conn.execute(
                """INSERT INTO sellers (seller_id, ratings_365d)
                   SELECT unnest(%s::text[]), %s
                   ON CONFLICT (seller_id) DO NOTHING""",
                (ids, rating_hint),
            )
            return cur.rowcount

    def step_discovery(self):
        state = db.get_state("discovery")
        if not state or state.get("status") != "running" or state.get("signature") != filters_signature():
            state = self.new_discovery_state(state)
            log.info("Discovery started")
        if not state["buckets"]:
            state["status"] = "done"
            state["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            state["runs"] = state.get("runs", 0) + 1
            db.set_state("discovery", state)
            log.info("Discovery finished: %s sellers seen, %s new", state["found"], state["new"])
            return 0

        bucket = state["buckets"][0]
        per_page = config.DISCOVERY_PER_PAGE
        selection = dict(config.SELLER_FILTERS)
        selection.update(bucket["f"])
        selection["sort"] = [[config.RATING_FIELD, "desc"]]
        selection["perPage"] = per_page
        selection["page"] = bucket["page"]
        cost = 10 + math.ceil(per_page / 100)

        try:
            data, spent = self.keepa.seller_finder(selection, cost=cost)
        except KeepaError as exc:
            if exc.status == 400 and bucket.get("parent"):
                # Keepa didn't accept a split filter: page through the parent instead.
                kind = bucket["level"]
                log.warning("Keepa rejected the %s split (%s); paging the parent group instead", kind, exc.message)
                state["unsupported"] = sorted(set(state.get("unsupported", [])) | {kind})
                parent = bucket["parent"]
                state["buckets"] = [b for b in state["buckets"] if b.get("parent") != parent]
                state["buckets"].insert(0, {"f": parent["f"], "page": 1, "level": parent["level"], "nosplit": True})
                db.set_state("discovery", state)
                return 10
            raise

        ids = data.get("sellerIdList") or []
        total = data.get("totalResults", len(ids)) or 0
        kind = bucket["level"]
        if bucket.get("parent") and bucket["page"] == 0 and kind not in state.setdefault("verified", []):
            if total >= bucket.get("ptotal", 0) > 0:
                # The split filter made no difference, so Keepa is ignoring it.
                # Stop splitting this way (it would only burn tokens) and page the parent instead.
                log.warning("The %s split had no effect; paging the parent group instead", kind)
                state["unsupported"] = sorted(set(state.get("unsupported", [])) | {kind})
                parent = bucket["parent"]
                state["buckets"] = [b for b in state["buckets"] if b.get("parent") != parent]
                state["buckets"].insert(0, {"f": parent["f"], "page": 1, "level": parent["level"], "nosplit": True})
                db.set_state("discovery", state)
                return spent
            state["verified"].append(kind)
        rating = bucket["f"].get(f"{config.RATING_FIELD}_gte")
        new = self.save_discovered(ids, rating)
        state["found"] += len(ids)
        state["new"] += new
        log.info("Discovery %s page %s: %s IDs (%s new), group total %s",
                 _describe(bucket["f"]), bucket["page"], len(ids), new, total)

        state["buckets"].pop(0)
        if bucket["page"] == 0 and total > config.KEEPA_RESULT_CAP and not bucket.get("nosplit"):
            children = self.split_bucket(bucket, state.get("unsupported", []))
            if len(state["buckets"]) > 5000:
                children = []  # safety valve against runaway splitting
            for c in children:
                c["ptotal"] = total
            if children:
                state["buckets"][0:0] = children
                db.set_state("discovery", state)
                return spent
            state["capped"] = state.get("capped", 0) + (total - config.KEEPA_RESULT_CAP)
            log.warning("Group %s has %s sellers; Keepa caps at %s and it can't be split further",
                        _describe(bucket["f"]), total, config.KEEPA_RESULT_CAP)
        pages = math.ceil(min(total, config.KEEPA_RESULT_CAP) / per_page)
        if bucket["page"] + 1 < pages and ids:
            nxt = dict(bucket, page=bucket["page"] + 1)
            state["buckets"].insert(0, nxt)
        db.set_state("discovery", state)
        return spent

    # ------------------------------------------------------------ details
    def step_details(self):
        rows = db.query(
            """SELECT seller_id FROM sellers WHERE status = 'discovered'
               ORDER BY ratings_365d DESC NULLS LAST, discovered_at
               LIMIT %s""",
            (details_batch(self.keepa.refill_rate),),
        )
        ids = [r["seller_id"] for r in rows]
        if not ids:
            return 0
        data, spent = self.keepa.sellers(ids)
        sellers = data.get("sellers") or {}
        done = missing = not_brand = 0
        for sid in ids:
            s = sellers.get(sid)
            if not s:
                db.execute(
                    "UPDATE sellers SET status = 'not_found', updated_at = now() WHERE seller_id = %s", (sid,)
                )
                missing += 1
                continue
            fields = parse_seller(sid, s)
            status = "detailed"
            if config.REQUIRE_BRAND and not is_brand(s):
                status = "not_brand"  # persona #3: skip, saves ~24 enrichment tokens
                not_brand += 1
            sets = ", ".join(f"{k} = %({k})s" for k in fields)
            fields["seller_id"] = sid
            fields["new_status"] = status
            db.execute(
                f"""UPDATE sellers SET {sets}, status = %(new_status)s, detailed_at = now(), updated_at = now()
                    WHERE seller_id = %(seller_id)s""",
                fields,
            )
            done += 1
        log.info("Details: %s sellers saved (%s not a brand), %s not found (%s tokens)",
                 done, not_brand, missing, spent)
        return spent

    # ------------------------------------------------------------ enrichment
    def next_for_enrichment(self):
        # Claim one seller so parallel lanes never work on the same one.
        return db.query_one(
            """UPDATE sellers SET status = 'enriching', updated_at = now()
               WHERE seller_id = (
                 SELECT seller_id FROM sellers WHERE status = 'detailed'
                 ORDER BY ratings_365d DESC NULLS LAST, ratings_lifetime DESC NULLS LAST, detailed_at
                 LIMIT 1 FOR UPDATE SKIP LOCKED)
               RETURNING *"""
        )

    def step_enrichment(self):
        row = self.next_for_enrichment()
        if not row:
            return 0
        sid = row["seller_id"]
        spent_total = 0
        try:
            result, spent_total = self.enrich(row)
        except KeyboardInterrupt:
            db.execute("UPDATE sellers SET status = 'detailed' WHERE seller_id = %s", (sid,))
            raise
        except Exception as exc:
            spent_total = getattr(exc, "spent", 0)
            attempts = row["attempts"] + 1
            status = "failed" if attempts >= config.MAX_ATTEMPTS else "detailed"
            db.execute(
                """UPDATE sellers SET attempts = %s, last_error = %s, status = %s, updated_at = now(),
                          processed_at = CASE WHEN %s = 'failed' THEN now() ELSE processed_at END
                   WHERE seller_id = %s""",
                (attempts, str(exc)[:1000], status, status, sid),
            )
            log.warning("Enrichment failed for %s (attempt %s): %s", sid, attempts, exc)
            self._record_error(f"enrichment {sid}: {exc}")
            return spent_total
        result["seller_id"] = sid
        sets = ", ".join(f"{k} = %({k})s" for k in result if k != "seller_id")
        db.execute(
            f"""UPDATE sellers SET {sets}, processed_at = now(), updated_at = now(), last_error = NULL
                WHERE seller_id = %(seller_id)s""",
            result,
        )
        log.info("Enriched %s (%s): %s -> %s / %s [%s tokens]", sid, row.get("seller_name"),
                 result.get("hero_keyword"), result.get("competitor_1"), result.get("competitor_2"), spent_total)
        return spent_total

    def enrich(self, row):
        sid = row["seller_id"]
        spent = 0
        try:
            selection = {
                "sellerIds": [sid],
                "current_SALES_gte": 1,
                "sort": [["current_SALES", "asc"]],
                "perPage": 50,
                "page": 0,
            }
            data, s = self.keepa.product_finder(selection)
            spent += s
            asins = [a for a in (data.get("asinList") or []) if a]
            if not asins:
                return {"status": "no_products"}, spent

            data, s = self.keepa.products(asins[: config.BEST_PRODUCT_CANDIDATES])
            spent += s
            products = data.get("products") or []
            order = {a: i for i, a in enumerate(asins)}
            products.sort(key=lambda p: order.get(p.get("asin"), 999))
            own_brands = [row.get("top_brand"), row.get("seller_name")]
            best = pick_best_product(products, own_brands)
            if not best:
                return {"status": "no_products"}, spent

            keyword = self.hero.keyword(best["title"], best["brand"], best["category"])

            cached = db.query_one("SELECT results FROM keyword_cache WHERE keyword = %s", (keyword,))
            if cached:
                results = cached["results"]
            else:
                data, s = self.keepa.search(keyword)
                spent += s
                results = [
                    {"asin": p.get("asin"), "brand": p.get("brand"), "title": (p.get("title") or "")[:200]}
                    for p in (data.get("products") or [])
                    if p
                ][: config.COMPETITOR_RESULTS]
                db.execute(
                    """INSERT INTO keyword_cache (keyword, results, fetched_at) VALUES (%s, %s, now())
                       ON CONFLICT (keyword) DO UPDATE SET results = EXCLUDED.results, fetched_at = now()""",
                    (keyword, db.jsonb(results)),
                )

            c1, c2, position = find_competitors(
                results, own_brands + [best["brand"]], config.COMPETITOR_RESULTS
            )
            return {
                "status": "enriched",
                "best_asin": best["asin"],
                "best_title": best["title"],
                "best_brand": best["brand"],
                "best_category": best["category"],
                "best_sales_rank": best["sales_rank"],
                "best_monthly_sold": best["monthly_sold"],
                "best_product_url": f"https://www.amazon.com/dp/{best['asin']}",
                "hero_keyword": keyword,
                "competitor_1": c1,
                "competitor_2": c2,
                "seller_position": position,
            }, spent
        except Exception as exc:
            exc.spent = spent
            raise


def _describe(f):
    parts = []
    key = f"{config.RATING_FIELD}_gte"
    if key in f:
        parts.append(f"ratings365={f[key]}")
    if "buyBoxNewOwnershipRate_gte" in f and "buyBoxNewOwnershipRate_lte" in f:
        parts.append(f"buybox={f['buyBoxNewOwnershipRate_gte']}")
    if "trackedSince_gte" in f:
        parts.append(f"tracked={f['trackedSince_gte']}-{f['trackedSince_lte']}")
    return "[" + " ".join(parts) + "]"
