"""End-to-end tests against a real Postgres with a fake Keepa and fake OpenAI.

Run:  TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/test pytest -q
"""

import os

import pytest

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", ""))
if not os.environ["DATABASE_URL"]:
    pytest.skip("TEST_DATABASE_URL not set", allow_module_level=True)

from fastapi.testclient import TestClient  # noqa: E402

from app import config, db  # noqa: E402
from app.keepa import Keepa, KeepaError  # noqa: E402
from app.worker import Worker, find_competitors, is_brand, parse_address, parse_seller  # noqa: E402
from app import web  # noqa: E402


class FakeKeepa(Keepa):
    """Simulates Keepa responses and token accounting."""

    def __init__(self, groups, reject_tracked=False):
        self.t = 1_000_000.0
        super().__init__("k", sleep=self._sleep_fake, clock=lambda: self.t)
        self.groups = groups          # function(filters) -> total count
        self.reject_tracked = reject_tracked
        self.calls = []
        self.balance = 1200
        self.slept = 0.0

    def _sleep_fake(self, s):
        self.slept += s
        self.t += s
        self.balance = min(1200, self.balance + 20 * int(s // 60 + 1))

    def _status(self, consumed):
        self.balance -= consumed
        return {"tokensLeft": self.balance, "refillIn": 30_000, "refillRate": 20, "tokensConsumed": consumed}

    def _raw(self, method, path, params, body=None):
        self.calls.append((path, params, body))
        if path == "token":
            return {"tokensLeft": self.balance, "refillIn": 30_000, "refillRate": 20}
        if path == "sellerquery":
            if self.reject_tracked and "trackedSince_gte" in body:
                raise KeepaError(400, "invalid field trackedSince_gte")
            total = self.groups(body)
            start = body["page"] * body["perPage"]
            n = max(0, min(body["perPage"], min(total, 10_000) - start))
            key = "-".join(f"{k}{v}" for k, v in sorted(body.items()) if k.endswith(("_gte", "_lte")))
            ids = [f"S{key}-{start + i}" for i in range(n)]
            return dict(self._status(10 + (n + 99) // 100), sellerIdList=ids, totalResults=total)
        if path == "seller":
            ids = params["seller"].split(",")
            sellers = {
                sid: {
                    "sellerName": f"Shop {sid[-3:]}",
                    "businessName": "Acme LLC",
                    "address": ["1 Main St", "Austin", "TX", "78701", "US"],
                    "phoneNumber": "+1 555 0100",
                    "sellerBrandStatistics": [{"brand": "Generic", "productCount": 9}, {"brand": "AcmeBrand", "productCount": 5}],
                    "buyBoxNewOwnershipRate": 97,
                    "ratingCount": [1, 2, 10, 50],
                    "positiveRating": [100, 100, 98, 97],
                    "totalStorefrontAsins": [123, 14],
                    "hasFBA": True,
                }
                for sid in ids if not sid.endswith("-7")
            }
            return dict(self._status(len(sellers)), sellers=sellers)
        if path == "query":
            return dict(self._status(11), asinList=["B000000001", "B000000002"], totalResults=2)
        if path == "product":
            return dict(self._status(2), products=[
                {"asin": "B000000002", "title": "Other thing", "brand": "Generic", "csv": [None, None, None, [1, 9000]]},
                {"asin": "B000000001", "title": "AcmeBrand Flour Sifter 3 Cup", "brand": "AcmeBrand",
                 "categoryTree": [{"name": "Home & Kitchen"}, {"name": "Sifters"}], "csv": [None, None, None, [1, 5000]],
                 "monthlySold": 700},
            ])
        if path == "search":
            brands = ["Bellemain", "AcmeBrand", "Generic", "Bellemain", "Amazon Basics", "Other"]
            return dict(self._status(10), products=[{"asin": f"X{i}", "brand": b, "title": "t"} for i, b in enumerate(brands)])
        raise AssertionError(path)


class FakeHero:
    def __init__(self):
        self.calls = 0

    def keyword(self, title, brand, category):
        self.calls += 1
        return "flour sifter"


@pytest.fixture(autouse=True)
def clean_db():
    db.init_schema()
    db.execute("TRUNCATE sellers, keyword_cache, pipeline_state")
    yield


def test_parse_address_and_seller():
    assert parse_address(["123 Main Street", "New York", "NY", "10001", "US"]) == (
        "123 Main Street, New York, NY, 10001", "New York", "NY", "10001")
    s = parse_seller("A1", {"sellerBrandStatistics": [{"brand": "generic", "productCount": 3}, {"brand": "Zed", "productCount": 1}],
                            "ratingCount": [0, 0, 4, 40]})
    assert s["top_brand"] == "Zed" and s["ratings_365d"] == 4 and s["ratings_lifetime"] == 40


def test_competitors():
    results = [{"brand": "Mine"}, {"brand": "Generic"}, {"brand": "Cutter"}, {"brand": "cutter"}, {"brand": "Off!"}]
    assert find_competitors(results, ["mine"], 20) == ("Cutter", "Off!", 1)


def test_discovery_splits_big_groups(monkeypatch):
    monkeypatch.setattr(config, "RATINGS_365_MAX", 2)

    def groups(sel):
        r = sel["ratingCount365_gte"]
        if r == 0:
            if "trackedSince_gte" in sel:
                return 6000
            if sel.get("buyBoxNewOwnershipRate_lte") == 100:
                return 12000
            if "buyBoxNewOwnershipRate_lte" in sel:
                return 300
            return 15300
        return 700 if r == 1 else 0

    k = FakeKeepa(groups)
    w = Worker(k, FakeHero())
    for _ in range(500):
        if not w.discovery_due():
            break
        w.step_discovery()
    state = db.get_state("discovery")
    assert state["status"] == "done"
    n = db.query_one("SELECT count(*) AS n FROM sellers")["n"]
    # rating 0: buybox 90..99 = 10*300, buybox 100 split by tracked into 2 x 6000; plus first-page IDs from parent groups
    assert n >= 10 * 300 + 2 * 6000 + 700
    assert state["capped"] == 0


def test_discovery_falls_back_when_split_rejected(monkeypatch):
    monkeypatch.setattr(config, "RATINGS_365_MAX", 0)
    monkeypatch.setattr(config, "BUY_BOX_MIN", 100)  # no buybox split possible -> tracked split

    k = FakeKeepa(lambda sel: 12000, reject_tracked=True)
    w = Worker(k, FakeHero())
    for _ in range(100):
        if not w.discovery_due():
            break
        w.step_discovery()
    state = db.get_state("discovery")
    assert state["status"] == "done"
    assert "tracked" in state["unsupported"]
    assert db.query_one("SELECT count(*) AS n FROM sellers")["n"] == 10_000


def test_details_and_enrichment_and_scheduler(monkeypatch):
    monkeypatch.setattr(config, "RATINGS_365_MAX", 0)
    k = FakeKeepa(lambda sel: 45)
    hero = FakeHero()
    w = Worker(k, hero)
    from app.worker import filters_signature
    db.set_state("discovery", {"status": "done", "finished_at": "2999-01-01T00:00:00+00:00", "buckets": [],
                               "signature": filters_signature()})
    w.save_discovered([f"A{i}" for i in range(10)] + ["Z-7"], 3)

    for _ in range(40):
        work = w.has_work()
        stage = w.pick_stage(work)
        if stage is None:
            break
        w.spent[stage] += getattr(w, f"step_{stage}")() or 0

    rows = {r["status"]: r["n"] for r in db.query("SELECT status, count(*) AS n FROM sellers GROUP BY status")}
    assert rows == {"enriched": 10, "not_found": 1}
    r = db.query_one("SELECT * FROM sellers WHERE seller_id = 'A0'")
    assert r["city"] == "Austin" and r["state"] == "TX" and r["top_brand"] == "AcmeBrand"
    assert r["best_asin"] == "B000000001" and r["best_monthly_sold"] == 700 and r["best_sales_rank"] == 5000
    # Step 2 is Keepa products only: keyword + competitors come later from ChatGPT (step 5)
    assert (r["hero_keyword"], r["competitor_1"], r["competitor_2"]) == (None, None, None)
    assert not [c for c in k.calls if c[0] == "search"] and hero.calls == 0


def test_enrichment_failure_retries_then_fails(monkeypatch):
    k = FakeKeepa(lambda sel: 0)

    def broken(selection, cost=11):
        raise RuntimeError("Keepa HTTP 500")
    k.product_finder = broken
    w = Worker(k, FakeHero())
    w.save_discovered(["B1"], 1)
    w.step_details()
    for _ in range(config.MAX_ATTEMPTS):
        w.step_enrichment()
    r = db.query_one("SELECT status, attempts, processed_at FROM sellers WHERE seller_id='B1'")
    assert r["status"] == "failed" and r["attempts"] == config.MAX_ATTEMPTS and r["processed_at"]


def test_pacing_waits_for_refill():
    k = FakeKeepa(lambda sel: 0)
    k.balance = 5
    k.refresh_status()
    k.wait_for(50)
    assert 120 <= k.slept <= 200  # 3 refills of 20 needed; first in 30s


def test_web_endpoints():
    k = FakeKeepa(lambda sel: 0)
    w = Worker(k, FakeHero())
    w.save_discovered(["C1", "C2", "C3"], 5)
    w.step_details()
    w.step_enrichment()
    w.heartbeat()
    client = TestClient(web.app)

    s = client.get("/api/stats").json()
    assert s["health"] == "green", s
    assert s["totals"]["enriched"] == 1 and s["processed_total"] == 1 and len(s["daily"]) == 15

    a = client.get("/api/next", params={"name": "Ali"}).json()
    b = client.get("/api/next", params={"name": "Bea"}).json()
    assert a["seller"]["seller_id"] != b["seller"]["seller_id"]
    assert a["seller"]["status"] == "enriched"  # enriched sellers first
    again = client.get("/api/next", params={"name": "Ali"}).json()
    assert again["seller"]["seller_id"] == a["seller"]["seller_id"]  # keeps own reservation

    bad = client.post("/api/domain", json={"seller_id": a["seller"]["seller_id"], "name": "Ali", "domain": "amazon.com/shops/x"})
    assert bad.status_code == 400
    ok = client.post("/api/domain", json={"seller_id": a["seller"]["seller_id"], "name": "Ali",
                                          "domain": "https://www.Example.com/shop?x=1"}).json()
    assert ok["domain"] == "example.com" and ok["counters"]["you_today"] == 1
    nf = client.post("/api/domain", json={"seller_id": b["seller"]["seller_id"], "name": "Bea", "not_found": True}).json()
    assert nf["status"] == "not_found"
    c = client.get("/api/next", params={"name": "Ali"}).json()
    client.post("/api/skip", json={"seller_id": c["seller"]["seller_id"], "name": "Ali"})
    assert client.get("/api/next", params={"name": "Ali"}).json()["seller"]["seller_id"] == c["seller"]["seller_id"]

    csv_text = client.get("/export.csv", params={"scope": "domains"}).text
    assert "example.com" in csv_text and csv_text.count("\n") == 2
    assert client.get("/").status_code == 200
    assert client.get("/health").json() == {"ok": True}


def test_discovery_stops_when_split_filter_is_ignored(monkeypatch):
    monkeypatch.setattr(config, "RATINGS_365_MAX", 0)
    monkeypatch.setattr(config, "BUY_BOX_MIN", 100)
    k = FakeKeepa(lambda sel: 12000)  # accepts trackedSince but ignores it
    w = Worker(k, FakeHero())
    for _ in range(100):
        if not w.discovery_due():
            break
        w.step_discovery()
    state = db.get_state("discovery")
    assert state["status"] == "done" and "tracked" in state["unsupported"]
    assert len([c for c in k.calls if c[0] == "sellerquery"]) <= 22  # 20 pages + 1 probe + finish


def test_brand_check_and_filter_change_restarts_discovery(monkeypatch):
    assert is_brand({"sellerBrandStatistics": [{"brand": "Generic"}, {"brand": "Zed"}]})
    assert not is_brand({"sellerBrandStatistics": [{"brand": "Generic"}, {"brand": "unbranded"}]})
    assert is_brand({})  # no brand data: keep

    monkeypatch.setattr(config, "RATINGS_365_MAX", 0)
    k = FakeKeepa(lambda sel: 3)
    w = Worker(k, FakeHero())
    w.step_discovery(); w.step_discovery()
    assert not w.discovery_due()
    body = [c for c in k.calls if c[0] == "sellerquery"][0][2]
    assert body["ratingCount365_lte"] == 0 and body["sort"] == [["ratingCount365", "desc"]]
    monkeypatch.setitem(config.SELLER_FILTERS, "buyBoxNewOwnershipRate_gte", 85)
    assert w.discovery_due()  # persona changed -> discovery runs again right away


def test_parallel_lanes_process_each_seller_once(monkeypatch):
    import threading
    import time as _time
    from app.worker import filters_signature

    monkeypatch.setattr(config, "WORKER_THREADS", 4)
    k = FakeKeepa(lambda sel: 0)
    k._lock_balance = threading.Lock()
    hero = FakeHero()
    w = Worker(k, hero)
    db.set_state("discovery", {"status": "done", "finished_at": "2999-01-01T00:00:00+00:00", "buckets": [],
                               "signature": filters_signature()})
    w.save_discovered([f"P{i}" for i in range(60)], 2)
    db.execute("INSERT INTO sellers (seller_id, status) VALUES ('STUCK', 'enriching')")  # left by a restart

    t = threading.Thread(target=w.run_forever, daemon=True)
    t.start()
    deadline = _time.time() + 30
    while _time.time() < deadline:
        left = db.query_one("SELECT count(*) AS n FROM sellers WHERE status IN ('discovered','detailed','enriching')")["n"]
        if left == 0:
            break
        _time.sleep(0.2)
    w.stop_event.set()
    t.join(10)
    assert w.lanes == 4
    rows = {r["status"]: r["n"] for r in db.query("SELECT status, count(*) AS n FROM sellers GROUP BY status")}
    assert rows.get("enriched", 0) + rows.get("failed", 0) == 61, rows   # STUCK was re-queued
    finders = [c for c in k.calls if c[0] == "query"]
    claimed = [c[1]["selection"] for c in finders]
    assert len(claimed) == len(set(claimed)) == 61  # every seller enriched exactly once


def test_auto_lanes():
    from app.worker import auto_lanes, details_batch
    assert [auto_lanes(r) for r in (20, 60, 250, 1000)] == [2, 4, 17, 64]
    assert details_batch(20) == 20 and details_batch(250) == 100


def test_lanes_grow_when_keepa_plan_grows(monkeypatch):
    import threading
    import time as _time

    monkeypatch.setattr(config, "WORKER_THREADS", 0)
    k = FakeKeepa(lambda sel: 0)
    w = Worker(k, FakeHero())
    waits = []
    real_wait = w.stop_event.wait

    def fast_wait(t=None):
        if t == 60:  # the lane manager's minute check
            waits.append(1)
            if len(waits) == 1:
                k.refill_rate = 60   # plan upgraded while running
            else:
                w.stop_event.set()
            return w.stop_event.is_set()
        return real_wait(min(t or 0, 0.05))
    w.stop_event.wait = fast_wait
    w.lane = lambda name: None          # lanes themselves are tested elsewhere
    t = threading.Thread(target=w.run_forever, daemon=True)
    t.start()
    t.join(20)
    assert w.lanes == 4  # 2 lanes at 20/min, grew to 4 at 60/min without a restart
