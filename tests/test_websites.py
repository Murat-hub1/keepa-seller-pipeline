"""Website finder tests: scoring rules from the strategy doc + the runner with a fake Serper."""

import os

import pytest

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", ""))
if not os.environ["DATABASE_URL"]:
    pytest.skip("TEST_DATABASE_URL not set", allow_module_level=True)

from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, web, website  # noqa: E402
from app.website import Serper, SerperStop, WebsiteFinder, name_variants, pick, score_results  # noqa: E402


def r(link, title="", snippet=""):
    return {"link": link, "title": title, "snippet": snippet}


def top(name, results, other="", kg=None):
    c = score_results(name, other, results, kg)
    return c[0] if c else None


def passes(c):
    return bool(c and c["ok"] and c["score"] >= 85)


def test_scoring_matches_strategy_doc():
    assert top("Nike Inc", [r("https://www.nike.com/x")])["score"] >= 100
    assert top("Allbirds", [r("https://a.com"), r("https://b.com"), r("https://c.com"),
                            r("https://shopallbirds.com")])["match_type"] == "affix"
    joes = top("Joe's Pizza", [r("https://a.com"), r("https://b.com"), r("https://c.com"), r("https://joespizzanyc.com")])
    assert joes["match_type"] == "all_words" and passes(joes)
    ben = [r("https://a.com"), r("https://b.com"), r("https://c.com"), r("https://www.benjerry.com", "Ice cream")]
    assert top("Ben & Jerry's", ben)["match_type"] == "similar" and not passes(top("Ben & Jerry's", ben))
    ge = top("General Electric", [r("https://www.ge.com", "Home")])
    assert ge["match_type"] == "acronym" and not passes(ge)
    assert not passes(top("Apple", [r("https://www.applebees.com", "Apple deals")]))
    assert name_variants("Acme Holdings Ltd") == ["acmeholdings", "acme"]
    assert top("Acme Holdings Ltd", [r("https://acme.com")])["score"] >= 100


def test_blocked_sites():
    assert top("Allbirds", [r("https://www.amazon.com/allbirds", "Allbirds"), r("https://www.facebook.com/allbirds")]) is None
    assert passes(top("Yelp", [r("https://www.yelp.com", "Yelp")]))           # exact-name exception
    assert top("Glow", [r("https://glow.myshopify.com", "Glow")]) is None     # site builders always rejected
    assert top("Glow", [r("https://apps.apple.com/us/app/glow", "Glow")]) is None


def test_knowledge_panel_and_short_names():
    kg = {"title": "GE Aerospace", "website": "https://www.geaerospace.com"}
    c = top("GE Aerospace", [r("https://www.geaerospace.com", "Home")], kg=kg)
    assert c["score"] >= 88 and passes(c)
    assert not passes(top("Zo", [r("https://zoshop.com", "Zo")]))  # under 3 letters: exact or KG only


def test_pick_prefers_brand_then_business():
    v, _ = pick("CeraVe", "L'Oreal USA Inc", [([r("https://www.cerave.com", "CeraVe"), r("https://www.loreal.com")], None)], 85)
    assert v["domain"] == "cerave.com" and v["matched_on"] == "Brand name"
    v, _ = pick("Axe", "Unilever PLC", [([r("https://www.amazon.com/axe")], None),
                                        ([r("https://www.unilever.com", "Unilever")], None)], 85)
    assert v["domain"] == "unilever.com" and v["matched_on"] == "Business name"
    # global domain beats country domain on a tie
    v, _ = pick("Allbirds", None, [([r("https://www.allbirds.co.uk"), r("https://www.allbirds.com")], None)], 85)
    assert v["domain"] == "allbirds.com"


class FakeResp:
    def __init__(self, status, data):
        self.status_code, self._data = status, data
        self.text = str(data)

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, pages, fail=None):
        self.pages, self.fail, self.queries = pages, fail, []

    def post(self, url, json, timeout, headers):
        assert headers["X-API-KEY"] == "key"
        q = json["q"].replace(" official website", "")
        self.queries.append(q)
        if self.fail:
            return FakeResp(*self.fail)
        return FakeResp(200, {"organic": self.pages.get(q, []), "credits": 1})


@pytest.fixture(autouse=True)
def clean_db():
    db.init_schema()
    db.execute("TRUNCATE sellers, keyword_cache, pipeline_state, serper_cache")
    yield


def add_seller(sid, name, brand, business, domain_status=None):
    db.execute(
        """INSERT INTO sellers (seller_id, status, detailed_at, seller_name, top_brand, business_name, domain_status)
           VALUES (%s, 'enriched', now(), %s, %s, %s, %s)""",
        (sid, name, brand, business, domain_status),
    )


def make_finder(pages, fail=None):
    session = FakeSession(pages, fail)
    return WebsiteFinder(Serper("key", per_second=1000, session=session, sleep=lambda s: None)), session


def test_runner_end_to_end(monkeypatch):
    monkeypatch.setattr(config, "SERPER_API_KEY", "key")
    add_seller("S1", "Bahawat", "Bahawat", "Bahawat LLC")
    add_seller("S2", "TALLY-WRITE", "Generic", "Georgia L. Longdon")
    add_seller("S3", "Shop Two", "Bahawat", "Other Biz Inc")          # same brand -> no second search
    add_seller("S4", "Axe Store", "Axe", "Unilever PLC")
    add_seller("S5", "Team Did It", "Teamdid", "", domain_status="not_found")  # keep team's answer
    pages = {
        "Bahawat": [r("https://www.amazon.com/stores/Bahawat", "Bahawat"), r("https://bahawat.com/", "Bahawat Beard Butter")],
        "TALLY-WRITE": [r("https://www.etsy.com/x", "Tally write")],
        "Georgia L. Longdon": [r("https://www.linkedin.com/in/georgia")],
        "Axe": [r("https://www.amazon.com/axe", "Axe")],
        "Unilever PLC": [r("https://www.unilever.com/", "Unilever")],
        "Teamdid": [r("https://teamdid.com/", "Teamdid")],
    }
    finder, session = make_finder(pages)
    finder.process(db.query(f"SELECT * FROM sellers WHERE {website.eligible_sql()}"), 85)

    rows = {x["seller_id"]: x for x in db.query("SELECT * FROM sellers")}
    assert rows["S1"]["website_status"] == "found" and rows["S1"]["seller_domain"] == "bahawat.com"
    assert rows["S1"]["domain_by"] == "Serper (auto)" and rows["S1"]["website_url"] == "https://www.bahawat.com"
    assert rows["S2"]["website_status"] == "no_match" and rows["S2"]["domain_status"] is None
    assert rows["S3"]["seller_domain"] == "bahawat.com"
    assert rows["S4"]["website_domain"] == "unilever.com" and rows["S4"]["website_matched_on"] == "Business name"
    assert rows["S5"]["website_status"] == "found" and rows["S5"]["domain_status"] == "not_found"  # not overwritten
    assert session.queries.count("Bahawat") == 1
    assert sorted(session.queries) == sorted(["Bahawat", "TALLY-WRITE", "Axe", "Teamdid", "Georgia L. Longdon", "Unilever PLC"])

    # Re-running costs nothing: everything is cached
    db.execute("UPDATE sellers SET website_status = NULL")
    finder.process(db.query("SELECT * FROM sellers"), 85)
    assert len(session.queries) == 6


def test_runner_test_mode_and_stop_on_bad_key(monkeypatch):
    monkeypatch.setattr(config, "SERPER_API_KEY", "key")
    for i in range(5):
        add_seller(f"T{i}", f"Brand{i}", f"Brand{i}", None)
    db.set_state("websites", dict(website.DEFAULT_STATE, mode="test", test_size=3))
    finder, session = make_finder({})

    # one loop step: run_forever processes one batch per iteration; drive it by hand
    finder.stop_event.wait = lambda t=None: finder.stop_event.set()
    monkeypatch.setattr(config, "WEBSITE_BATCH", 50)
    finder.run_forever()
    st = website.get_state()
    assert st["test_checked"] == 3 and st["mode"] == "test_done" and st["credits_used"] == 3

    bad, _ = make_finder({}, fail=(401, {"message": "Unauthorized"}))
    db.set_state("websites", dict(st, mode="running"))
    bad.stop_event.wait = lambda t=None: bad.stop_event.set()
    calls = {"n": 0}
    orig = website.get_state

    def once():
        calls["n"] += 1
        if calls["n"] > 3:
            bad.stop_event.set()
        return orig()
    monkeypatch.setattr(website, "get_state", once)
    bad.run_forever()
    st = orig()
    assert st["mode"] == "paused" and "API key" in st["last_error"]


def test_dashboard_endpoints(monkeypatch):
    monkeypatch.setattr(config, "SERPER_API_KEY", "key")
    add_seller("D1", "Bahawat", "Bahawat", None)
    client = TestClient(web.app)
    s = client.get("/api/stats").json()
    assert s["websites"]["enabled"] and s["websites"]["mode"] == "running" and s["websites"]["remaining"] == 1
    assert client.post("/api/websites", json={"action": "run"}).json()["mode"] == "running"
    assert client.post("/api/websites", json={"action": "pause"}).json()["mode"] == "paused"
    assert client.post("/api/websites", json={"action": "nope"}).status_code == 400
    assert "website_status" in client.get("/export.csv", params={"scope": "websites"}).text


def test_spot_check_fixes():
    # government sites never count
    assert top("Riverside", [r("https://www.riversideca.gov/", "City of Riverside")]) is None
    assert top("Riverside", [r("https://riverside.k12.ca.us"), r("https://www.riverside.edu", "Riverside")]) is None
    # 3-letter names need the name in the title (or the knowledge panel)
    assert not passes(top("abp", [r("https://abp.org/", "American Board of Pediatrics")]))
    assert passes(top("qjz", [r("https://qjz.com/", "QJZ bearings - official site")]))
    # the store name is checked too, at no extra credit
    v, _ = pick("venty", "In Poor Taste LLC", [([r("https://ventyfan.com/", "Venty Fan")], None)], 85, "Venty Fan")
    assert v["domain"] == "ventyfan.com" and v["matched_on"] == "Seller name"


def test_rescore_uses_cache_and_keeps_team_answers(monkeypatch):
    monkeypatch.setattr(config, "SERPER_API_KEY", "key")
    add_seller("R1", "Venty Fan", "venty", "In Poor Taste LLC")
    add_seller("R2", "Riverside USA", "riverside", None, domain_status="found")
    db.execute("UPDATE sellers SET seller_domain = 'team.com', domain_by = 'Ali' WHERE seller_id = 'R2'")
    finder, session = make_finder({"venty": [r("https://ventyfan.com/", "Venty Fan")],
                                   "In Poor Taste LLC": [], "riverside": [r("https://www.riversideca.gov/")]})
    finder.process(db.query("SELECT * FROM sellers"), 85)
    n = len(session.queries)
    client = TestClient(web.app)
    assert client.post("/api/websites", json={"action": "rescore"}).json()["reset"] == 2
    finder.process(db.query(f"SELECT * FROM sellers WHERE {website.eligible_sql()}"), 85)
    assert len(session.queries) == n  # all from cache
    rows = {x["seller_id"]: x for x in db.query("SELECT * FROM sellers")}
    assert rows["R1"]["seller_domain"] == "ventyfan.com"
    assert rows["R2"]["seller_domain"] == "team.com" and rows["R2"]["domain_by"] == "Ali"
