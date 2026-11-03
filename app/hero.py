"""Hero keyword: the search phrase most shoppers would type to find a product."""

import logging
import re
import time

import requests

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


class HeroKeyword:
    def __init__(self, api_key, model, session=None):
        self.api_key = api_key
        self.model = model
        self.session = session or requests.Session()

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
        last_error = None
        for attempt in range(4):
            try:
                resp = self.session.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=body,
                    timeout=60,
                )
            except requests.RequestException as exc:
                last_error = str(exc)
                time.sleep(2 ** (attempt + 1))
                continue
            if resp.status_code == 200:
                text = resp.json()["choices"][0]["message"]["content"]
                return clean_keyword(text, brand)
            last_error = f"OpenAI HTTP {resp.status_code}: {resp.text[:300]}"
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** (attempt + 2))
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
