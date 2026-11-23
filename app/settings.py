"""Settings that can be changed on the dashboard (stored in pipeline_state 'settings').

Railway variables still set the starting values; a value saved on the dashboard wins.
The worker reads these settings every minute, so changes apply without a redeploy.
"""

import logging

from app import config, db

log = logging.getLogger("settings")

# key: (type, min, max, label, help)
FIELDS = {
    "SHARE_ENRICHMENT": (int, 0, 100, "Keepa tokens: enrichment share",
                         "Relative share of Keepa tokens for step 2 (best product)."),
    "SHARE_DETAILS": (int, 0, 100, "Keepa tokens: seller details share",
                      "Relative share for step 1 (name, address, brand)."),
    "SHARE_DISCOVERY": (int, 0, 100, "Keepa tokens: discovery share",
                        "Relative share for search profiles (finding new sellers). Unused shares go to the others."),
    "WEBSITE_MIN_SCORE": (int, 60, 100, "Website match strictness (score)",
                          "Serper websites are accepted at this score or higher. 95 = exact names only, 80 = looser."),
    "EMAIL_ALLOW_GENERIC": (bool, None, None, "Use general inboxes",
                            "When no decision maker is found, use info@ / sales@ style inboxes."),
    "AI_FOR_ALL": (bool, None, None, "Keyword + competitors for every enriched lead",
                   "Off: only for leads whose email was found (end of the funnel)."),
    "OPENAI_MODEL": (str, None, None, "ChatGPT model", "For hero keywords and competitors, e.g. gpt-4.1-mini or gpt-4.1."),
}
DEFAULTS = {k: getattr(config, k) for k in FIELDS}


def _coerce(key, value):
    kind, lo, hi, *_ = FIELDS[key]
    if kind is bool:
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if kind is int:
        v = int(value)
        if v < lo or v > hi:
            raise ValueError(f"{FIELDS[key][3]} must be between {lo} and {hi}")
        return v
    v = str(value).strip()
    if not v or len(v) > 60:
        raise ValueError(f"{FIELDS[key][3]} can't be empty")
    return v


def saved():
    return db.get_state("settings") or {}


def apply():
    """Copy saved dashboard settings onto the running config."""
    values = dict(DEFAULTS)
    for k, v in saved().items():
        if k in FIELDS:
            try:
                values[k] = _coerce(k, v)
            except (ValueError, TypeError):
                pass
    for k, v in values.items():
        setattr(config, k, v)
    return values


def update(changes):
    """Validate and save; raises ValueError with a readable message."""
    current = saved()
    for k, v in changes.items():
        if k not in FIELDS:
            raise ValueError(f"Unknown setting {k}")
        current[k] = DEFAULTS[k] if v is None else _coerce(k, v)
    if sum(int(current.get(k, DEFAULTS[k])) for k in ("SHARE_ENRICHMENT", "SHARE_DETAILS", "SHARE_DISCOVERY")) <= 0:
        raise ValueError("At least one Keepa share must be above 0")
    db.set_state("settings", current)
    return apply()


def describe():
    values = {k: getattr(config, k) for k in FIELDS}
    return [{"key": k, "label": f[3], "help": f[4], "type": f[0].__name__, "min": f[1], "max": f[2],
             "value": values[k], "default": DEFAULTS[k]} for k, f in FIELDS.items()]


def loop(stop_event):
    while not stop_event.is_set():
        try:
            apply()
        except Exception as exc:
            log.warning("Couldn't load dashboard settings: %s", exc)
        stop_event.wait(60)
