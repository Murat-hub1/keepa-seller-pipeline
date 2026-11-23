# keepa-seller-pipeline

Finds US Amazon sellers on Keepa, enriches each one (best product, hero keyword,
2 competitor brands), stores everything in Railway Postgres, and serves a
Dashboard + Domain Finder page. Runs 24/7 on Railway.

## Funnel order

1. **Keepa**: discovery with **search profiles** (saved Seller Finder filter combinations,
   rotated automatically, `app/discovery.py`) + seller details.
2. **Keepa**: enrichment, best-selling product (Product Finder + product data, ~14 tokens).
3. **Serper**: website, only for enriched leads.
4. **Hunter**: email (decision maker, else general inbox), only for enriched leads with a website.
5. **ChatGPT**: hero keyword + 2 competitor brands, only for leads whose email was found
   (`AI_FOR_ALL=true` for every enriched lead). `app/ai.py`.

No test batches; parallel Keepa lanes grow by themselves when the Keepa plan grows.
Token split default 85% enrichment / 10% details / 5% discovery.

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
   Sellers are processed in parallel lanes, one per ~20 Keepa tokens/min
   (auto; override with `WORKER_THREADS`), so a bigger Keepa plan is used fully.
2. **Website finder** (Serper, runs alongside, uses Serper credits not Keepa
   tokens): searches `{brand} official website`, then the business name if no
   verified site; scores each domain out of 100 (exact name 100, shop/get/try
   affix 92, all words 85, near-spelling 78, acronym 70, contains 65, plus
   evidence) and accepts 85+. Amazon, social, directories and site-builder
   subdomains are never accepted. Each unique name is searched once (cached in
   `serper_cache`). Verified sites fill `seller_domain` (domain_by
   `Serper (auto)`) unless the team already answered. Starts with a 200-seller
   test batch, then waits for **Run all** on the dashboard.
3. **Email finder** (Hunter.io Domain Search, uses Hunter searches): for every
   enriched seller (Total leads processed) with a website, one email per domain:
   the decision maker (CEO/founder/owner/president), otherwise an info@-style inbox (`EMAIL_ALLOW_GENERIC=false` for decision makers
   only). Other executives and staff are never picked. With `EMAIL_COMPANY_SEARCH=true`
   (off by default), enriched leads with no verified website from Serper are
   searched by company name (brand, then business name);
   Hunter's website is kept only if it passes the website finder's 85+ name check. One search per
   domain (two for big companies), cached in `hunter_cache`. Starts with a
   100-website test batch, then waits for **Run all** on the dashboard.
4. **Web page** at the Railway domain:
   - `/` Dashboard: health, totals, daily table, CSV downloads
   - `/#domains` Domain Finder: one seller at a time for the team to add websites

## Railway variables

| Variable | Value |
|---|---|
| `KEEPA_API_KEY` | Keepa key |
| `OPENAI_API_KEY` | OpenAI key |
| `DATABASE_URL` | reference: `${{Postgres.DATABASE_URL}}` |
| `SERPER_API_KEY` | Serper key (any capitalisation, e.g. `serper_API_key`) |
| `HUNTER_API_KEY` | Hunter.io key |

Optional: `OPENAI_MODEL` (default `gpt-4.1-mini`), `SHARE_ENRICHMENT`,
`SHARE_DETAILS`, `SHARE_DISCOVERY`, `BUY_BOX_MIN` (90), `RATINGS_365_MAX`
(100), `REQUIRE_BRAND` (true), `WEBSITE_MIN_SCORE` (85; 95 = exact domains only),
`SERPER_COUNTRY` (us), `SERPER_PER_SECOND` (15), `SERPER_CONCURRENCY` (20),
`WEBSITE_ALWAYS_BOTH` (false). See `app/config.py` for all settings.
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
- `app/website.py`: website finder (Serper search, scoring, blocklist)
- `app/emails.py`: email finder (Hunter Domain Search, picking one email per domain)
- `app/web.py`, `app/static/index.html`: Dashboard and Domain Finder
- `tests/`: tests with a fake Keepa (`TEST_DATABASE_URL=... pytest`)

## Moving the database to Supabase

1. Supabase → **Connect** → **Session pooler** → copy the URI, put in the password.
2. Railway app service → Variables:
   `OLD_DATABASE_URL` = `${{Postgres.DATABASE_URL}}` and `DATABASE_URL` = the Supabase URI.
3. On the next start the app copies every table (`app/migrate.py`), checks row counts,
   records `migration` in `pipeline_state` and then starts the worker. It runs once.
4. After a few days of normal running, delete `OLD_DATABASE_URL` and the Railway Postgres.

## Browsing in Supabase

Table Editor → views (rebuilt on every start, read-only):
- `v_guide`: every value of each status column, what it means, how many sellers have it.
- `v_leads`: all sellers with easy column names and plain-language stages.
- `v_enriched_leads`, `v_leads_with_email`, `v_leads_need_website`: ready-made filters.

## Search profiles (Discovery tab)

- Each profile = Keepa filters (country, Buy Box %, storefront size, extra JSON filters)
  + a ratings range (365-day or lifetime). Profiles take turns; "Run now" puts one next.
- Groups over Keepa's 10,000-per-query cap are split: ratings range in halves, then single
  Buy Box values, then tracking-date halves. Progress is saved in `search_runs.state`.
- Sellers are unique by seller ID (primary key); each is credited to the first profile that
  found it (`sellers.source_profile_id`). Per-profile counts show which filters find new sellers.
- A profile with 0 new sellers in 3 runs in a row switches itself off.
- "Funnel" off = sellers are only collected (`sellers.in_funnel = false`), not enriched.

## Dashboard tabs

Dashboard (funnel, charts, success rates, status per step), Discovery (profiles, runs),
Sellers (search, filters, sorting, pagination, CSV export by range / filters / columns),
API usage (Keepa + Hunter balances, daily usage of all four APIs), Settings (token split,
website strictness, generic inboxes, ChatGPT scope and model; stored in `pipeline_state`).
The manual Domain Finder was removed; its saved websites are kept.
