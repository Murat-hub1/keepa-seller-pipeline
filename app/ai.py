"""Step 5 of the funnel: hero keyword + 2 competitor brands, written by ChatGPT.

Runs last, after Keepa enrichment (best product), Serper (website) and Hunter (email):
on enriched leads whose email was found (AI_FOR_ALL=true: every enriched lead).
Leads that already have a keyword from the earlier Keepa-search method are left as they are.
"""

import datetime as dt
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from app import config, db
from app.hero import AIStop

log = logging.getLogger("ai")

STATE = {"last_error": None, "last_error_at": None, "paused_until": None}


def eligible_sql():
    base = "status = 'enriched' AND ai_status IS NULL AND hero_keyword IS NULL AND best_title IS NOT NULL"
    if config.AI_FOR_ALL:
        return base
    return base + " AND email_status = 'found'"


class AIFinder:
    def __init__(self, hero):
        self.hero = hero
        self.stop_event = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=max(1, config.AI_CONCURRENCY), thread_name_prefix="ai")

    def one(self, row):
        brand = row.get("best_brand") or row.get("top_brand") or row.get("seller_name")
        keyword, c1, c2 = self.hero.keyword_and_competitors(row["best_title"], brand, row.get("best_category"))
        db.execute(
            """UPDATE sellers SET hero_keyword = %s, competitor_1 = %s, competitor_2 = %s,
                      ai_status = 'done', ai_at = now(), ai_attempts = 0
               WHERE seller_id = %s""",
            (keyword, c1, c2, row["seller_id"]),
        )
        return keyword

    def process(self, rows):
        futures = {r["seller_id"]: (r, self.pool.submit(self.one, r)) for r in rows}
        done, stop = 0, None
        for sid, (r, fut) in futures.items():
            try:
                fut.result()
                done += 1
            except AIStop as exc:
                stop = exc
            except Exception as exc:
                log.warning("ChatGPT step failed for %s: %s", sid, exc)
                db.execute(
                    """UPDATE sellers SET ai_attempts = ai_attempts + 1,
                         ai_status = CASE WHEN ai_attempts + 1 >= 3 THEN 'error' ELSE NULL END
                       WHERE seller_id = %s""",
                    (sid,),
                )
                STATE.update(last_error=str(exc)[:300], last_error_at=_now())
        if stop:
            raise stop
        return done

    def run_forever(self):
        log.info("Keyword + competitor step (ChatGPT) started")
        while not self.stop_event.is_set():
            try:
                rows = db.query(
                    f"""SELECT seller_id, seller_name, top_brand, best_brand, best_title, best_category
                        FROM sellers WHERE {eligible_sql()}
                        ORDER BY email_checked_at DESC NULLS LAST, processed_at DESC
                        LIMIT %s""",
                    (config.AI_BATCH,),
                )
                if not rows:
                    self.stop_event.wait(30)
                    continue
                n = self.process(rows)
                log.info("ChatGPT: keywords + competitors for %s leads", n)
            except AIStop as exc:
                # No credit / bad key: retry later, so topping up OpenAI is enough.
                STATE.update(last_error=str(exc), last_error_at=_now())
                log.error("ChatGPT step paused: %s", exc)
                self.stop_event.wait(config.AUTO_RESUME_MINUTES * 60)
            except Exception as exc:
                log.exception("ChatGPT step failed")
                STATE.update(last_error=str(exc)[:300], last_error_at=_now())
                self.stop_event.wait(30)


def _now():
    return dt.datetime.now(dt.timezone.utc).isoformat()
