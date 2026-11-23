"""Search profiles: discovery, rotation, duplicate prevention, the funnel switch, and the dashboard APIs."""

import os

import pytest

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", ""))
if not os.environ["DATABASE_URL"]:
    pytest.skip("TEST_DATABASE_URL not set", allow_module_level=True)

from fastapi.testclient import TestClient  # noqa: E402

from app import db, discovery, web  # noqa: E402
from app.worker import Worker  # noqa: E402
from test_pipeline import FakeHero, FakeKeepa  # noqa: E402


@pytest.fixture(autouse=True)
def clean():
    db.init_schema()
    db.execute("TRUNCATE sellers, pipeline_state, search_runs, search_profiles, api_usage RESTART IDENTITY")
    yield


def profile(name="P", filters=None, lo=0, hi=100, funnel=True, enabled=True, field="ratingCount365"):
    return db.query_one(
        """INSERT INTO search_profiles (name, filters, rating_field, rating_min, rating_max, send_to_funnel, enabled)
           VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *""",
        (name, db.jsonb(filters if filters is not None else {"addressCountry": ["us"], "buyBoxNewOwnershipRate_gte": 90}),
         field, lo, hi, funnel, enabled))


def run_all(k, limit=2000):
    steps = 0
    while discovery.due() and steps < limit:
        discovery.step(k)
        steps += 1
    return steps


def count(where="TRUE"):
    return db.query_one(f"SELECT count(*) AS n FROM sellers WHERE {where}")["n"]


def test_seed_keeps_history_and_credits_existing_sellers():
    db.execute("INSERT INTO sellers (seller_id) SELECT 'OLD' || g FROM generate_series(1, 50) g")
    db.set_state("discovery", {"status": "done", "finished_at": "2026-11-10T00:00:00+00:00", "runs": 2})
    discovery.ensure_profiles()
    discovery.ensure_profiles()  # only once
    ps = db.query("SELECT * FROM search_profiles ORDER BY id")
    assert [p["name"] for p in ps] == ["Core persona", "Buy Box 80-89%", "101-300 ratings"]
    assert ps[0]["total_new"] == 50 and ps[0]["runs"] == 2 and ps[0]["last_finished_at"]
    assert count("source_profile_id = 1") == 50
    assert ps[1]["filters"]["buyBoxNewOwnershipRate_lte"] == 89 and ps[2]["rating_min"] == 101


def test_halving_ratings_then_buybox_then_tracked_finds_everyone():
    p = profile(filters={"addressCountry": ["us"], "buyBoxNewOwnershipRate_gte": 98})

    def groups(sel):
        lo, hi = sel["ratingCount365_gte"], sel["ratingCount365_lte"]
        if (lo, hi) == (0, 0):
            if "trackedSince_gte" in sel:
                return 6000
            if sel.get("buyBoxNewOwnershipRate_lte") == 100:
                return 12000      # still too big -> tracking-date halves
            if "buyBoxNewOwnershipRate_lte" in sel:
                return 300        # buy box 98 and 99
            return 12600
        if lo == 0:
            return 25000          # any range that includes 0 is too big -> keep halving
        return 900 if lo <= 3 else 0

    k = FakeKeepa(groups)
    run_all(k)
    run = db.query_one("SELECT * FROM search_runs WHERE profile_id = %s", (p["id"],))
    assert run["status"] == "done" and run["state"]["capped"] == 0
    assert count() >= 2 * 300 + 2 * 6000
    assert count("source_profile_id = %s" % p["id"]) == count() == run["new"]
    bodies = [c[2] for c in k.calls if c[0] == "sellerquery"]
    assert all(b["addressCountry"] == ["us"] for b in bodies)
    assert {b.get("buyBoxNewOwnershipRate_gte") for b in bodies} >= {98, 99, 100}  # split stays inside the profile
    # ratings were halved, not queried one value at a time
    assert len({(b["ratingCount365_gte"], b["ratingCount365_lte"]) for b in bodies}) < 30


def test_rotation_duplicates_and_auto_pause():
    a = profile("A")
    b = profile("B", filters={"addressCountry": ["us"], "buyBoxNewOwnershipRate_gte": 90, "activeOnly": False})
    k = FakeKeepa(lambda sel: 40)   # both profiles get the same 40 sellers back
    run_all(k)
    pa = db.query_one("SELECT * FROM search_profiles WHERE id = %s", (a["id"],))
    pb = db.query_one("SELECT * FROM search_profiles WHERE id = %s", (b["id"],))
    assert count() == 40                              # no duplicates
    assert pa["last_new"] + pb["last_new"] == 40 and pa["runs"] == pb["runs"] == 1
    assert not discovery.due()                        # both wait for their next turn (7 days)
    # Profile B keeps finding nothing new: after 3 such runs it pauses itself
    for _ in range(3):
        db.execute("UPDATE search_profiles SET run_requested = true WHERE id = %s", (b["id"],))
        run_all(k)
    pb = db.query_one("SELECT * FROM search_profiles WHERE id = %s", (b["id"],))
    assert not pb["enabled"] and pb["status"].startswith("auto-paused")
    # "Run now" still works on a paused profile, once
    db.execute("UPDATE search_profiles SET run_requested = true WHERE id = %s", (b["id"],))
    assert discovery.due()


def test_collect_only_profile_and_funnel_switch():
    p = profile("Collect", funnel=False)
    k = FakeKeepa(lambda sel: 5)
    run_all(k)
    assert count("NOT in_funnel") == 5
    w = Worker(k, FakeHero())
    assert w.has_work()["details"] is False            # not sent to Keepa details
    client = TestClient(web.app)
    body = {"name": "Collect", "filters": p["filters"], "rating_field": "ratingCount365", "rating_min": 0,
            "rating_max": 100, "enabled": True, "send_to_funnel": True, "interval_days": 7}
    assert client.put(f"/api/profiles/{p['id']}", json=body).json() == {"ok": True}
    assert count("in_funnel") == 5 and w.has_work()["details"] is True


def test_bad_filters_fail_the_run_with_a_reason():
    from app.keepa import KeepaError

    class Rejects(FakeKeepa):
        def seller_finder(self, selection, cost=15):
            raise KeepaError(400, '"unknown field foo_gte"')
    profile("Bad", filters={"foo_gte": 1})
    discovery.step(Rejects(lambda s: 0))
    p = db.query_one("SELECT * FROM search_profiles")
    assert p["status"] == "error" and "foo_gte" in p["last_error"] and not discovery.due()


def test_profile_api_validation_and_edit_restarts_run():
    client = TestClient(web.app)
    ok = client.post("/api/profiles", json={"name": "Wide", "filters": {"addressCountry": ["us"],
                     "buyBoxNewOwnershipRate_gte": 70, "buyBoxNewOwnershipRate_lte": 79}, "rating_min": 0,
                     "rating_max": 50}).json()
    assert ok["ok"]
    assert client.post("/api/profiles", json={"name": "Wide"}).status_code == 400            # duplicate name
    assert client.post("/api/profiles", json={"name": "X", "rating_min": 9, "rating_max": 1}).status_code == 400
    assert client.post("/api/profiles", json={"name": "X", "filters": {"perPage": 5}}).status_code == 400
    assert client.post("/api/profiles", json={"name": "X", "filters": {"buyBoxNewOwnershipRate_gte": 90,
                       "buyBoxNewOwnershipRate_lte": 80}}).status_code == 400
    k = FakeKeepa(lambda sel: 20000)
    discovery.step(k)                                  # a run is now in progress
    assert discovery.running_run()
    body = {"name": "Wide", "filters": {"addressCountry": ["us"]}, "rating_min": 0, "rating_max": 10}
    assert client.put(f"/api/profiles/{ok['id']}", json=body).json() == {"ok": True}
    assert not discovery.running_run()                 # old-filter run cancelled
    assert db.query_one("SELECT run_requested FROM search_profiles")["run_requested"]
    listed = client.get("/api/profiles").json()
    assert listed["profiles"][0]["sellers"] == count() and listed["unique_sellers"] == count()
    assert client.delete(f"/api/profiles/{ok['id']}").status_code == 400     # it found sellers: keep it
    assert client.get("/api/runs").json()["runs"][0]["status"] == "cancelled"


def test_sellers_table_and_filtered_range_exports():
    p = profile("Core")
    db.execute("""INSERT INTO sellers (seller_id, status, seller_name, detailed_at, seller_domain, domain_status,
                    email_status, contact_email, contact_role, source_profile_id, discovered_at)
                  SELECT 'S' || lpad(g::text, 3, '0'), CASE WHEN g %% 2 = 0 THEN 'enriched' ELSE 'detailed' END,
                         'Shop ' || g, now(), CASE WHEN g %% 4 = 0 THEN 's' || g || '.com' END,
                         CASE WHEN g %% 4 = 0 THEN 'found' END, CASE WHEN g %% 4 = 0 THEN 'found' END,
                         CASE WHEN g %% 4 = 0 THEN 'ceo@s' || g || '.com' END,
                         CASE WHEN g %% 8 = 0 THEN 'CEO / founder / owner' ELSE 'general inbox' END,
                         %s, now() - g * interval '1 minute'
                  FROM generate_series(1, 120) g""", (p["id"],))
    db.execute("INSERT INTO sellers (seller_id) VALUES ('EMPTY1')")
    c = TestClient(web.app)
    r = c.get("/api/sellers", params={"stage": "enriched", "per_page": 10, "page": 2, "sort": "name", "dir": "asc"}).json()
    assert r["total"] == 60 and len(r["rows"]) == 10 and r["pages"] == 6 and r["rows"][0]["source_profile"] == "Core"
    assert c.get("/api/sellers", params={"email": "decision_maker"}).json()["total"] == 15
    assert c.get("/api/sellers", params={"q": "s16.com"}).json()["total"] == 1
    assert c.get("/api/export/count", params={"exclude_empty": "1"}).json() == {"matching": 120, "exporting": 120}
    assert c.get("/api/export/count", params={"start": 101, "end": 200}).json()["exporting"] == 21
    a = c.get("/export.csv", params={"exclude_empty": "1", "start": 1, "end": 50, "columns": "seller_id,contact_email,source_profile"}).text
    b = c.get("/export.csv", params={"exclude_empty": "1", "start": 51, "end": 120, "columns": "seller_id,contact_email,source_profile"}).text
    ids_a = [l.split(",")[0] for l in a.splitlines()[1:]]
    ids_b = [l.split(",")[0] for l in b.splitlines()[1:]]
    assert a.splitlines()[0] == "seller_id,contact_email,source_profile"
    assert len(ids_a) == 50 and len(ids_b) == 70 and not set(ids_a) & set(ids_b)   # ranges never overlap
    assert "EMPTY1" not in ids_a + ids_b
    full = c.get("/export.csv", params={"email": "found"}).text.splitlines()
    assert full[0].split(",") == web.EXPORT_COLUMNS and len(full) == 31


def test_usage_and_settings_endpoints():
    from app import config, settings, usage
    usage.record("keepa", 14)
    usage.record("keepa", 0, ok=False)
    usage.record("serper", 1)
    c = TestClient(web.app)
    u = c.get("/api/usage").json()
    assert u["keepa"]["today"] == 14 and u["keepa"]["calls_today"] == 2 and u["keepa"]["errors_today"] == 1
    assert u["serper"]["today"] == 1 and u["hunter"]["today"] == 0
    assert c.post("/api/settings", json={"SHARE_ENRICHMENT": 999}).status_code == 400
    r = c.post("/api/settings", json={"SHARE_ENRICHMENT": 60, "AI_FOR_ALL": True}).json()
    assert config.SHARE_ENRICHMENT == 60 and config.AI_FOR_ALL is True
    assert {s["key"]: s["value"] for s in r["settings"]}["SHARE_ENRICHMENT"] == 60
    c.post("/api/settings", json={"SHARE_ENRICHMENT": None, "AI_FOR_ALL": None})   # back to the defaults
    assert config.SHARE_ENRICHMENT == settings.DEFAULTS["SHARE_ENRICHMENT"] and config.AI_FOR_ALL is False
    a = c.get("/api/analytics").json()
    assert len(a["days"]) == 30 and set(a["series"]) >= {"discovered", "enriched", "emails"}
