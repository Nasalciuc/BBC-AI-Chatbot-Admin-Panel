"""The sales playbook asks openly and promises no arrangements (#3932, 29 Nov 2026).

Skye asked "Athens or Santorini?" of a client going to Heraklion, and told two seniors that the seats and comfort
details would be arranged before anything was booked.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai import prompts


# ── the playbook ─────────────────────────────────────────────────────────────

def test_greece_names_heraklion_and_the_question_is_open():
    """#3932: "Athens or Santorini?" to a client going to Heraklion."""
    from app.pipeline.entity_extractor import _COUNTRY_GATEWAYS

    assert "Heraklion" in _COUNTRY_GATEWAYS["Greece"]
    block = prompts.build_site_context({"utm_source": "google",
                                        "page_url": "https://buybusinessclass.com/flight/country/greece/12"})
    assert "country page for Greece" in block
    assert "ask where in Greece they're headed, as an open question" in block
    assert "Name the gateways only if they ask or are unsure" in block
    assert "Looking at India? Where in India are you headed?" in prompts.SALES_INSTRUCTIONS
    assert "usually Delhi, Mumbai, or Bangalore" not in prompts.SALES_INSTRUCTIONS


def test_the_needs_based_traveller_is_promised_a_check_not_an_arrangement():
    """#3932: "two travelers… seats and comfort details arranged" before anything was booked."""
    text = prompts.SALES_INSTRUCTIONS
    assert "seats-together guaranteed" not in text
    assert "is arranged. What's the best email" not in text
    assert "gets arranged\n  personally before you fly" not in text
    assert "Everything confirmed before you fly" not in text
    assert "checks each one with the airline before you book" in text
    assert "never as guaranteed\nor already arranged" in text
