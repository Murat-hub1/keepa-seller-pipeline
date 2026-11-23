"""Entry point: starts the web page and the 24/7 worker in one process."""

import logging
import threading

import uvicorn

from app import config, db, discovery, migrate, settings, usage
from app.ai import AIFinder
from app.hero import HeroKeyword
from app.keepa import Keepa
from app.emails import EmailFinder, Hunter
from app.website import Serper, WebsiteFinder
from app.web import STARTUP_ERRORS, app
from app.worker import Worker

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")


def start_worker():
    missing = [n for n in ("KEEPA_API_KEY", "OPENAI_API_KEY", "DATABASE_URL") if not getattr(config, n)]
    if missing:
        msg = f"Missing Railway variable(s): {', '.join(missing)}. Add them in Railway -> Variables."
        log.error(msg)
        STARTUP_ERRORS.append(msg)
        return
    problem = db.check_connection()
    if problem:
        msg = f"Can't connect to the database (DATABASE_URL): {problem}"
        log.error(msg)
        STARTUP_ERRORS.append(msg)
        return
    if config.OLD_DATABASE_URL:
        problem = db.check_connection(config.OLD_DATABASE_URL)
        if problem:
            msg = f"Can't connect to the old database (OLD_DATABASE_URL): {problem}"
            log.error(msg)
            STARTUP_ERRORS.append(msg)
            return
    try:
        db.init_schema()
    except Exception as exc:
        msg = f"Can't set up the database: {exc}"
        log.error(msg)
        STARTUP_ERRORS.append(msg)
        return
    try:
        if migrate.needed():
            migrate.run()
    except Exception as exc:
        migrate.STATUS.update(state="failed", error=str(exc))
        msg = f"Moving data to the new database failed (nothing was deleted; it retries on the next deploy): {exc}"
        log.exception(msg)
        STARTUP_ERRORS.append(msg)
        return
    settings.apply()
    discovery.ensure_profiles()
    stop = threading.Event()
    threading.Thread(target=settings.loop, args=(stop,), daemon=True, name="settings").start()
    threading.Thread(target=usage.loop, args=(stop,), daemon=True, name="usage").start()
    keepa = Keepa(config.KEEPA_API_KEY, domain=config.KEEPA_DOMAIN)
    worker = Worker(keepa, HeroKeyword(config.OPENAI_API_KEY))
    threading.Thread(target=worker.run_forever, daemon=True, name="worker").start()

    if config.SERPER_API_KEY:
        serper = Serper(config.SERPER_API_KEY, country=config.SERPER_COUNTRY,
                        concurrency=config.SERPER_CONCURRENCY, per_second=config.SERPER_PER_SECOND)
        finder = WebsiteFinder(serper)
        threading.Thread(target=finder.run_forever, daemon=True, name="websites").start()
    else:
        log.warning("SERPER_API_KEY not set: website finder is off")

    if config.HUNTER_API_KEY:
        hunter = Hunter(config.HUNTER_API_KEY, concurrency=config.HUNTER_CONCURRENCY,
                        per_second=config.HUNTER_PER_SECOND)
        threading.Thread(target=EmailFinder(hunter).run_forever, daemon=True, name="emails").start()
    else:
        log.warning("HUNTER_API_KEY not set: email finder is off")

    # Step 5: hero keyword + competitors with ChatGPT, after the email is found.
    threading.Thread(target=AIFinder(HeroKeyword(config.OPENAI_API_KEY)).run_forever,
                     daemon=True, name="ai").start()


if __name__ == "__main__":
    # Start the worker in the background so the web page is up immediately.
    threading.Thread(target=start_worker, daemon=True, name="startup").start()
    log.info("Web page on port %s", config.WEB_PORT)
    uvicorn.run(app, host="0.0.0.0", port=config.WEB_PORT, log_level="warning")
