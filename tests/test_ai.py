"""Step 5: hero keyword + competitors from ChatGPT, after the email is found."""

import json
import os

import pytest

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", ""))
if not os.environ["DATABASE_URL"]:
    pytest.skip("TEST_DATABASE_URL not set", allow_module_level=True)

from app import ai, config, db  # noqa: E402
from app.hero import AIStop, HeroKeyword  # noqa: E402


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, json.dumps(body)

    def json(self):
        return self._body


class FakeOpenAI:
    def __init__(self, answer=None, status=200):
        self.answer, self.status, self.calls = answer, status, []

    def post(self, url, headers, json, timeout):
        self.calls.append(json)
        assert json["response_format"] == {"type": "json_object"}
        if self.status != 200:
            return Resp(self.status, {"error": {"code": "insufficient_quota"}})
        return Resp(200, {"choices": [{"message": {"content": self.answer}}]})


@pytest.fixture(autouse=True)
def clean():
    db.init_schema()
    db.execute("TRUNCATE sellers")
    yield


def lead(sid, email_status="found", keyword=None, status="enriched"):
    db.execute("""INSERT INTO sellers (seller_id, status, seller_name, top_brand, best_brand, best_title,
                    best_category, email_status, hero_keyword)
                  VALUES (%s, %s, 'Zemensha', 'zemensha', 'ZeMensha', 'ZeMensha 3-Cup Flour Sifter',
                          'Home & Kitchen > Sifters', %s, %s)""", (sid, status, email_status, keyword))


def test_keyword_and_competitors_cleanup():
    answer = json.dumps({"hero_keyword": "ZeMensha Flour Sifter!", "competitors": ["Bellemain", "zemensha", "Generic", "OXO"]})
    h = HeroKeyword("key", "gpt-4.1-mini", session=FakeOpenAI(answer))
    assert h.keyword_and_competitors("ZeMensha 3-Cup Flour Sifter", "ZeMensha", "Sifters") == ("flour sifter", "Bellemain", "OXO")


def test_runs_last_only_on_leads_with_email(monkeypatch):
    lead("A")                                   # email found -> step 5
    lead("B", email_status="none")              # no email -> skipped
    lead("C", email_status=None)                # email not looked up yet -> skipped
    lead("D", keyword="old keyword")            # done by the earlier Keepa method -> left alone
    lead("E", status="detailed")                # not enriched -> skipped
    fake = FakeOpenAI(json.dumps({"hero_keyword": "flour sifter", "competitors": ["Bellemain", "OXO"]}))
    finder = ai.AIFinder(HeroKeyword("key", "gpt-4.1-mini", session=fake))
    rows = db.query(f"SELECT * FROM sellers WHERE {ai.eligible_sql()}")
    assert [r["seller_id"] for r in rows] == ["A"]
    finder.process(rows)
    r = db.query_one("SELECT * FROM sellers WHERE seller_id = 'A'")
    assert (r["hero_keyword"], r["competitor_1"], r["competitor_2"], r["ai_status"]) == ("flour sifter", "Bellemain", "OXO", "done")
    assert db.query_one("SELECT hero_keyword FROM sellers WHERE seller_id = 'D'")["hero_keyword"] == "old keyword"

    monkeypatch.setattr(config, "AI_FOR_ALL", True)
    assert sorted(r["seller_id"] for r in db.query(f"SELECT seller_id FROM sellers WHERE {ai.eligible_sql()}")) == ["B", "C"]


def test_out_of_credit_pauses_without_marking_leads():
    lead("A")
    finder = ai.AIFinder(HeroKeyword("key", "gpt-4.1-mini", session=FakeOpenAI(status=429)))
    with pytest.raises(AIStop):
        finder.process(db.query(f"SELECT * FROM sellers WHERE {ai.eligible_sql()}"))
    r = db.query_one("SELECT ai_status, ai_attempts FROM sellers WHERE seller_id = 'A'")
    assert r["ai_status"] is None and r["ai_attempts"] == 0
