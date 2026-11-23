"""Find each seller's official website with Google results from the Serper API.

Follows "Brand Website Finding Strategy" (Nov 9, 2026):
- Search "{brand} official website" first; search the business name only when
  the brand search finds no verified site. Every result is checked against both names.
- A domain is accepted only with a score >= 85/100 (domain match + evidence).
- ~200 third-party sites (Amazon, Facebook, Yelp, ...) are never accepted,
  except when the domain exactly equals the name. Site-builder subdomains always rejected.
- Each unique name is searched once (cached), so re-runs and repeats cost nothing.
"""

import datetime as dt
import difflib
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests

from app import config, db, usage

log = logging.getLogger("website")

SERPER_URL = "https://google.serper.dev/search"

# ------------------------------------------------------------------ name cleaning
LEGAL_SUFFIXES = {
    "inc", "incorporated", "llc", "l l c", "ltd", "limited", "corp", "corporation", "co", "company",
    "gmbh", "holdings", "holding", "group", "plc", "lp", "llp", "pllc", "pc", "sa", "ag", "bv", "nv",
    "pty", "pvt", "srl", "sarl", "oy", "ab", "as", "kg", "spa", "intl", "international", "enterprises",
    "enterprise", "usa", "us", "america", "trading", "ventures",
}
# Only the "core" legal forms are stripped in one go for the first variant; the
# rest (usa, international, ...) are stripped progressively as extra variants.
CORE_SUFFIXES = {"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "co", "company",
                 "gmbh", "plc", "lp", "llp", "pllc", "pc", "sa", "ag", "bv", "nv", "pty", "pvt", "srl",
                 "sarl", "oy", "ab", "kg", "spa"}

AFFIXES = ["shop", "get", "try", "store", "official", "usa", "us", "hq", "buy", "the", "my", "go", "join",
           "hello", "we", "love", "drink", "eat", "wear", "use", "brand", "brands", "co", "inc", "online",
           "direct", "life", "home", "world", "global", "america", "products", "official", "site", "web"]

GLOBAL_TLDS = {"com", "net", "org", "io", "co"}
TWO_PART_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "me.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp", "co.in",
    "com.br", "com.mx", "co.za", "com.cn", "com.sg", "com.tr", "co.kr", "com.hk", "com.tw", "com.ar",
    "co.il", "com.my", "com.ph", "com.vn", "co.id", "com.co", "com.pe", "com.sa", "com.eg", "com.pk",
}

# Third-party sites that often outrank the real site. Matched on the domain's main label.
BLOCKED_LABELS = {
    # social and video
    "facebook", "fb", "instagram", "linkedin", "twitter", "x", "youtube", "youtu", "tiktok", "pinterest",
    "reddit", "linktr", "linktree", "snapchat", "tumblr", "threads", "discord", "telegram", "whatsapp",
    "vimeo", "twitch", "quora", "medium", "substack", "beacons", "bio", "lnk", "campsite", "taplink",
    # marketplaces and retailers
    "amazon", "amzn", "ebay", "walmart", "target", "etsy", "alibaba", "aliexpress", "temu", "flipkart",
    "sephora", "ulta", "bestbuy", "homedepot", "lowes", "costco", "wayfair", "kohls", "macys", "nordstrom",
    "chewy", "newegg", "overstock", "shein", "wish", "mercadolibre", "mercadolivre", "rakuten", "poshmark",
    "mercari", "depop", "faire", "samsclub", "cvs", "walgreens", "riteaid", "kroger", "staples", "officedepot",
    "zappos", "jcpenney", "dickssportinggoods", "academy", "bjs", "qvc", "hsn", "bedbathandbeyond",
    "michaels", "joann", "hobbylobby", "petco", "petsmart", "tractorsupply", "acehardware", "zulily",
    "groupon", "dhgate", "made-in-china", "indiamart", "tradeindia", "globalsources", "1688", "joom",
    "noon", "lazada", "shopee", "jd", "tmall", "bol", "otto", "zalando", "argos", "tesco", "asos",
    "iherb", "vitacost", "swansonvitamins", "gnc", "luckyvitamin", "bonanza", "storenvy", "bigcartel",
    # company data and directories
    "crunchbase", "zoominfo", "dnb", "dandb", "bloomberg", "opencorporates", "manta", "yellowpages",
    "yp", "bizapedia", "opengovus", "buzzfile", "corporationwiki", "rocketreach", "apollo", "owler",
    "cbinsights", "pitchbook", "signalhire", "lusha", "datanyze", "kompass", "hoovers", "chamberofcommerce",
    "bizjournals", "importyeti", "panjiva", "importgenius", "volza", "seair", "zaubacorp", "companieshouse",
    "find-and-update", "northdata", "sec", "edgar", "companiesmarketcap", "golden", "tracxn", "dealroom",
    "f6s", "angellist", "wellfound", "clutch", "goodfirms", "thomasnet", "alignable", "mapquest",
    "foursquare", "nextdoor", "angi", "houzz", "porch", "thumbtack", "superpages", "whitepages",
    "spokeo", "411", "cylex", "hotfrog", "brownbook", "merchantcircle", "local", "citysearch",
    "chamberorganizer", "loc8nearme", "birdeye", "bizbuysell", "allbiz", "trustedcompany",
    # reviews and listings
    "yelp", "bbb", "trustpilot", "glassdoor", "indeed", "tripadvisor", "g2", "capterra", "sitejabber",
    "reviews", "consumeraffairs", "resellerratings", "fakespot", "ziprecruiter", "comparably", "kununu",
    "producthunt", "getapp", "softwareadvice", "trustradius", "influenster", "slickdeals", "dealnews",
    "retailmenot", "knoji", "couponbirds", "dealspotr", "honey", "joinhoney", "wethrift", "couponfollow",
    "camelcamelcamel", "keepa", "junglescout", "helium10", "sellerapp", "marketplacepulse", "smartscout",
    "sellerratings", "sellercentral",
    # news and finance
    "forbes", "reuters", "cnbc", "yahoo", "prnewswire", "businesswire", "globenewswire", "nytimes",
    "wsj", "cnn", "bbc", "bloombergquint", "businessinsider", "marketwatch", "fortune", "inc", "entrepreneur",
    "techcrunch", "theverge", "wired", "usatoday", "foxnews", "nbcnews", "abcnews", "cbsnews", "apnews",
    "seekingalpha", "morningstar", "nasdaq", "nyse", "investing", "finviz", "macrotrends", "zacks",
    "buzzfeed", "huffpost", "nypost", "latimes", "washingtonpost", "theguardian", "independent",
    "dailymail", "people", "today", "goodhousekeeping", "allure", "vogue", "elle", "cosmopolitan",
    "wirecutter", "rtings", "tomsguide", "cnet", "pcmag", "engadget", "gizmodo", "mashable",
    # reference
    "wikipedia", "wikidata", "wikimedia", "fandom", "britannica", "wikiwand", "dbpedia", "imdb",
    "dictionary", "merriam-webster", "investopedia",
    # search, maps, app stores and others
    "google", "bing", "duckduckgo", "apple", "play", "microsoft", "github", "gitlab", "npmjs",
    "spotify", "soundcloud", "podcasts", "patreon", "kickstarter", "indiegogo", "gofundme",
    "eventbrite", "meetup", "scribd", "issuu", "slideshare", "pdf", "dropbox", "box",
}
# Domains whose own name could legitimately be a brand: these block only when not
# an exact name match (handled by the "exact match" exception anyway).
SITE_BUILDER_SUFFIXES = (
    "myshopify.com", "wixsite.com", "wordpress.com", "blogspot.com", "webflow.io", "squarespace.com",
    "weebly.com", "godaddysites.com", "square.site", "carrd.co", "github.io", "netlify.app",
    "vercel.app", "business.site", "ueniweb.com", "jimdosite.com", "mystrikingly.com", "strikingly.com",
    "bigcartel.com", "storenvy.com", "ecwid.com", "company.site", "wixstudio.io", "framer.website",
    "framer.ai", "webnode.com", "site123.me", "yolasite.com", "tumblr.com", "substack.com",
    "linktr.ee", "beacons.ai", "start.page", "bio.link", "mailchimpsites.com", "hubspotpagebuilder.com",
    "sellfy.store", "gumroad.com", "etsy.com", "faire.com", "amazon.com",
)
NON_COMMERCIAL_TLDS = {"gov", "edu", "mil", "int"}
APP_STORE_HOSTS = ("apps.apple.com", "play.google.com", "itunes.apple.com", "chrome.google.com",
                   "chromewebstore.google.com", "apps.microsoft.com")


def strip_accents(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def tokens(name):
    t = strip_accents(name or "").lower()
    t = t.replace("&", " and ").replace("+", " and ")
    t = re.sub(r"['’`´]", "", t)            # Joe's -> joes
    t = re.sub(r"[^a-z0-9]+", " ", t)
    words = t.split()
    if words and words[0] == "the" and len(words) > 1:
        words = words[1:]
    return words


def name_variants(name):
    """Compact forms of the name to compare against domains, strongest first.

    "Acme Holdings Ltd" -> ["acmeholdings", "acme"];
    "Ben & Jerry's"     -> ["benandjerrys", "benjerrys"].
    """
    words = tokens(name)
    while len(words) > 1 and words[-1] in CORE_SUFFIXES:
        words = words[:-1]
    variants = []

    def add(ws):
        compact = "".join(ws)
        if compact and compact not in variants:
            variants.append(compact)

    add(words)
    ws = list(words)
    while len(ws) > 1 and ws[-1] in LEGAL_SUFFIXES:
        ws = ws[:-1]
        add(ws)
    no_and = [w for w in words if w != "and"]
    if len(no_and) != len(words):
        add(no_and)
    return variants


def clean_key(name):
    v = name_variants(name)
    return v[0] if v else ""


def split_domain(host):
    """Return (registrable domain, main label, public suffix) for a hostname."""
    host = (host or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) < 2:
        return host, host, ""
    two = ".".join(parts[-2:])
    if two in TWO_PART_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:]), parts[-3], two
    return two, parts[-2], parts[-1]


# ------------------------------------------------------------------ scoring
def domain_match(variants, words, label):
    """Base score for how well a domain label matches the name."""
    if not variants or not label:
        return 0, None
    if label in variants:
        return 100, "exact"
    for v in variants:
        for a in AFFIXES:
            if label == a + v or label == v + a:
                return 92, "affix"
    core = [w for w in words if w not in CORE_SUFFIXES] or words
    if len(core) >= 2 and all(w in label for w in core):
        joined = "".join(core)
        if len(label) - len(joined) <= max(4, len(joined) // 2):
            return 85, "all_words"
    for v in variants:
        if len(v) >= 4 and difflib.SequenceMatcher(None, v, label).ratio() >= 0.9:
            return 78, "similar"
    if len(core) >= 2:
        acronym = "".join(w[0] for w in core)
        if label == acronym:
            return 70, "acronym"
    for v in variants:
        if len(v) >= 3 and v in label:
            return 65, "contains"
    return 0, None


def is_blocked(host, label, exact):
    host = (host or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if any(host == s or host.endswith("." + s) for s in SITE_BUILDER_SUFFIXES):
        # brand.myshopify.com etc. are never the brand's own website; amazon.com etc. still
        # pass the exact-name exception below via BLOCKED_LABELS logic.
        if not (exact and host.count(".") == 1):
            return True
    if any(host == s or host.endswith("." + s) for s in APP_STORE_HOSTS):
        return True
    if label in BLOCKED_LABELS and not exact:
        return True
    # Government, school and military sites are never a seller's own website.
    if host.split(".")[-1] in NON_COMMERCIAL_TLDS or any(f".{t}." in f".{host}" for t in NON_COMMERCIAL_TLDS):
        return True
    return False


def score_results(name, other_name, results, knowledge):
    """Score every result's domain against `name`. Returns candidates sorted best first."""
    variants = name_variants(name)
    words = tokens(name)
    if not variants:
        return []
    name_compact = variants[0]
    other_compact = clean_key(other_name) if other_name else ""
    kg_domain = None
    if knowledge and knowledge.get("website") and knowledge.get("title"):
        if clean_key(knowledge["title"]) in variants:
            kg_domain = split_domain(urlparse(knowledge["website"]).hostname or "")[0]

    best = {}
    for pos, r in enumerate(results, start=1):
        link = r.get("link") or ""
        host = urlparse(link).hostname or ""
        if not host:
            continue
        domain, label, suffix = split_domain(host)
        base, mtype = domain_match(variants, words, label)
        if base == 0 and domain != kg_domain:
            continue
        if is_blocked(host, label, exact=(mtype == "exact")):
            continue
        title_compact = "".join(tokens(r.get("title") or ""))
        text_compact = title_compact + "".join(tokens(r.get("snippet") or ""))
        score, evidence = base, [f"{mtype or 'knowledge panel'} domain match ({base})"]
        has_title = any(v in title_compact for v in variants if len(v) >= 3)
        if has_title:
            score += 10
            evidence.append("title has name (+10)")
        if other_compact and len(other_compact) >= 3 and other_compact in text_compact:
            score += 5
            evidence.append("mentions other name (+5)")
        kg = domain == kg_domain
        if kg:
            score = max(score + 15, 88)
            evidence.append("Google knowledge panel (+15)")
        if pos <= 3:
            score += 3
            evidence.append(f"rank #{pos} (+3)")
        score = min(score, 100)
        # Weak match types need real evidence; very short names need an exact domain or KG.
        passes_rules = True
        if mtype in ("acronym", "contains") and not (has_title or kg):
            passes_rules = False
        if len(name_compact) < 3 and not (mtype == "exact" or kg):
            passes_rules = False
        # 3-letter names (abp, qjz) are often someone else's acronym: an exact domain
        # also needs the name in the page title or Google's knowledge panel.
        if len(name_compact) == 3 and not (has_title or kg):
            passes_rules = False
        cand = {
            "domain": domain,
            "score": score,
            "match_type": mtype or "knowledge_panel",
            "evidence": "; ".join(evidence),
            "rank": pos,
            "global": suffix in GLOBAL_TLDS,
            "ok": passes_rules,
        }
        # Homepage of the matched domain, never a deep page.
        cand["url"] = f"https://www.{domain}"
        prev = best.get(domain)
        if prev is None or (cand["ok"], cand["score"]) > (prev["ok"], prev["score"]):
            best[domain] = cand
    return sorted(best.values(), key=lambda c: (-c["ok"], -c["score"], -c["global"], c["rank"]))


def pick(brand, business, searches, threshold, store=None):
    """Choose the website for one seller from the searches done so far.

    `searches` is a list of (results, knowledge) from the brand and/or business queries.
    Brand site wins whenever one is verified; else the business site.
    Returns (verified candidate or None, best unverified guess or None).
    """
    results, knowledge_by_name = [], {}
    seen = set()
    for res, kg in searches:
        for r in res:
            if r.get("link") not in seen:
                seen.add(r.get("link"))
                results.append(r)
        if kg and kg.get("title"):
            knowledge_by_name[clean_key(kg["title"])] = kg
    guess = None
    names = [("Brand name", brand, business), ("Seller name", store, business), ("Business name", business, brand)]
    seen_keys = set()
    for label, name, other in names:
        if not name or clean_key(name) in seen_keys:
            continue
        seen_keys.add(clean_key(name))
        kg = knowledge_by_name.get(clean_key(name))
        cands = score_results(name, other, results, kg)
        if cands:
            top = dict(cands[0], matched_on=label)
            if top["ok"] and top["score"] >= threshold:
                return top, None
            if guess is None or top["score"] > guess["score"]:
                guess = top
    return None, guess


# ------------------------------------------------------------------ Serper client
class SerperStop(Exception):
    """Invalid key or no credits left: stop the run instead of failing every name."""


class Serper:
    def __init__(self, key, country="us", concurrency=20, per_second=15, session=None, sleep=time.sleep):
        self.key = key
        self.country = country
        self.concurrency = concurrency
        self.per_second = per_second
        self.session = session or requests.Session()
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next = 0.0
        self.credits = 0

    def _throttle(self):
        with self._lock:
            now = time.monotonic()
            wait = self._next - now
            self._next = max(now, self._next) + 1.0 / max(self.per_second, 0.1)
        if wait > 0:
            self._sleep(wait)

    def search(self, name):
        body = {"q": f"{name} official website", "num": 10}
        if self.country:
            body["gl"] = self.country
        delay = 2
        for attempt in range(6):
            self._throttle()
            try:
                resp = self.session.post(SERPER_URL, json=body, timeout=30,
                                         headers={"X-API-KEY": self.key, "Content-Type": "application/json"})
            except requests.RequestException as exc:
                err = f"{type(exc).__name__}"
            else:
                if resp.status_code == 200:
                    data = resp.json()
                    with self._lock:
                        self.credits += data.get("credits", 1) or 1
                    usage.record("serper", data.get("credits", 1) or 1)
                    return {
                        "organic": [
                            {"title": r.get("title"), "link": r.get("link"), "snippet": r.get("snippet")}
                            for r in (data.get("organic") or [])[:10]
                        ],
                        "knowledge": {k: (data.get("knowledgeGraph") or {}).get(k) for k in ("title", "website")}
                        if data.get("knowledgeGraph") else None,
                    }
                text = resp.text[:300]
                if resp.status_code in (401, 403):
                    raise SerperStop(f"Serper rejected the API key (HTTP {resp.status_code}). Check SERPER_API_KEY in Railway.")
                if resp.status_code in (400, 402) and "credit" in text.lower():
                    raise SerperStop(f"Serper says the account is out of credits: {text}")
                if resp.status_code not in (429, 500, 502, 503, 504):
                    raise RuntimeError(f"Serper HTTP {resp.status_code}: {text}")
                err = f"HTTP {resp.status_code}"
            if attempt == 5:
                raise RuntimeError(f"Serper failed after retries ({err})")
            self._sleep(delay)
            delay = min(delay * 2, 60)


# ------------------------------------------------------------------ runner
DEFAULT_STATE = {"mode": "running", "test_size": config.WEBSITE_TEST_SIZE, "test_checked": 0, "credits_used": 0,
                 "last_error": None, "last_error_at": None}


def auto_resume_due(state):
    """True when the API paused the run (no credits / key error) long enough ago to retry."""
    if not state.get("auto_paused") or not state.get("last_error_at"):
        return False
    since = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(state["last_error_at"])
    return since >= dt.timedelta(minutes=config.AUTO_RESUME_MINUTES)


def get_state():
    state = dict(DEFAULT_STATE)
    state.update(db.get_state("websites") or {})
    return state


def eligible_sql():
    # Step 3 of the funnel: only leads that Keepa enrichment found products for (step 2).
    return "website_status IS NULL AND status = 'enriched'"


class WebsiteFinder:
    def __init__(self, serper):
        self.serper = serper
        self.stop_event = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=max(1, serper.concurrency), thread_name_prefix="serper")
        self.status = "starting"

    def cached(self, keys):
        if not keys:
            return {}
        rows = db.query("SELECT name_key, results FROM serper_cache WHERE name_key = ANY(%s)", (list(keys),))
        return {r["name_key"]: r["results"] for r in rows}

    def fetch(self, names):
        """Search each unique name once. Returns {name_key: result}."""
        by_key = {}
        for n in names:
            k = clean_key(n)
            if k and k not in by_key:
                by_key[k] = n
        found = self.cached(by_key)
        missing = {k: n for k, n in by_key.items() if k not in found}
        if missing:
            futures = {k: self.pool.submit(self.serper.search, n) for k, n in missing.items()}
            stop = None
            for k, fut in futures.items():
                try:
                    res = fut.result()
                except SerperStop as exc:
                    stop = exc
                    continue
                except Exception as exc:  # this name only; retried on the next pass
                    log.warning("Serper search failed for %r: %s", missing[k], exc)
                    continue
                found[k] = res
                db.execute(
                    """INSERT INTO serper_cache (name_key, query, results, fetched_at) VALUES (%s, %s, %s, now())
                       ON CONFLICT (name_key) DO UPDATE SET results = EXCLUDED.results, fetched_at = now()""",
                    (k, missing[k], db.jsonb(res)),
                )
            if stop:
                raise stop
        return found

    def process(self, rows, threshold):
        def names(row):
            brand = row["top_brand"] if row.get("top_brand") and not _generic(row["top_brand"]) else row.get("seller_name")
            business = row.get("business_name")
            if business and brand and clean_key(business) == clean_key(brand):
                business = None
            return (brand or "").strip() or None, (business or "").strip() or None, (row.get("seller_name") or "").strip() or None

        rows = [dict(r, _names=names(r)) for r in rows]
        # Pass 1: brand searches (or business, when a row has no brand).
        first = {}
        for r in rows:
            brand, business, _store = r["_names"]
            q = brand or business
            if q:
                first[r["seller_id"]] = q
            if config.WEBSITE_ALWAYS_BOTH and brand and business:
                first[r["seller_id"] + "|b"] = business
        results = self.fetch(set(first.values()))

        outcome, need_business = {}, []
        for r in rows:
            brand, business, store = r["_names"]
            q = first.get(r["seller_id"])
            if not q:
                outcome[r["seller_id"]] = ("no_name", None, None)
                continue
            if clean_key(q) not in results:
                outcome[r["seller_id"]] = ("error", None, None)
                continue
            searches = [_as_search(results[clean_key(q)])]
            if config.WEBSITE_ALWAYS_BOTH and business and clean_key(business) in results:
                searches.append(_as_search(results[clean_key(business)]))
            verified, guess = pick(brand, business, searches, threshold, store)
            if verified:
                outcome[r["seller_id"]] = ("found", verified, None)
            elif business and q != business and not config.WEBSITE_ALWAYS_BOTH:
                need_business.append((r, searches, guess))
            else:
                outcome[r["seller_id"]] = ("no_match", None, guess)

        # Pass 2: business-name searches for rows the brand search couldn't verify.
        if need_business:
            more = self.fetch({r["_names"][1] for r, _, _ in need_business})
            for r, searches, guess in need_business:
                brand, business, store = r["_names"]
                if clean_key(business) not in more:
                    outcome[r["seller_id"]] = ("error", None, guess)
                    continue
                verified, guess2 = pick(brand, business, searches + [_as_search(more[clean_key(business)])], threshold, store)
                best_guess = guess2 if (guess2 and (not guess or guess2["score"] > guess["score"])) else guess
                outcome[r["seller_id"]] = ("found", verified, None) if verified else ("no_match", None, best_guess)

        for r in rows:
            status, verified, guess = outcome[r["seller_id"]]
            c = verified or guess or {}
            if status == "error":
                db.execute("""UPDATE sellers SET website_attempts = website_attempts + 1,
                              website_status = CASE WHEN website_attempts + 1 >= 3 THEN 'error' ELSE NULL END
                              WHERE seller_id = %s""", (r["seller_id"],))
                continue
            db.execute(
                """UPDATE sellers SET
                     website_status = %(status)s, website_url = %(url)s, website_domain = %(domain)s,
                     website_score = %(score)s, website_match_type = %(mtype)s, website_matched_on = %(on)s,
                     website_evidence = %(evidence)s, website_checked_at = now(),
                     seller_domain = CASE WHEN %(status)s = 'found' AND domain_status IS NULL
                                          THEN %(domain)s ELSE seller_domain END,
                     domain_by     = CASE WHEN %(status)s = 'found' AND domain_status IS NULL
                                          THEN 'Serper (auto)' ELSE domain_by END,
                     domain_at     = CASE WHEN %(status)s = 'found' AND domain_status IS NULL
                                          THEN now() ELSE domain_at END,
                     domain_status = CASE WHEN %(status)s = 'found' AND domain_status IS NULL
                                          THEN 'found' ELSE domain_status END
                   WHERE seller_id = %(sid)s""",
                {"status": status, "url": c.get("url"), "domain": c.get("domain"), "score": c.get("score"),
                 "mtype": c.get("match_type"), "on": c.get("matched_on"), "evidence": c.get("evidence"),
                 "sid": r["seller_id"]},
            )
        return outcome

    def run_forever(self):
        log.info("Website finder started")
        while not self.stop_event.is_set():
            try:
                state = get_state()
                if state["mode"] == "paused" and auto_resume_due(state):
                    # Paused by the API itself (no credits): try again, so buying credits is enough.
                    log.info("Retrying after an automatic pause: %s", state.get("last_error"))
                    state.update(mode="running")
                    db.set_state("websites", state)
                if state["mode"] in ("paused", "test_done"):
                    self.status = state["mode"]
                    self.stop_event.wait(10)
                    continue
                limit = config.WEBSITE_BATCH
                if state["mode"] == "test":
                    limit = min(limit, state["test_size"] - state["test_checked"])
                    if limit <= 0:
                        state["mode"] = "test_done"
                        db.set_state("websites", state)
                        continue
                rows = db.query(
                    f"""SELECT seller_id, seller_name, business_name, top_brand FROM sellers
                        WHERE {eligible_sql()}
                        ORDER BY processed_at DESC NULLS LAST
                        LIMIT %s""",
                    (limit,),
                )
                if not rows:
                    self.status = "waiting for sellers"
                    self.stop_event.wait(60)
                    continue
                self.status = "running"
                before = self.serper.credits
                try:
                    out = self.process(rows, config.WEBSITE_MIN_SCORE)
                except SerperStop as exc:
                    state = get_state()
                    state.update(mode="paused", auto_paused=True, last_error=str(exc),
                                 last_error_at=dt.datetime.now(dt.timezone.utc).isoformat())
                    state["credits_used"] += self.serper.credits - before
                    db.set_state("websites", state)
                    log.error("Website finder paused: %s", exc)
                    continue
                state = get_state()  # re-read: the dashboard may have changed the mode meanwhile
                state["credits_used"] += self.serper.credits - before
                if state["mode"] == "test":
                    state["test_checked"] += len(rows)
                    if state["test_checked"] >= state["test_size"]:
                        state["mode"] = "test_done"
                db.set_state("websites", state)
                found = sum(1 for v in out.values() if v[0] == "found")
                log.info("Websites: %s checked, %s found, %s credits", len(rows), found,
                         self.serper.credits - before)
            except Exception as exc:
                log.exception("Website finder step failed")
                try:
                    state = get_state()
                    state.update(last_error=str(exc)[:500], last_error_at=dt.datetime.now(dt.timezone.utc).isoformat())
                    db.set_state("websites", state)
                except Exception:
                    pass
                self.stop_event.wait(30)


def _as_search(cached):
    return cached.get("organic") or [], cached.get("knowledge")


def _generic(brand):
    from app.worker import is_generic
    return is_generic(brand)
