"""The easy browsing views for the Supabase Table Editor."""

import os

import pytest

os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", ""))
if not os.environ["DATABASE_URL"]:
    pytest.skip("TEST_DATABASE_URL not set", allow_module_level=True)

from app import db  # noqa: E402


def test_views():
    db.init_schema()
    db.execute("TRUNCATE sellers")
    db.execute("""INSERT INTO sellers (seller_id, status, seller_name, seller_domain, domain_status, domain_by,
                    email_status, contact_email, contact_role, website_status) VALUES
        ('A', 'enriched', 'Acme', 'acme.com', 'found', 'Serper (auto)', 'found', 'ceo@acme.com',
         'CEO / founder / owner', 'found'),
        ('B', 'enriched', 'Bee', NULL, NULL, NULL, NULL, NULL, NULL, 'no_match'),
        ('C', 'discovered', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)""")
    leads = {r["seller_id"]: r for r in db.query("SELECT * FROM v_leads")}
    assert leads["A"]["lead_stage"] == "4. Enriched (Keepa products)" and leads["A"]["email_result"] == "CEO / founder / owner"
    assert leads["B"]["website_source"] == "Serper: no verified match"
    assert leads["B"]["email_result"] == "Needs a website first"
    assert [r["seller_id"] for r in db.query("SELECT seller_id FROM v_enriched_leads ORDER BY 1")] == ["A", "B"]
    assert [r["seller_id"] for r in db.query("SELECT seller_id FROM v_leads_with_email")] == ["A"]
    assert [r["seller_id"] for r in db.query("SELECT seller_id FROM v_leads_need_website")] == ["B"]
    guide = {(r["column_name"], r["value_to_filter"]): r["sellers"] for r in db.query("SELECT * FROM v_guide")}
    assert guide[("status", "enriched")] == 2 and guide[("status", "discovered")] == 1
    assert guide[("website_status", "(empty)")] == 1 and guide[("email_status", "found")] == 1
    db.init_schema()  # rebuilding on every start works
