"""Allowlist for widget-supplied conversation metadata (PR-4).

The widget may set only attribution/landing fields. Everything that affects
routing, identity or billing — client_ip, site, engaged_agent_id,
sticky_agent_id and the pipeline's own state keys — is written by the server
only. Before PR-4 the client's values were merged first and server values
added with setdefault, so a client could pin its own client_ip or
engaged_agent_id. This drops anything outside the allowlist at ingress.
"""

from __future__ import annotations

import re

# Exact keys the widget may send: what bbc-widget/src/utm.ts captures (the
# page, the referrer, every platform's click id, the Analytics client id) and
# the visitor id. The server reads each of them: the CRM's utm block takes
# google_analytics_client_id and kayak_click_id, the source fallback reads
# msclkid (bing) and kayak_click_id / kclid. Dropping them at ingress lost
# that attribution without a word.
# gbraid and wbraid (Google's click ids where gclid is not set: Apple devices
# and apps) and oppref (ChatGPT's ad click) were added on 8 Dec 2026, when the
# widget started reading them as the site does. The CRM lead API sends gbraid
# and wbraid on (crm_leads_api._MARKETING_KEYS); oppref stays on the
# conversation until the CRM says it takes it and by which name.
_ALLOWED_EXACT = frozenset({
    "page_url", "page_path", "referrer", "visitor_id",
    "gclid", "gbraid", "wbraid", "fbclid", "msclkid", "ttclid", "kayak_click_id", "kclid", "skyscanner_click_id",
    "oppref", "google_analytics_client_id",
})
# Prefixes the widget may send (utm_source, landing_city, …).
_ALLOWED_PREFIXES = ("utm_", "landing_")
# The campaign tags as the lead records them, the site's rule (its attribution.ts
# cleanUtm): a "+" read as a space (a link that encoded its space twice), runs of
# spaces as one, trimmed; the source and the medium lower-cased, as every ad
# platform names them. In 7 days to 7 Dec 2026, 726 BBC and 442 BCT sessions came
# with utm_source and utm_medium "google " (a trailing space in the Google tag).
# The site cleaned it on its lead; the chat's lead kept "google " beside
# "google". It is cleaned here because every way the tags reach the chat meets
# here: the widget's read of the address, the PostHog session's word
# (bbc-widget utm.ts sessionSource) and the CRM block, which reads the
# conversation. Other utm_ keys and every click id are kept as they came.
_TAG_CASE = {"utm_source": True, "utm_medium": True,
             "utm_campaign": False, "utm_term": False, "utm_content": False}
_SPACES = re.compile(r"\s+")
# Every allowed value is a string the widget took from the page. Anything else
# (an object, a list, a megabyte) is not attribution and never reaches the
# conversation row, the panel or the CRM.
# "en-AU", "es-419", "pt-BR"; "Australia/Adelaide", "America/Argentina/Buenos_Aires".
_BROWSER_LANG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,4}){0,2}")
_TIME_ZONE = re.compile(r"[A-Za-z]+(?:/[A-Za-z0-9_+\-]+){1,2}")
_MAX_KEY = 64
_MAX_VALUE = 2048  # a page URL or a referrer can be long; nothing else comes close
_MAX_KEYS = 50     # attribution keys; the validated keys below come on top
# gen 3's band of the visit and the reasons a card opens the chat with (proactive_decider.gen3_band and WHY_WORDS:
# tests/test_proactive_decider.py keeps the lists the same).
_GEN3_BANDS = frozenset({"low", "medium", "high"})
_OPENED_WHY = frozenset({"warming_up", "paid_fast", "stalled_form", "leaving_soon", "high_intent", "other"})
_POSTHOG_ID = re.compile(r"[0-9A-Za-z-]{16,64}")
_SOURCE_VIA = frozenset({"posthog", "direct"})
# The visit as buybusinessclass.com names it (window.bbcVisit; bbc-widget/src/siteSignals.ts readSiteVisit, the same
# two shapes): its random id, and the reference the visitor sees, with an agent's code after that agent's page.
_SITE_SUID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
_SITE_REF = re.compile(r"BBC-[2-9A-HJKMNP-TV-Z]{6}(?:-[2-9A-HJKMNP-TV-Z]{2,3})?")

# What the site says the page is (bbc-signals.astro, window.bbcPage.page_type): one word of
# bbc-widget/src/siteSignals.ts PAGE_TYPES, the same list.
_PAGE_TYPES = frozenset({
    "home", "route", "destination", "origin", "airline", "deals", "search",
    "flight", "quote", "thank_you", "blog", "about", "legal", "other",
})

# What the visitor did on the site before the chat (siteSignals.ts activityLine): up to 12 tokens
# joined by ';', at most 300 characters, each one of the widget's fixed shapes (activityToken). The
# shapes hold codes, dates, small numbers and fixed words only, so nothing the visitor typed can
# ride the line; a single token outside them drops the whole line.
_FIELD_KIND = (
    r"(?:name|email|phone|origin|destination|dates|passengers|cabin|trip_type|message"
    r"|consent|captcha|other)"
)
_ACTIVITY_TOKEN = re.compile(
    r"search(?::(?:[A-Z]{3}-(?:[A-Z]{3}|\?)|\?-[A-Z]{3}))?(?::[0-9]{4}-[0-9]{2}-[0-9]{2})?"
    r"|quote_opened"
    r"|quote_step(?::(?:[1-9]|1[0-9]|20))?"
    rf"|quote_invalid(?::{_FIELD_KIND}(?:\|{_FIELD_KIND}){{0,5}})?"
    r"|quote_submitting"
    r"|quote_failed:(?:server|network|captcha|other)"
    r"|quote_submitted"
    r"|contact(?::(?:phone|whatsapp|email))?"
)
_MAX_ACTIVITY = 300
_MAX_ACTIVITY_TOKENS = 12


def page_activity_tokens(value: object) -> list[str] | None:
    """The tokens of a page_activity line, or None when the line is not the widget's.

    Shared by the allowlist below and the prompt (app.ai.prompts), so the prompt
    only ever reads tokens that passed this check.
    """
    if not isinstance(value, str) or not value or len(value) > _MAX_ACTIVITY:
        return None
    tokens = value.split(";")
    if len(tokens) > _MAX_ACTIVITY_TOKENS:
        return None
    if not all(_ACTIVITY_TOKEN.fullmatch(t) for t in tokens):
        return None
    return tokens


def clean_tag(key: str, value: str) -> str:
    """A campaign tag as the lead keeps it (_TAG_CASE); "" when nothing is left,
    and the caller then drops the key. Any other key's value comes back as it was."""
    if key not in _TAG_CASE:
        return value
    cleaned = _SPACES.sub(" ", value.replace("+", " ")).strip()
    return cleaned.lower() if _TAG_CASE[key] else cleaned


def _known_sites() -> set[str]:
    from app.ai.prompts import SITE_CONFIGS
    return set(SITE_CONFIGS)


def allowed_widget_metadata(raw: dict | None) -> dict:
    """Keep only the attribution/landing fields; drop everything else.

    Some widget values are needed and validated rather than dropped:
    - `site` — which brand the chat belongs to (bbc | bct). Nothing on the
      server derives it; dropping it made every businessclass-tickets chat a
      BBC chat (prompts, phone, closing, CRM base). Kept only when it names a
      configured brand.
    - `booking_id` — the support tunnel's ticket number, a short string.
    - `page_type` / `page_activity` — what the site says the page is and what
      the visitor did on it before the chat (bbc-signals), for the prompt.
      Kept only in the widget's own vocabulary (_PAGE_TYPES, _ACTIVITY_TOKEN).
    - `site_suid` / `site_ref` — the site's id and reference for the visit, for
      the CRM. Kept only in the site's own two shapes.
    """
    if not raw:
        return {}
    out: dict = {}
    for k, v in raw.items():
        if len(out) >= _MAX_KEYS:
            break
        key = str(k)
        if len(key) > _MAX_KEY or not isinstance(v, str):
            continue
        if key in _ALLOWED_EXACT or key.startswith(_ALLOWED_PREFIXES):
            value = clean_tag(key, v[:_MAX_VALUE])
            # A tag of spaces only is no source: dropped, not kept as "". Other keys as before.
            if value or key not in _TAG_CASE:
                out[key] = value
    site = raw.get("site")
    if isinstance(site, str) and site in _known_sites():
        out["site"] = site
    booking = raw.get("booking_id")
    if isinstance(booking, str) and 0 < len(booking.strip()) <= 64:
        out["booking_id"] = booking.strip()
    # The PostHog session of the visit, so the panel can link the agent to the
    # replay of what the client did before writing. An id, nothing else.
    ph = raw.get("posthog_session_id")
    if isinstance(ph, str) and _POSTHOG_ID.fullmatch(ph.strip()):
        out["posthog_session_id"] = ph.strip()
    for key, shape in (("site_suid", _SITE_SUID), ("site_ref", _SITE_REF)):
        value = raw.get(key)
        if isinstance(value, str) and shape.fullmatch(value):
            out[key] = value
    page_type = raw.get("page_type")
    if isinstance(page_type, str) and page_type in _PAGE_TYPES:
        out["page_type"] = page_type
    activity = raw.get("page_activity")
    if page_activity_tokens(activity):
        out["page_activity"] = activity
    # Where the client probably is, for a phone typed without its country code
    # (app.services.phone_country): the browser's language tag and time zone.
    lang = raw.get("browser_lang")
    if isinstance(lang, str) and _BROWSER_LANG.fullmatch(lang.strip()):
        out["browser_lang"] = lang.strip()
    tz = raw.get("tz")
    if isinstance(tz, str) and _TIME_ZONE.fullmatch(tz.strip()):
        out["tz"] = tz.strip()
    # Where the visit came from when the tab kept nothing of it (bbc-widget utm.ts sessionSource, 23 Nov): "posthog"
    # when the attribution keys beside it came from the visit's PostHog session, "direct" when PostHog saw no site
    # before the visit. One of the two words, nothing else.
    via = raw.get("source_via")
    if isinstance(via, str) and via in _SOURCE_VIA:
        out["source_via"] = via
    # gen 3 plus Claude (app.services.proactive_decider, 19 Dec 2026): how close the visit was to a request on its own
    # (gen 3's band) and why the chat opened by itself, for the prompt. Each a word of its fixed list, nothing else.
    band = raw.get("gen3_band")
    if isinstance(band, str) and band in _GEN3_BANDS:
        out["gen3_band"] = band
    why = raw.get("opened_why")
    if isinstance(why, str) and why in _OPENED_WHY:
        out["opened_why"] = why
    return out
