"""Email finder tests: picking rules + the runner with a fake Hunter API."""

import os

import pytest

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", ""))
if not os.environ["DATABASE_URL"]:
    pytest.skip("TEST_DATABASE_URL not set", allow_module_level=True)

from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, emails, web  # noqa: E402
from app.emails import EmailFinder, Hunter, pick_email  # noqa: E402


def e(value, type_="personal", position=None, seniority=None, confidence=90, status="valid", **kw):
    return dict(value=value, type=type_, position=position, seniority=seniority, confidence=confidence,
                verification={"status": status}, **kw)


def test_pick_prefers_decision_makers():
    found = pick_email([
        e("info@acme.com", "generic"),
        e("jane@acme.com", position="Marketing Manager", seniority="senior"),
        e("bob@acme.com", position="Co-Founder & CEO", seniority="executive", confidence=70),
        e("vp@acme.com", position="VP Sales", seniority="executive", confidence=99),
    ])
    assert found["value"] == "bob@acme.com" and found["tier"] == 0
    # other executives are not decision makers: a general inbox wins over them
    assert pick_email([e("vp@a.com", position="VP Sales", seniority="executive"), e("info@a.com", "generic")])["value"] == "info@a.com"
    assert pick_email([e("cfo@a.com", position="CFO", seniority="executive")]) is None
    assert pick_email([e("v@a.com", position="Vice President, Sales")]) is None
    assert pick_email([e("p@a.com", position="President")])["value"] == "p@a.com"
    assert pick_email([e("x@a.com", position="CEO", status="invalid"), e("info@a.com", "generic")])["value"] == "info@a.com"
    # senior staff and other named people are never picked: a general inbox wins over them
    assert pick_email([e("jane@a.com", position="Marketing Manager", seniority="senior"),
                       e("j@a.com", position="Analyst"), e("info@a.com", "generic")])["value"] == "info@a.com"
    assert pick_email([e("jane@a.com", position="Marketing Manager", seniority="senior")]) is None
    assert pick_email([e("noreply@a.com", "generic"), e("sales@a.com", "generic")])["value"] == "sales@a.com"
    # within a tier: verified valid beats a higher-confidence unverified address
    assert pick_email([e("a@a.com", position="Owner", confidence=99, status="accept_all"),
                       e("b@a.com", position="Owner", confidence=80)])["value"] == "b@a.com"
    assert pick_email([]) is None


def test_generic_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(config, "EMAIL_ALLOW_GENERIC", False)
    assert pick_email([e("info@a.com", "generic")]) is None


class FakeResp:
    def __init__(self, status, data):
        self.status_code, self._data, self.text = status, data, str(data)

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, pages, fail=None):
        self.pages, self.fail, self.calls = pages, fail, []

    def get(self, url, params, timeout):
        assert params["api_key"] == "key"
        self.calls.append((params["domain"], params.get("seniority")))
        if self.fail:
            return FakeResp(*self.fail)
        page = self.pages.get(params["domain"], {"emails": [], "total": 0})
        if params.get("seniority"):
            page = page.get("exec", {"emails": [], "total": 0})
        return FakeResp(200, {"data": {"emails": page["emails"], "organization": "Org"},
                              "meta": {"results": page["total"]}})


def make(pages, fail=None):
    s = FakeSession(pages, fail)
    return EmailFinder(Hunter("key", per_second=1000, session=s, sleep=lambda x: None)), s


@pytest.fixture(autouse=True)
def clean_db():
    db.init_schema()
    db.execute("TRUNCATE sellers, keyword_cache, pipeline_state, serper_cache, hunter_cache")
    yield


def add(sid, domain, status="found"):
    db.execute("""INSERT INTO sellers (seller_id, status, detailed_at, seller_domain, domain_status)
                  VALUES (%s, 'enriched', now(), %s, %s)""", (sid, domain, status))


def test_lookup_second_search_only_for_big_domains():
    big = {"emails": [e(f"p{i}@big.com", position="Engineer") for i in range(10)], "total": 40,
           "exec": {"emails": [e("ceo@big.com", position="CEO", seniority="executive")], "total": 1}}
    small = {"emails": [e("info@small.com", "generic")], "total": 1}
    finder, s = make({"big.com": big, "small.com": small})
    assert pick_email(finder.hunter.lookup("big.com")["emails"])["value"] == "ceo@big.com"
    assert pick_email(finder.hunter.lookup("small.com")["emails"])["value"] == "info@small.com"
    assert s.calls == [("big.com", None), ("big.com", "executive"), ("small.com", None)]


def test_runner_end_to_end(monkeypatch):
    add("A", "acme.com")
    add("B", "acme.com")          # same website -> one search
    add("C", "empty.com")
    add("D", None, status="not_found")  # no website -> skipped
    pages = {"acme.com": {"emails": [e("jo@acme.com", position="Founder", first_name="Jo", last_name="Lee")], "total": 1}}
    finder, s = make(pages)
    finder.process(db.query(f"SELECT seller_id, seller_domain FROM sellers WHERE {emails.eligible_sql()}"))
    rows = {r["seller_id"]: r for r in db.query("SELECT * FROM sellers")}
    assert rows["A"]["contact_email"] == "jo@acme.com" and rows["A"]["contact_name"] == "Jo Lee"
    assert rows["A"]["contact_role"] == "CEO / founder / owner" and rows["B"]["contact_email"] == "jo@acme.com"
    assert rows["C"]["email_status"] == "none" and rows["D"]["email_status"] is None
    assert sorted(c[0] for c in s.calls) == ["acme.com", "empty.com"]
    assert finder.hunter.calls == 1  # only searches that returned emails are billed

    # the team changes a website -> that seller is looked up again; others are not
    db.execute("UPDATE sellers SET seller_domain = 'new.com' WHERE seller_id = 'B'")
    left = db.query(f"SELECT seller_id, seller_domain FROM sellers WHERE {emails.eligible_sql()}")
    assert [r["seller_id"] for r in left] == ["B"]


def test_runner_test_mode_and_stop(monkeypatch):
    for i in range(4):
        add(f"T{i}", f"d{i}.com")
    db.set_state("emails", dict(emails.DEFAULT_STATE, mode="test", test_size=3))
    finder, _ = make({f"d{i}.com": {"emails": [e(f"ceo@d{i}.com", position="CEO")], "total": 1} for i in range(4)})
    finder.stop_event.wait = lambda t=None: finder.stop_event.set()
    finder.run_forever()
    st = emails.get_state()
    assert st["mode"] == "test_done" and st["test_checked"] == 3 and st["credits_used"] == 3

    bad, _ = make({}, fail=(401, {"errors": [{"id": "authentication_failed"}]}))
    db.set_state("emails", dict(st, mode="running"))
    calls = {"n": 0}
    orig = emails.get_state

    def once():
        calls["n"] += 1
        if calls["n"] > 3:
            bad.stop_event.set()
        return orig()
    monkeypatch.setattr(emails, "get_state", once)
    bad.stop_event.wait = lambda t=None: bad.stop_event.set()
    bad.run_forever()
    st = orig()
    assert st["mode"] == "paused" and "API key" in st["last_error"]


def test_dashboard(monkeypatch):
    monkeypatch.setattr(config, "HUNTER_API_KEY", "key")
    add("X", "acme.com")
    client = TestClient(web.app)
    s = client.get("/api/stats").json()
    assert s["emails"]["enabled"] and s["emails"]["mode"] == "running" and s["emails"]["remaining"] == 1
    assert client.post("/api/emails", json={"action": "run"}).json()["mode"] == "running"
    assert client.post("/api/emails", json={"action": "rescore"}).json()["reset"] == 0
    assert "contact_email" in client.get("/export.csv", params={"scope": "emails"}).text


def test_quota_stop_keeps_saved_results():
    add("S1", "saved.com")
    add("S2", "new.com")
    db.execute("INSERT INTO hunter_cache (domain, results) VALUES ('saved.com', %s)",
               (db.jsonb({"emails": [e("ceo@saved.com", position="CEO")], "total": 1}),))
    quota = (429, {"errors": [{"details": "You've reached the limit for the number of searches per billing period"}]})
    finder, _ = make({}, fail=quota)
    with pytest.raises(emails.HunterStop):
        finder.process(db.query("SELECT seller_id, seller_domain FROM sellers"))
    rows = {r["seller_id"]: r for r in db.query("SELECT * FROM sellers")}
    assert rows["S1"]["contact_email"] == "ceo@saved.com"
    assert rows["S2"]["email_status"] is None and rows["S2"]["email_attempts"] == 0


def test_only_enriched_sellers():
    add("E1", "a.com")
    db.execute("""INSERT INTO sellers (seller_id, status, detailed_at, seller_domain, domain_status)
                  VALUES ('N1', 'detailed', now(), 'b.com', 'found')""")
    left = [r["seller_id"] for r in db.query(f"SELECT seller_id FROM sellers WHERE {emails.eligible_sql()}")]
    assert left == ["E1"]


def test_auto_resume_after_credit_stop_but_not_after_manual_pause(monkeypatch):
    import datetime as dt
    monkeypatch.setattr(config, "HUNTER_API_KEY", "key")
    add("R1", "r.com")
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=11)).isoformat()
    db.set_state("emails", dict(emails.DEFAULT_STATE, mode="paused", auto_paused=True,
                                last_error="out of searches", last_error_at=old))
    finder, s = make({"r.com": {"emails": [e("ceo@r.com", position="CEO")], "total": 1}})
    finder.stop_event.wait = lambda t=None: finder.stop_event.set()
    finder.run_forever()
    assert db.query_one("SELECT contact_email FROM sellers WHERE seller_id='R1'")["contact_email"] == "ceo@r.com"

    # a pause clicked on the dashboard stays paused
    client = TestClient(web.app)
    client.post("/api/emails", json={"action": "pause"})
    st = emails.get_state()
    st.update(last_error="x", last_error_at=old)
    db.set_state("emails", st)
    assert not emails.auto_resume_due(emails.get_state())


def test_rate_limit_waits_instead_of_pausing():
    class Flaky(FakeSession):
        def get(self, url, params, timeout):
            self.calls.append((params["domain"], params.get("seniority")))
            if len(self.calls) == 1:
                return FakeResp(403, {"errors": [{"id": "too_many_requests", "code": 403,
                                                  "details": "Rate limit reached. Please spread your requests"}]})
            return FakeResp(200, {"data": {"emails": [e("ceo@x.com", position="CEO")]}, "meta": {"results": 1}})
    s = Flaky({})
    h = Hunter("key", per_second=1000, session=s, sleep=lambda x: None)
    assert h.lookup("x.com")["emails"][0]["value"] == "ceo@x.com" and len(s.calls) == 2

    quota = FakeSession({}, fail=(429, {"errors": [{"id": "too_many_requests", "details":
            "You've reached the limit for the number of searches per billing period included in your plan."}]}))
    with pytest.raises(emails.HunterStop):
        Hunter("key", per_second=1000, session=quota, sleep=lambda x: None).lookup("y.com")


def test_company_name_search_for_leads_without_website(monkeypatch):
    monkeypatch.setattr(config, "EMAIL_COMPANY_SEARCH", True)
    class Co(FakeSession):
        def get(self, url, params, timeout):
            name = params.get("company") or params.get("domain")
            self.calls.append(name)
            page = self.pages.get(name, {})
            return FakeResp(200, {"data": {"emails": page.get("emails", []), "domain": page.get("domain")},
                                  "meta": {"results": len(page.get("emails", []))}})
    def lead(sid, brand, business, website_status="no_match", domain_status=None):
        db.execute("""INSERT INTO sellers (seller_id, status, seller_name, top_brand, business_name,
                      website_status, domain_status) VALUES (%s, 'enriched', %s, %s, %s, %s, %s)""",
                   (sid, brand, brand, business, website_status, domain_status))
    lead("C1", "Bahawat", "Bahawat LLC")                   # brand -> verified site
    lead("C2", "Zzqq", "Acme Holdings Inc")                # brand unknown, business -> acme.com
    lead("C3", "Nike", None)                               # Hunter returns an unrelated domain -> rejected
    lead("C4", "Team", None, domain_status="not_found")    # team said no website -> skipped
    lead("C5", "Later", None, website_status=None)         # Serper hasn't checked yet -> skipped
    pages = {
        "Bahawat": {"domain": "bahawat.com", "emails": [e("ceo@bahawat.com", position="Founder")]},
        "Acme Holdings Inc": {"domain": "acme.com", "emails": [e("info@acme.com", "generic")]},
        "Nike": {"domain": "randomshoes.com", "emails": [e("ceo@randomshoes.com", position="CEO")]},
    }
    s = Co(pages)
    finder = EmailFinder(Hunter("key", per_second=1000, session=s, sleep=lambda x: None))
    rows = db.query(f"SELECT * FROM sellers WHERE {emails.company_eligible_sql()}")
    assert sorted(r["seller_id"] for r in rows) == ["C1", "C2", "C3"]
    finder.process_companies(rows)
    got = {r["seller_id"]: r for r in db.query("SELECT * FROM sellers")}
    assert got["C1"]["seller_domain"] == "bahawat.com" and got["C1"]["contact_email"] == "ceo@bahawat.com"
    assert got["C1"]["domain_by"] == "Hunter (auto)" and got["C1"]["domain_status"] == "found"
    assert got["C2"]["seller_domain"] == "acme.com" and got["C2"]["contact_email"] == "info@acme.com"
    assert got["C3"]["email_status"] == "no_website" and got["C3"]["seller_domain"] is None
    assert got["C4"]["email_status"] is None and got["C5"]["email_status"] is None
    # nothing is looked up twice: done rows leave both queues
    assert db.query(f"SELECT seller_id FROM sellers WHERE {emails.waiting_sql()}") == []


def test_company_search_off_by_default():
    assert config.EMAIL_COMPANY_SEARCH is False
    db.execute("""INSERT INTO sellers (seller_id, status, seller_name, website_status)
                  VALUES ('Z1', 'enriched', 'Zed', 'no_match')""")
    assert db.query(f"SELECT seller_id FROM sellers WHERE {emails.waiting_sql()}") == []
