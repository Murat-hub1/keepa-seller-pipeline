"""Hero keyword: the search phrase most shoppers would type to find a product."""

import json
import logging
import re
import time

import requests

from app import usage

log = logging.getLogger("hero")

PROMPT = """Product title: {title}
Brand: {brand}
Amazon category: {category}

Write the hero keyword for this product: the short search phrase (2 to 5 words)
that most shoppers would type into Amazon search to find this kind of product.

Rules:
- No brand names.
- Lowercase, no punctuation, no quotes.
- Keep words that say what the product is or what it is for
  (for example "boat trailer winch stand", "heart felt letter board").
- Leave out sizes, colors, pack counts and model numbers unless shoppers
  would really search with them.

Reply with the keyword only."""


COMPETITOR_PROMPT = """Product title: {title}
Seller's brand: {brand}
Amazon category: {category}

1. hero_keyword: the short search phrase (2 to 5 words) most shoppers would type into
   Amazon US search to find this kind of product. No brand names, lowercase, no
   punctuation. Keep words that say what the product is or is for. Leave out sizes,
   colors, pack counts and model numbers unless shoppers really search with them.
2. competitors: the 2 brands, other than the seller's brand, that most often show up
   at the top of Amazon US results for that keyword. Real brand names only, as written
   on Amazon. Not "Generic", not a store or marketplace name.

Reply as JSON: {{"hero_keyword": "...", "competitors": ["Brand A", "Brand B"]}}"""

GENERIC = {"generic", "unbranded", "unknown", "no brand", "none", "n a", "amazon", "various"}


class AIStop(Exception):
    """Bad key or no credit: pause step 5 instead of failing every lead."""


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


class HeroKeyword:
    def __init__(self, api_key, model=None, session=None):
        self.api_key = api_key
        self._model = model          # None: follow config.OPENAI_MODEL (changeable on the dashboard)
        self.session = session or requests.Session()

    @property
    def model(self):
        from app import config
        return self._model or config.OPENAI_MODEL

    def keyword(self, title, brand, category):
        if not self.api_key:
            raise RuntimeError("OPENAI_API_KEY is not set")
        prompt = PROMPT.format(title=title or "", brand=brand or "unknown", category=category or "unknown")
        body = {
            "model": self.model,
            "temperature": 0.2,
            "max_tokens": 30,
            "messages": [
                {"role": "system", "content": "You are an Amazon search expert."},
                {"role": "user", "content": prompt},
            ],
        }
        return clean_keyword(self._chat(body), brand)

    def keyword_and_competitors(self, title, brand, category):
        """Step 5: hero keyword + the 2 competitor brands shoppers see for it on Amazon US."""
        if not self.api_key:
            raise AIStop("OPENAI_API_KEY is not set")
        prompt = COMPETITOR_PROMPT.format(title=title or "", brand=brand or "unknown",
                                          category=category or "unknown")
        body = {
            "model": self.model,
            "temperature": 0.2,
            "max_tokens": 120,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": "You are an Amazon US marketplace expert. Reply with JSON only."},
                {"role": "user", "content": prompt},
            ],
        }
        text = self._chat(body)
        try:
            data = json.loads(text)
        except ValueError:
            raise RuntimeError(f"ChatGPT didn't return JSON: {text[:200]!r}")
        keyword = clean_keyword(str(data.get("hero_keyword") or ""), brand)
        own = _norm(brand)
        competitors, seen = [], {own}
        for c in data.get("competitors") or []:
            c = re.sub(r"\s+", " ", str(c or "")).strip(" .\"'")
            n = _norm(c)
            if not c or not n or n in seen or n in GENERIC or (own and (own in n or n in own)):
                continue
            seen.add(n)
            competitors.append(c[:80])
        competitors += [None, None]
        return keyword, competitors[0], competitors[1]

    def _chat(self, body):
        last_error = None
        for attempt in range(5):
            try:
                resp = self.session.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=body,
                    timeout=60,
                )
            except requests.RequestException as exc:
                last_error = type(exc).__name__
                time.sleep(2 ** (attempt + 1))
                continue
            if resp.status_code == 200:
                body = resp.json()
                usage.record("openai", (body.get("usage") or {}).get("total_tokens", 0))
                return body["choices"][0]["message"]["content"]
            usage.record("openai", 0, ok=False)
            last_error = f"OpenAI HTTP {resp.status_code}: {resp.text[:300]}"
            low = resp.text.lower()
            if resp.status_code == 401:
                raise AIStop("OpenAI rejected the API key (HTTP 401). Check OPENAI_API_KEY in Railway.")
            if "insufficient_quota" in low or "billing" in low:
                raise AIStop(f"OpenAI account is out of credit: {resp.text[:200]}")
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(min(2 ** (attempt + 2), 60))
                continue
            break
        raise RuntimeError(last_error or "OpenAI request failed")


def clean_keyword(text, brand=None):
    kw = (text or "").strip().splitlines()[0] if text and text.strip() else ""
    kw = kw.lower()
    kw = re.sub(r"^(hero keyword|keyword)\s*:\s*", "", kw)
    kw = re.sub(r"[^a-z0-9 &'-]+", " ", kw)
    if brand:
        b = brand.lower().strip()
        if b and b not in ("generic",):
            kw = kw.replace(b, " ")
    kw = re.sub(r"\s+", " ", kw).strip(" -'&")
    if not kw:
        raise RuntimeError(f"Empty keyword from model: {text!r}")
    return kw
