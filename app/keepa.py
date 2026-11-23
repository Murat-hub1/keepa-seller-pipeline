"""Keepa API client with token pacing.

Before every call we estimate how many tokens are available (from the last
tokensLeft / refillIn / refillRate Keepa sent us) and sleep only until the
call is affordable. Tokens are spent as soon as they refill.
"""

import json
import logging
import math
import threading
import time

import requests

from app import usage

log = logging.getLogger("keepa")

BASE_URL = "https://api.keepa.com"


class KeepaError(Exception):
    def __init__(self, status, message):
        super().__init__(f"Keepa HTTP {status}: {message}")
        self.status = status
        self.message = message


class Keepa:
    def __init__(self, key, domain=1, session=None, sleep=time.sleep, clock=time.time):
        self.key = key
        self.domain = domain
        self.session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self.tokens_left = None
        self.refill_rate = 20
        self.refill_in_ms = 60_000
        self.status_at = 0.0
        self.waiting_for = None   # (tokens, seconds) while sleeping, for the dashboard
        self.stop_event = threading.Event()
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- pacing
    def _update_status(self, data):
        if not isinstance(data, dict):
            return
        with self._lock:
            self._apply_status(data)

    def _apply_status(self, data):
        if "tokensLeft" in data:
            self.tokens_left = data["tokensLeft"]
            self.status_at = self._clock()
        if data.get("refillRate"):
            self.refill_rate = data["refillRate"]
        if "refillIn" in data and data["refillIn"] is not None:
            self.refill_in_ms = data["refillIn"]

    def bucket_max(self):
        # Keepa holds at most 60 minutes of refills.
        return self.refill_rate * 60

    def available(self):
        """Estimated tokens available right now."""
        if self.tokens_left is None:
            return None
        now = self._clock()
        next_refill = self.status_at + self.refill_in_ms / 1000.0
        refills = 0
        if now >= next_refill:
            refills = 1 + int((now - next_refill) // 60)
        return min(self.tokens_left + refills * self.refill_rate, self.bucket_max())

    def seconds_until(self, cost):
        avail = self.available()
        if avail is None or avail >= cost:
            return 0.0
        now = self._clock()
        next_refill = self.status_at + self.refill_in_ms / 1000.0
        while next_refill <= now:
            next_refill += 60
        refills_needed = math.ceil((cost - avail) / max(self.refill_rate, 1))
        return max(0.0, next_refill + (refills_needed - 1) * 60 - now) + 1.0

    def refresh_status(self):
        """Free call that returns the current token balance."""
        data = self._raw("GET", "token", {})
        self._update_status(data)
        return data

    def wait_for(self, cost):
        cost = min(cost, self.bucket_max())
        if self.tokens_left is None:
            self.refresh_status()
        while True:
            with self._lock:
                wait = self.seconds_until(cost)
                if wait <= 0:
                    # Reserve the tokens now so parallel lanes don't all spend the same ones.
                    self.tokens_left -= cost   # refill clock stays as Keepa reported it
                    self.waiting_for = None
                    return
            self.waiting_for = (cost, round(wait))
            log.info("Waiting %ds for %d tokens (have ~%s)", wait, cost, self.available())
            self._sleep(min(wait, 65))
            if self.stop_event.is_set():
                raise KeyboardInterrupt

    # --------------------------------------------------------------- requests
    def _raw(self, method, path, params, body=None):
        params = dict(params)
        params["key"] = self.key
        url = f"{BASE_URL}/{path}"
        last_network_error = None
        for attempt in range(5):
            try:
                if method == "POST":
                    resp = self.session.post(url, params=params, json=body, timeout=90)
                else:
                    resp = self.session.get(url, params=params, timeout=90)
            except requests.RequestException as exc:
                wait = 2 ** (attempt + 1)
                last_network_error = self._redact(f"{type(exc).__name__}: {exc}")[:300]
                log.warning("Keepa network error (%s), retry in %ds", last_network_error, wait)
                self._sleep(wait)
                continue
            try:
                data = resp.json()
            except ValueError:
                data = {"raw": resp.text[:500]}
            self._update_status(data)
            if resp.status_code == 200:
                usage.record("keepa", data.get("tokensConsumed", 0) if isinstance(data, dict) else 0)
                return data
            usage.record("keepa", 0, ok=False)
            if resp.status_code == 429:
                wait = max(self.seconds_until(1), 5)
                log.warning("Keepa 429 (not enough tokens), waiting %ds", wait)
                self._sleep(wait)
                continue
            if resp.status_code >= 500:
                wait = 2 ** (attempt + 2)
                log.warning("Keepa %s, retry in %ds", resp.status_code, wait)
                self._sleep(wait)
                continue
            message = data.get("error") if isinstance(data, dict) else None
            raise KeepaError(resp.status_code, self._redact(json.dumps(message or data))[:500])
        raise KeepaError(0, f"gave up after 5 attempts ({last_network_error or 'server errors'})")

    def _redact(self, text):
        return text.replace(self.key, "***") if self.key else text

    def call(self, method, path, params, body=None, cost=1):
        self.wait_for(cost)
        data = self._raw(method, path, params, body)
        spent = data.get("tokensConsumed", cost) if isinstance(data, dict) else cost
        return data, spent

    # ------------------------------------------------------------- endpoints
    def seller_finder(self, selection, cost=15):
        """Seller Finder. Returns sellerIdList and totalResults."""
        return self.call("POST", "sellerquery", {"domain": self.domain}, body=selection, cost=cost)

    def sellers(self, seller_ids):
        """Seller information, up to 100 IDs, 1 token each."""
        return self.call(
            "GET", "seller", {"domain": self.domain, "seller": ",".join(seller_ids)},
            cost=len(seller_ids),
        )

    def product_finder(self, selection, cost=11):
        return self.call(
            "GET", "query", {"domain": self.domain, "selection": json.dumps(selection)}, cost=cost
        )

    def products(self, asins):
        return self.call(
            "GET", "product", {"domain": self.domain, "asin": ",".join(asins)}, cost=len(asins)
        )

    def search(self, term, cost=10):
        return self.call(
            "GET", "search", {"domain": self.domain, "type": "product", "term": term, "page": 0},
            cost=cost,
        )
