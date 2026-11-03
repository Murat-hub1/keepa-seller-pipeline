# keepa-seller-pipeline

Finds US Amazon sellers on Keepa, enriches each one (best product, hero keyword,
2 competitor brands), stores everything in Railway Postgres, and serves a
Dashboard + Domain Finder page. Runs 24/7 on Railway.

## How it works

One process (`python main.py`) runs two things:

1. **Worker** that shares Keepa tokens between three stages (default 70/20/10):
   - **Enrichment (70%)**: Product Finder for the seller's best-selling product
     → OpenAI writes a hero keyword → Keepa search → first 2 other brands in the
     top 20 = Competitor 1 and 2, plus the seller's own position.
   - **Seller details (20%)**: name, business, address, phone, email, brand, ratings.
   - **Discovery (10%)**: Seller Finder, one query per 365-day ratings value
     (0–100). Groups over Keepa's 10,000-result cap are split by Buy Box % and
     then by tracking date. Runs again every 7 days.
   Before every Keepa call it waits only until enough tokens have refilled.
2. **Web page** at the Railway domain:
   - `/` Dashboard: health, totals, daily table, CSV downloads
   - `/#domains` Domain Finder: one seller at a time for the team to add websites

## Railway variables

| Variable | Value |
|---|---|
| `KEEPA_API_KEY` | Keepa key |
| `OPENAI_API_KEY` | OpenAI key |
| `DATABASE_URL` | reference: `${{Postgres.DATABASE_URL}}` |

Optional: `OPENAI_MODEL` (default `gpt-4.1-mini`), `SHARE_ENRICHMENT`,
`SHARE_DETAILS`, `SHARE_DISCOVERY`, `BUY_BOX_MIN` (90), `RATINGS_365_MAX`
(100), `REQUIRE_BRAND` (true). See `app/config.py` for all settings.
There is no daily limit: the worker runs as fast as Keepa tokens refill.

## Seller persona

| # | Persona | How it's applied |
|---|---|---|
| 1 | Amazon.com sellers | `KEEPA_DOMAIN=1` |
| 2 | US business address | `addressCountry: ["us"]` |
| 3 | A brand | Buy Box ≥ 90%, and sellers whose Keepa brands are all "Generic" are skipped (`not_brand`) |
| 4 | Buy Box over 90% | `buyBoxNewOwnershipRate_gte: 90` |
| 5 | Revenue $0–50k/month | No Keepa filter; covered by #6 |
| 6 | Up to 100 ratings in the last 365 days | `ratingCount365` 0–100 |

Changing any filter makes discovery run again automatically on the next start.

Tables are created automatically on start.

## Tables

- `sellers`: one row per seller. `status` is `discovered` → `detailed` →
  `enriched` (or `no_products`, `failed`, `not_found`, `not_brand`).
- `keyword_cache`: saved Keepa search results per hero keyword.
- `pipeline_state`: discovery progress and the worker heartbeat.

## Useful SQL (Railway → Postgres → Data → Query)

```sql
select status, count(*) from sellers group by status;

select seller_name, business_name, seller_domain
from sellers where domain_status = 'found';
```

## Files

- `main.py`: entry point
- `app/config.py`: filters and settings
- `app/worker.py`: the three stages and the token scheduler
- `app/keepa.py`: Keepa client and token pacing
- `app/hero.py`: hero keyword via OpenAI
- `app/web.py`, `app/static/index.html`: Dashboard and Domain Finder
- `tests/`: tests with a fake Keepa (`TEST_DATABASE_URL=... pytest`)
