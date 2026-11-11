"""Moving all data from the old database to a new one (Railway Postgres -> Supabase)."""

import os

import psycopg
import pytest

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", ""))
if not os.environ["DATABASE_URL"]:
    pytest.skip("TEST_DATABASE_URL not set", allow_module_level=True)

from psycopg.types.json import Jsonb  # noqa: E402

from app import config, db, migrate  # noqa: E402

OLD_URL = os.environ["DATABASE_URL"].rsplit("/", 1)[0] + "/test_old"


@pytest.fixture
def old_db(monkeypatch):
    with psycopg.connect(OLD_URL, autocommit=True) as conn:
        for t in migrate.TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        conn.execute(db.SCHEMA)
        conn.execute("""INSERT INTO sellers (seller_id, status, seller_name, seller_domain, domain_status,
                        contact_email, website_score, discovered_at)
                        SELECT 'S' || g, 'enriched', 'Shop ' || g, 's' || g || '.com', 'found',
                               'ceo@s' || g || '.com', 85, now() - g * interval '1 minute'
                        FROM generate_series(1, 2500) g""")
        conn.execute("INSERT INTO keyword_cache (keyword, results) VALUES ('flour sifter', %s)",
                     (Jsonb([{"asin": "B1", "brand": "Bellemain"}]),))
        conn.execute("INSERT INTO serper_cache (name_key, query, results) VALUES ('acme', 'Acme', %s)",
                     (Jsonb({"organic": []}),))
        conn.execute("INSERT INTO hunter_cache (domain, results) VALUES ('s1.com', %s)", (Jsonb({"emails": []}),))
        conn.execute("INSERT INTO pipeline_state (key, value) VALUES ('discovery', %s)", (Jsonb({"status": "done"}),))
    monkeypatch.setattr(config, "OLD_DATABASE_URL", OLD_URL)
    db.init_schema()
    db.execute("TRUNCATE " + ", ".join(migrate.TABLES))
    db.execute("INSERT INTO sellers (seller_id) VALUES ('LEFTOVER')")  # from an interrupted earlier try
    yield


def test_copies_everything_once(old_db):
    assert migrate.needed()
    counts = migrate.run(delay=0)
    assert counts == {"sellers": 2500, "keyword_cache": 1, "serper_cache": 1, "hunter_cache": 1, "pipeline_state": 1}
    s = db.query_one("SELECT * FROM sellers WHERE seller_id = 'S7'")
    assert s["contact_email"] == "ceo@s7.com" and s["website_score"] == 85 and s["discovered_at"]
    assert db.query_one("SELECT count(*) AS n FROM sellers WHERE seller_id = 'LEFTOVER'")["n"] == 0
    assert db.get_state("discovery") == {"status": "done"}
    assert db.get_state("migration")["status"] == "done"
    assert not migrate.needed()          # never runs a second time
    # the new database still works for the app
    db.execute("UPDATE sellers SET seller_domain = 'new.com' WHERE seller_id = 'S1'")


def test_not_needed_without_old_url(monkeypatch):
    monkeypatch.setattr(config, "OLD_DATABASE_URL", "")
    assert not migrate.needed()
    monkeypatch.setattr(config, "OLD_DATABASE_URL", config.DATABASE_URL)
    assert not migrate.needed()
