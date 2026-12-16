"""Every chat says where the visit came from, and the CRM sees it (owner, 23 Nov 2026; point D of "Conversia în chat").

On 9-23 Nov 37 chats reached the server with no source at all (15 of them with a contact) and 7 with an ad's click id but
no campaign tag, whose CRM leads then had no source. The widget now fills a chat whose tab kept nothing from the visit's
PostHog session (bbc-widget utm.ts sessionSource, marked `source_via`), and the CRM's source falls back to the ad's click
id. The contacts and the ids below are invented.
"""

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.security.metadata import allowed_widget_metadata
from app.services.crm import build_crm_payload, compute_defaults_notes, crm_source

_LEAD = {"origin_code": "JFK", "destination_code": "LHR", "departure_date": "2027-02-10", "trip_type": "one_way",
         "passengers": 1, "cabin_class": "business"}
_VISITOR = SimpleNamespace(name="Test Client", email="client@example.com", phone="", country_code=None)


# ── the widget's word reaches the conversation ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("via", ["posthog", "direct"])
def test_the_widget_says_how_it_knows_where_the_visit_came_from(via):
    raw = {"utm_source": "fb", "fbclid": "f-1", "referrer": "https://l.facebook.com/", "source_via": via}
    assert allowed_widget_metadata(raw) == raw


@pytest.mark.parametrize("bad", ["PostHog", "posthog ", "google", "", None, 1, ["posthog"]])
def test_only_its_two_words_are_kept(bad):
    assert "source_via" not in allowed_widget_metadata({"page_url": "https://example.com/", "source_via": bad})


# ── the CRM's source ─────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("meta, source", [
    ({"gclid": "g-1"}, "google"),
    ({"msclkid": "m-1"}, "bing"),
    ({"fbclid": "f-1"}, "fb"),
    ({"kayak_click_id": "k-1"}, "kayak"),
])
def test_an_ad_click_without_its_tag_still_names_its_source(meta, source):
    assert crm_source(meta) == source
    assert build_crm_payload(_LEAD, _VISITOR, conv_metadata=meta)["_utmsource"] == source


def test_the_campaigns_own_tag_wins_as_before():
    meta = {"utm_source": "newsletter", "utm_medium": "email", "gclid": "g-1"}
    payload = build_crm_payload(_LEAD, _VISITOR, conv_metadata=meta)
    assert payload["_utmsource"] == "newsletter" and payload["_utmmedium"] == "email" and payload["gclid"] == "g-1"


def test_bings_click_id_rides_like_googles():
    payload = build_crm_payload(_LEAD, _VISITOR, conv_metadata={"utm_source": "bing", "msclkid": "m-1"})
    assert payload["msclkid"] == "m-1" and payload["_utmsource"] == "bing"


@pytest.mark.parametrize("meta", [{}, None, {"source_via": "direct"}, {"page_url": "https://example.com/", "utm_source": "  "}])
def test_nothing_known_sends_no_source(meta):
    # The path that takes no fallback: a direct visit, or nothing at all, sends no campaign source.
    payload = build_crm_payload(_LEAD, _VISITOR, conv_metadata=meta)
    assert "_utmsource" not in payload and "msclkid" not in payload


def test_the_consultants_note_names_the_same_source():
    thin = {**_LEAD, "departure_date": None}
    note = compute_defaults_notes(thin, {"msclkid": "m-1", "page_url": "https://example.com/rome"})[0]
    assert "source: bing" in note
    assert "source: direct" in compute_defaults_notes(thin, {})[0]


# ── the click ids the site keeps, the chat keeps too (tracking audit, 7 Dec 2026) ─────────────────────────────────────
# The widget now reads Google's gbraid / wbraid and ChatGPT's oppref, as the site does. Dropped at ingress, they would
# never reach the conversation.

def test_the_new_click_ids_pass_the_ingress_filter():
    raw = {"gbraid": "g-1", "wbraid": "w-1", "oppref": "o-1", "kayak_click_id": "k-1"}
    assert allowed_widget_metadata(raw) == raw


def test_the_crm_lead_api_sends_gbraid_and_wbraid_on_and_not_oppref():
    """The CRM lead API already names gbraid and wbraid (crm_leads_api._MARKETING_KEYS). oppref stays on the
    conversation until the CRM says it takes it and under which name."""
    from datetime import date
    from app.services import crm_leads_api as api

    meta = allowed_widget_metadata({"gclid": "g-0", "gbraid": "g-1", "wbraid": "w-1", "oppref": "o-1"})
    conv = {"id": "c-1", "metadata": meta, "visitor_email": "client@example.com", "messages": [], "lead": {}}
    marketing = api.build_payload(conv, agent_email="a@example.com", today=date(2026, 12, 8))["marketing"]
    assert marketing == {"gclid": "g-0", "gbraid": "g-1", "wbraid": "w-1"}


def test_the_old_crm_block_is_unchanged_by_the_new_click_ids():
    """The chatbot endpoint's names for these are not known yet (the site sends _gbraid, _wbraid, _oppref): nothing
    new is sent there until the CRM team names them."""
    payload = build_crm_payload(_LEAD, _VISITOR, conv_metadata={"gbraid": "g-1", "wbraid": "w-1", "oppref": "o-1"})
    for key in ("gbraid", "wbraid", "oppref", "_gbraid", "_wbraid", "_oppref"):
        assert key not in payload


# ── the campaign tags are cleaned where every path meets (tracking audit, 7 Dec 2026) ────────────────────────────────
# In 7 days 726 BBC and 442 BCT sessions came with utm_source and utm_medium "google " (a trailing space). The site
# cleaned it on its lead; the chat's lead kept it.

def test_source_and_medium_are_trimmed_and_lower_cased():
    out = allowed_widget_metadata({"utm_source": "google ", "utm_medium": "Google "})
    assert out == {"utm_source": "google", "utm_medium": "google"}


@pytest.mark.parametrize("raw, clean", [
    ("google+", "google"),            # a link that encoded its space twice
    ("  Google   Ads ", "google ads"),  # runs of spaces as one
    ("\tBing\n", "bing"),
])
def test_the_sites_own_rule(raw, clean):
    assert allowed_widget_metadata({"utm_source": raw})["utm_source"] == clean


def test_the_campaign_keeps_its_case_and_its_words():
    raw = {"utm_campaign": "Campaign-USA to Europe (cities)", "utm_term": "Business Class", "utm_content": "Ad A"}
    assert allowed_widget_metadata(raw) == raw
    assert allowed_widget_metadata({"utm_campaign": "  Campaign-USA  to Europe "})["utm_campaign"] == "Campaign-USA to Europe"


@pytest.mark.parametrize("key", ["utm_source", "utm_medium", "utm_campaign"])
def test_a_tag_of_spaces_only_is_dropped_not_kept_empty(key):
    assert key not in allowed_widget_metadata({key: "   ", "page_url": "https://example.com/"})


def test_click_ids_and_other_keys_are_kept_as_they_came():
    # The path that does not change: a click id is case-sensitive, and a clean tag stays what it was.
    raw = {"gclid": "AbC-1 ", "kayak_click_id": "K-Ab", "page_url": "https://example.com/A?b=C", "utm_source": "bing",
           "utm_medium": "cpc", "landing_city": "New York", "utm_id": "Mixed Case"}
    assert allowed_widget_metadata(raw) == raw


def test_the_crm_sees_the_clean_source():
    meta = allowed_widget_metadata({"utm_source": "google ", "utm_medium": "Google ", "gclid": "g-1"})
    payload = build_crm_payload(_LEAD, _VISITOR, conv_metadata=meta)
    assert payload["_utmsource"] == "google" and payload["_utmmedium"] == "google"


# ── the visit as the site names it ──────────────────────────────────────────────────────────────────────────────

_SUID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def test_the_crm_gets_the_sites_reference_and_id_beside_the_chats_visitor_id():
    meta = allowed_widget_metadata({"utm_source": "kayak", "site_suid": _SUID, "site_ref": "BBC-7K3Q9X-DN"})
    payload = build_crm_payload(_LEAD, _VISITOR, conv_metadata=meta, suid="visitor-1")
    assert payload["_ref"] == "BBC-7K3Q9X-DN" and payload["site_suid"] == _SUID
    # The form_left test's arms are read from the lead's suid: it stays the chat's visitor id.
    assert payload["suid"] == "visitor-1"


@pytest.mark.parametrize("meta", [None, {}, {"utm_source": "kayak"}, {"site_ref": "", "site_suid": ""}])
def test_a_chat_without_them_sends_what_it_sent_before(meta):
    payload = build_crm_payload(_LEAD, _VISITOR, conv_metadata=meta, suid="visitor-1")
    assert "_ref" not in payload and "site_suid" not in payload and payload["suid"] == "visitor-1"


def test_the_agents_crm_api_gets_no_field_its_contract_does_not_name():
    # CHAT-LEADS-API v1.1 lists the marketing keys; these two wait for the CRM team's word, as oppref does.
    from app.services.crm_leads_api import _marketing

    assert _marketing({"gclid": "g-1", "site_ref": "BBC-7K3Q9X", "site_suid": _SUID}) == {"gclid": "g-1"}
