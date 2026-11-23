"""API usage per day for Keepa, Serper, Hunter and OpenAI, plus remaining balances.

Each API client calls record(); counts are kept in memory and added to the api_usage
table every 30 seconds (one row per day per API). Balances: Keepa's token balance comes
from the worker heartbeat; Hunter's remaining searches from its free /account endpoint;
Serper and OpenAI don't report a balance, so only our own usage is shown for them.
"""

import datetime as dt
import logging
import threading

import requests

from app import config, db

log = logging.getLogger("usage")

APIS = ("keepa", "serper", "hunter", "openai")
UNITS = {"keepa": "tokens", "serper": "credits", "hunter": "searches", "openai": "AI tokens"}

_lock = threading.Lock()
_pending = {}   # (day, api) -> [calls, units, ok, errors]


def record(api, units=0, ok=True):
    day = dt.datetime.now(dt.timezone.utc).date()
    with _lock:
        row = _pending.setdefault((day, api), [0, 0, 0, 0])
        row[0] += 1
        row[1] += int(units or 0)
        row[2 if ok else 3] += 1


def flush():
    with _lock:
        items = list(_pending.items())
        _pending.clear()
    for (day, api), (calls, units, ok, errors) in items:
        try:
            db.execute(
                """INSERT INTO api_usage (day, api, calls, units, ok, errors) VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (day, api) DO UPDATE SET calls = api_usage.calls + EXCLUDED.calls,
                     units = api_usage.units + EXCLUDED.units, ok = api_usage.ok + EXCLUDED.ok,
                     errors = api_usage.errors + EXCLUDED.errors""",
                (day, api, calls, units, ok, errors),
            )
        except Exception as exc:  # put it back; try again next time
            log.warning("Couldn't save API usage: %s", exc)
            with _lock:
                row = _pending.setdefault((day, api), [0, 0, 0, 0])
                for i, v in enumerate((calls, units, ok, errors)):
                    row[i] += v


def hunter_balance():
    if not config.HUNTER_API_KEY:
        return None
    try:
        resp = requests.get("https://api.hunter.io/v2/account", params={"api_key": config.HUNTER_API_KEY}, timeout=20)
        data = (resp.json() or {}).get("data") or {}
        searches = (data.get("requests") or {}).get("searches") or {}
        return {"used": searches.get("used"), "available": searches.get("available"),
                "plan": data.get("plan_name"), "reset_date": data.get("reset_date")}
    except Exception as exc:
        log.warning("Couldn't read the Hunter balance: %s", type(exc).__name__)
        return None


def loop(stop_event):
    n = 0
    while not stop_event.is_set():
        flush()
        if n % 20 == 0:  # every 10 minutes
            bal = hunter_balance()
            if bal:
                db.set_state("balances", {"hunter": bal, "at": dt.datetime.now(dt.timezone.utc).isoformat()})
        n += 1
        stop_event.wait(30)


def summary():
    """Usage today, last 7 and 30 days per API, plus the last 30 days for charts."""
    rows = db.query("""SELECT day, api, calls, units, ok, errors FROM api_usage
                       WHERE day >= current_date - 29 ORDER BY day""")
    today = dt.datetime.now(dt.timezone.utc).date()
    out = {}
    for api in APIS:
        r = [x for x in rows if x["api"] == api]

        def total(days, key, r=r):
            return sum(x[key] for x in r if (today - x["day"]).days < days)
        out[api] = {
            "unit": UNITS[api],
            "today": total(1, "units"), "week": total(7, "units"), "month": total(30, "units"),
            "calls_today": total(1, "calls"), "errors_today": total(1, "errors"),
            "ok_week": total(7, "ok"), "calls_week": total(7, "calls"),
            "daily": [{"day": x["day"].isoformat(), "units": x["units"], "calls": x["calls"]} for x in r],
        }
    return out
