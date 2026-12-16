"""The cabins each site quotes, and the three ways a client asks for another cabin (the owner, 30 Nov 2026).

#3603 (BCT, 16 Nov): "How much would an ordinary ticket cost also? same travel date and place" asked for a price to
compare. Skye answered on Economy, then asked for the route before the client had said whether a quote we make was
wanted at all. BCT's sample that week held the three asks: a price to compare for the same trip ("Can you also quote
economy?"), cabins by traveller or by leg ("1 business and 2 economy", "economy is fine on the domestic leg, business
on the long haul"), and Economy only.

1. A price to compare is no change of cabin: the lead keeps its own, and the agent reads "Compare with: Economy".
2. Cabins by traveller or by leg: the lead takes the highest, the agent reads the client's words ("Cabins: ...").
3. The prompt says what each site quotes: BBC Business and First, Premium Economy on request, Economy to compare kept
   for the agent to confirm; BCT Business and First, Premium Economy only once BCT_PREMIUM_ECONOMY is on.

Each rule is tested with the messages that do not enter it too. #3603's words are the client's (no contact in them);
every other message here is invented."""

import inspect
import re
import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai import prompts  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402
from app.pipeline import after_contact  # noqa: E402
from app.pipeline.entity_extractor import CabinReading, extract_entities, read_cabin, read_cabins  # noqa: E402
from app.services import lead_service  # noqa: E402
from tests.test_after_email_chat import _CID, _ai_turn, _lead_write  # noqa: E402

ORDINARY = "How much would an ordinary ticket cost also? same travel date and place"


# ── 1. A price to compare ────────────────────────────────────────────────────


class TestAPriceToCompare:
    @pytest.mark.parametrize("text, compare", [
        (ORDINARY, ("economy",)),
        ("Can you also quote economy for the same trip?", ("economy",)),
        ("How much would economy cost compared to business?", ("economy", "business")),
        ("How much more is business than economy?", ("business", "economy")),
        ("business vs. economy price?", ("business", "economy")),
        ("Is economy cheaper than business?", ("economy", "business")),
        ("What's the economy price for the same dates?", ("economy",)),
        ("Please include economy for comparison", ("economy",)),
        ("Can I get economy and business quotes for the same dates?", ("economy", "business")),
    ])
    def test_no_cabin_is_asked_for(self, text, compare):
        assert read_cabins(text) == CabinReading(compare=compare)
        assert read_cabin(text) == (None, None)

    @pytest.mark.parametrize("text, cabin, compare", [
        # The cabin asked for in its own clause stays asked for; the one beside "also" is compared.
        ("2 of us in business, also quote economy", "business", ("economy",)),
        ("I need business for 2 return from London, also quote economy", "business", ("economy",)),
        ("Can you quote business for us, and economy too?", "business", ("economy",)),
        ("We want business class. Can you also quote economy for us?", "business", ("economy",)),
        # Two cabins side by side in a sentence that asks for prices or tickets: both are to quote.
        ("Can you quote business and premium economy?", "business", ("premium_economy",)),
        ("business and economy prices please", "business", ("economy",)),
        ("business and first class tickets for 2 adults", "business", ("first",)),
    ])
    def test_beside_the_cabin_asked_for(self, text, cabin, compare):
        assert read_cabins(text) == CabinReading(cabin=cabin, compare=compare)

    @pytest.mark.parametrize("text, cabin, also", [
        # Control: a cabin asked for, priced or not, is the lead's, as before.
        ("How much is premium economy?", "premium_economy", None),
        ("Prices for business?", "business", None),
        ("Just economy please", "economy", None),
        ("We only fly economy", "economy", None),
        # "also" in another clause than the cabin's: no comparison.
        ("First class quote please, also 2 passengers", "first", None),
        ("Also, how much is first class?", "first", None),
        # A fallback is no comparison: the agent reads "Also OK", as before.
        ("Business if it's a good price, otherwise premium economy", "business", "premium_economy"),
        ("Business for 2, or premium economy if too expensive", "business", "premium_economy"),
        ("business or first", "business", "first"),
        # "too expensive" is no "more expensive than".
        ("If business is too expensive, premium economy", "business", "premium_economy"),
    ])
    def test_control_the_rest_reads_as_before(self, text, cabin, also):
        assert read_cabins(text) == CabinReading(cabin=cabin, also=also)

    @pytest.mark.parametrize("text", [
        "What's the difference between business and first?",  # what they are, not their prices
        "Can we do premium economy instead? Can you explain the difference?",
        "I'd like a regular ticket, not a refundable one",  # an ordinary ticket asked for, no price to compare
    ])
    def test_control_no_comparison(self, text):
        assert read_cabins(text).compare == ()

    def test_the_ordinary_ticket_is_economy_only_beside_a_price_to_compare(self):
        assert read_cabins("an ordinary ticket please").compare == ()
        assert read_cabins("How much would a regular fare be too?").compare == ("economy",)

    def test_the_extractor_hands_the_comparison_and_keeps_no_cabin(self):
        e = extract_entities("Can you also quote economy for the same trip?")
        assert e.cabin_class is None and e.cabin_alternative is None
        assert e.cabin_compare == ["economy"] and e.cabin_mix is None

    @pytest.mark.parametrize("compare, cabin, names", [
        (["economy"], "business", "Economy"),
        (["economy", "business"], "business", "Economy"),  # the lead's own cabin is no comparison
        (["business"], "first", "Business"),  # on a First lead, Business is the one compared
        (["business"], "business", None),
        (["premium_economy", "economy"], None, "Premium Economy, Economy"),
        ("Economy", "business", "Economy"),  # a name already made is kept
        (None, "business", None),
    ])
    def test_the_names_for_the_agent(self, compare, cabin, names):
        assert lead_service.compare_names(compare, cabin) == names

    @pytest.mark.asyncio
    async def test_the_business_lead_keeps_business_and_the_agent_reads_the_comparison(self):
        e = extract_entities(ORDINARY)
        lead = await _lead_write({"cabin_class": "business", "intent_signals": {}},
                                 {"cabin_class": e.cabin_class, "cabin_compare": e.cabin_compare})
        assert "cabin_class" not in lead
        assert lead["intent_signals"]["cabin_compare"] == "Economy"
        assert "Compare with: Economy" in lead["notes"]

    @pytest.mark.asyncio
    async def test_control_the_leads_own_cabin_compared_writes_nothing(self):
        lead = await _lead_write({"cabin_class": "business", "intent_signals": {}}, {"cabin_compare": ["business"]})
        assert "intent_signals" not in lead and "cabin_class" not in lead

    @pytest.mark.asyncio
    async def test_a_turn_with_skye_hands_the_comparison_and_no_cabin(self):
        ents, generate = await _ai_turn("Can you also quote economy for the same trip?",
                                        lead={"cabin_class": "business"})
        assert not ents.get("cabin_class")
        assert ents.get("cabin_compare") == ["economy"]
        _, dynamic = prompts.build_conversational_prompt(
            "sales", VisitorInfo(), lead={"cabin_class": "business"}, history=[], entities=ents,
            metadata={"site": "bct"})
        assert "To compare: Economy — a price asked for to compare, not a change of cabin" in dynamic

    def test_the_tools_cabin_is_not_taken_from_a_price_to_compare(self):
        """The extraction tool reads the same message: "Can you also quote premium economy?" must not make the
        lead Premium Economy through it either."""
        from app.pipeline import orchestrator

        src = inspect.getsource(orchestrator._pipeline)
        assert 'if entities.get("cabin_compare"):' in src
        assert "the message prices it to compare" in src


class TestCodeRabbitRound1:
    """CodeRabbit on #302: the cabin asked for before a comparison stays asked for; an ordinary ticket beside a named
    cabin is still Economy; a price to compare while the summary waits reaches the lead."""

    @pytest.mark.parametrize("text, reading", [
        # "the same dates" compares its own clause, not the First asked for before it.
        ("I want first class, also quote economy for the same dates", CabinReading(cabin="first", compare=("economy",))),
        ("Business for 2, and the economy price for the same dates", CabinReading(cabin="business", compare=("economy",))),
        # Two cabins joined by "and" go together into the comparison.
        ("Can I get economy and business quotes for the same dates?", CabinReading(compare=("economy", "business"))),
        # An ordinary ticket beside a named cabin is still Economy.
        ("How much would an ordinary ticket cost compared to business?", CabinReading(compare=("economy", "business"))),
    ])
    def test_the_reading(self, text, reading):
        assert read_cabins(text) == reading

    def test_on_a_business_lead_the_ordinary_ticket_is_the_one_compared(self):
        compare = list(read_cabins("How much would an ordinary ticket cost compared to business?").compare)
        assert lead_service.compare_names(compare, "business") == "Economy"

    @pytest.mark.asyncio
    async def test_while_the_summary_waits_a_price_to_compare_reaches_the_lead_and_the_cabin_stays(self):
        # Before: no field of the correction path saw it, and the re-ask ("reply YES") dropped it.
        ents, _ = await _ai_turn("Can you also quote premium economy?",
                                 meta={"summary_shown_at": "2026-11-30T10:00:00+00:00"},
                                 lead={"cabin_class": "business", "origin_code": "JFK", "destination_code": "LHR"})
        assert ents.get("cabin_compare") == ["premium_economy"]
        assert not ents.get("cabin_class")

    @pytest.mark.asyncio
    async def test_control_while_the_summary_waits_a_cabin_changed_is_a_correction(self):
        ents, _ = await _ai_turn("Make it first class",
                                 meta={"summary_shown_at": "2026-11-30T10:00:00+00:00"},
                                 lead={"cabin_class": "business", "origin_code": "JFK", "destination_code": "LHR"})
        assert ents.get("cabin_class") == "first" and not ents.get("cabin_compare")

    def test_a_price_to_compare_is_no_cabin_left_to_ask_for(self):
        from app.pipeline.corrections import detect_field_only_correction

        text = "Also quote economy, the cabin can be different"
        assert detect_field_only_correction(text, extract_entities(text)) is None
        # Control: the cabin named with no value is still asked for.
        assert detect_field_only_correction("the cabin is wrong", extract_entities("the cabin is wrong")) == "cabin"

    def test_bct_asks_for_the_trip_only_once_the_quote_is_wanted(self):
        with patch("app.flags.flag", side_effect=lambda name, default=None: default):
            block = prompts.cabins_we_quote("bct")
        line = next(ln for ln in block.splitlines() if ln.startswith("- Economy to compare"))
        assert "The route and dates only after a yes. Once they want that quote, and the trip they speak of" in line

    def test_the_funnel_counts_an_answer_only_after_its_ask(self):
        sql = open(os.path.join(os.path.dirname(__file__), "..", "scripts", "after_contact_tracking.sql")).read()
        assert "asks.tapped_at >= asks.asked_at and" in sql
        assert sql.count("asks.answered_at >= asks.asked_at") == 3
        assert sql.count("asks.followup_answered_at >= asks.asked_at") == 3


class TestCodeRabbitRound2:
    """CodeRabbit's second round on #302: cabins by leg read before two cabins side by side; an ordinary ticket turned
    down is no Economy; the summary that takes the place of the reply says the comparison; a date question asked
    while the summary waits keeps the comparison."""

    @pytest.mark.parametrize("text, reading", [
        ("Please quote outbound economy and business on the return",
         CabinReading(cabin="business", mix="Please quote outbound economy and business on the return")),
        ("Compare business and first class, not an ordinary ticket.", CabinReading(compare=("business", "first"))),
        # Controls: two cabins side by side, with nothing of their own, are still both to quote; an ordinary ticket
        # said, not turned down, is still Economy.
        ("Can you quote business and premium economy?", CabinReading(cabin="business", compare=("premium_economy",))),
        ("How much would an ordinary ticket cost compared to business?", CabinReading(compare=("economy", "business"))),
    ])
    def test_the_reading(self, text, reading):
        assert read_cabins(text) == reading

    @pytest.mark.parametrize("lang, compare_line, mix_line", [
        ("en", "➕ Also to compare: Economy (your consultant confirms whether the offer can include it)",
         "💺 As you asked: 1 business and 2 economy"),
        ("es", "➕ También para comparar: Economy (su consultor confirma si la oferta puede incluirlo)",
         "💺 Como lo pidió: 1 business and 2 economy"),
    ])
    def test_the_summary_says_the_comparison_and_the_cabins_before_the_yes(self, lang, compare_line, mix_line):
        from app.ai.templates import build_summary
        from app.pipeline.language import current_lang

        lead = {"origin_code": "JFK", "destination_code": "LHR", "departure_date": "2027-05-12",
                "return_date": "2027-05-20", "passengers": 3, "cabin_class": "business", "trip_type": "round_trip",
                "intent_signals": {"cabin_compare": "Economy", "cabin_mix": "1 business and 2 economy"}}
        token = current_lang.set(lang)
        try:
            summary = build_summary(lead)
            plain = build_summary({**lead, "intent_signals": {}})
            legacy = build_summary({**lead, "intent_signals": ["legacy"]})
        finally:
            current_lang.reset(token)
        lines = summary.splitlines()
        assert lines.index(compare_line) < lines.index(mix_line) < len(lines) - 1     # before the question
        assert compare_line not in plain and mix_line not in plain
        assert legacy == plain                                     # a legacy list of signals says nothing

    @pytest.mark.asyncio
    async def test_a_date_question_while_the_summary_waits_keeps_the_comparison(self):
        from app.pipeline import orchestrator

        write = AsyncMock(return_value=True)
        with patch.object(orchestrator.lead_service, "update_lead_from_entities", new=write):
            await orchestrator._persist_unambiguous_correction(
                "c1", extract_entities("1 business and 2 economy. Also quote first class. Oct 1 or Oct 8?"), drop_dates=True)
        payload = write.await_args.args[1]
        assert payload["cabin_compare"] == ["first"] and payload["cabin_mix"] == "1 business and 2 economy"
        assert payload["cabin_class"] == "business" and "departure_date" not in payload


class TestOneWayToReadASpaceRun:
    """A message made to make the new patterns try every way to cut it never holds the worker (#301's rule)."""

    @pytest.mark.parametrize("text", [
        "business" + " " * 1990 + "first tickets",           # two cabins side by side, tickets asked
        "1 business" + " " * 1980 + "and 2 economy",         # cabins by traveller
        "also quote" + " " * 1980 + "economy",                # a price to compare
        "I" + " " * 1990 + "x business, my wife economy",    # who flies
        "5" + " " * 1990 + "x economy, business on May 12",  # a count before a space run
    ])
    def test_a_long_space_run_reads_at_once(self, text):
        import time

        started = time.perf_counter()
        for _ in range(20):
            read_cabins(text)
        assert time.perf_counter() - started < 0.5


# ── 2. Cabins by traveller or by leg ─────────────────────────────────────────


class TestCabinsByTravellerOrLeg:
    @pytest.mark.parametrize("text, cabin, words", [
        ("1 business and 2 economy", "business", "1 business and 2 economy"),
        ("economy is fine on the domestic leg, business on the long haul", "business",
         "economy is fine on the domestic leg, business on the long haul"),
        ("coach for my kids, business for me", "business", "coach for my kids, business for me"),
        ("business for me and my wife, economy for the kids", "business",
         "business for me and my wife, economy for the kids"),
        ("2 adults in business, our son in economy", "business", "2 adults in business, our son in economy"),
        ("business outbound, economy on the return", "business", "business outbound, economy on the return"),
        ("Two in business and one in premium economy", "business", "Two in business and one in premium economy"),
        ("Business on May 5, economy on May 12", "business", "Business on May 5, economy on May 12"),
        ("I fly business, my wife economy", "business", "I fly business, my wife economy"),
        # Only the words of the cabins: the greeting and the route stay out.
        ("Hi, we're 3: 1 business and 2 economy, from JFK to LHR in May.", "business", "1 business and 2 economy"),
    ])
    def test_the_highest_cabin_and_the_clients_words(self, text, cabin, words):
        assert read_cabins(text) == CabinReading(cabin=cabin, mix=words)

    @pytest.mark.parametrize("text, cabin, also", [
        # Control: a fallback with its travellers is still a fallback.
        ("I'd prefer business, but if it's too expensive we can do economy", "business", "economy"),
        # One cabin, with its count or its travellers: no mix.
        ("we want business class for 2 people", "business", None),
        ("Business class for me and my wife", "business", None),
        ("first class for 2, JFK to DXB on June 3", "first", None),
        # A second cabin said with nothing of its own.
        ("I want business and economy is too expensive", "business", None),
        ("Business class to LHR on May 5. Economy is too expensive", "business", None),
    ])
    def test_control_no_mix(self, text, cabin, also):
        assert read_cabins(text) == CabinReading(cabin=cabin, also=also)

    def test_the_extractor_hands_the_words(self):
        e = extract_entities("1 business and 2 economy, JFK to LHR")
        assert e.cabin_class == "business" and e.cabin_mix == "1 business and 2 economy"

    @pytest.mark.asyncio
    async def test_the_agent_reads_the_words_and_no_contact_in_them(self):
        lead = await _lead_write({"cabin_class": "business", "intent_signals": {}},
                                 {"cabin_class": "business",
                                  "cabin_mix": "1 business for me (lena@example.com) and 2 economy"})
        assert lead["intent_signals"]["cabin_mix"] == "1 business for me ([contact]) and 2 economy"
        assert "Cabins: 1 business for me ([contact]) and 2 economy" in lead["notes"]

    def test_skye_reads_the_words(self):
        _, dynamic = prompts.build_conversational_prompt(
            "sales", VisitorInfo(), lead={}, history=[], entities={"cabin_mix": 'economy "domestic", business'},
            metadata={"site": "bbc"})
        assert "Cabins by traveller or leg, the client's words: \"economy 'domestic', business\"" in dynamic


# ── After the contact: the same wishes, and what the consultant confirms ────


async def _after_the_closing(text: str, lead: dict | None = None):
    update = AsyncMock(return_value=True)
    with patch("app.services.lead_service.update_lead_from_entities", new=update), \
            patch("app.services.lead_service.get_or_create_lead",
                  new=AsyncMock(return_value={"id": "L1", "cabin_class": "business", **(lead or {})})), \
            patch("app.db.supabase.get_conversation_simple",
                  new=AsyncMock(return_value={"id": _CID, "metadata": {}})), \
            patch("app.db.supabase.patch_conversation_presence", new=AsyncMock(return_value=True)):
        saved = await after_contact.save_details(_CID, text)
    return (update.await_args.args[1] if update.await_args else {}), saved


class TestAfterTheContact:
    @pytest.mark.asyncio
    async def test_a_price_to_compare_is_noted_for_the_consultant_to_confirm(self):
        written, saved = await _after_the_closing("Can you also quote economy for the same trip?")
        assert written == {"cabin_compare": ["economy"]}
        assert after_contact.noted(saved) == (
            "Noted: Economy price to compare. Your consultant will confirm what the offer can include.")

    @pytest.mark.asyncio
    async def test_cabins_by_traveller_keep_the_leads_cabin(self):
        written, saved = await _after_the_closing("1 business and 2 economy")
        assert written == {"cabin_mix": "1 business and 2 economy"}
        assert after_contact.noted(saved) == (
            "Noted: 1 business and 2 economy. Your consultant will confirm what the offer can include.")

    @pytest.mark.asyncio
    async def test_control_another_wish_keeps_its_own_words(self):
        written, saved = await _after_the_closing("We need an aisle seat")
        assert "cabin_compare" not in written and "cabin_mix" not in written
        assert after_contact.noted(saved).endswith("Your consultant will see it with your request.")


# ── 3. What each site quotes ─────────────────────────────────────────────────


def _static(site: str, *, premium: bool = False) -> str:
    with patch("app.flags.flag", side_effect=lambda name, default=None: premium
               if name == "BCT_PREMIUM_ECONOMY" else default):
        static, _ = prompts.build_conversational_prompt(
            "sales", VisitorInfo(), lead={}, history=[], entities={}, metadata={"site": site})
    return static


class TestWhatEachSiteQuotes:
    def test_bbc_premium_economy_on_request_and_economy_kept_to_compare(self):
        block = prompts.cabins_we_quote("bbc")
        assert block.startswith("CABINS WE QUOTE (Buy Business Class):")
        assert "Premium Economy on request: their consultant can check it for their route and dates" in block
        assert "who confirms whether the offer can include an Economy price beside it" in block
        # The comparison decides what to quote; the route comes after it.
        assert "The route and dates come after, only if missing." in block
        assert "Ask for no email or number for an Economy offer we do not make." in block

    def test_bct_business_and_first_and_the_comparison_answered_first(self):
        with patch("app.flags.flag", side_effect=lambda name, default=None: default):
            block = prompts.cabins_we_quote("bct")
        assert block.startswith("CABINS WE QUOTE (Business Class Tickets):")
        assert "If by “ordinary” you mean standard Economy, our quote service focuses on Business and First." in block
        assert "The route and dates only after a yes." in block
        assert "Premium Economy on request" not in block
        assert "never offer to check them" in block

    def test_bct_premium_economy_once_the_switch_is_on(self):
        with patch("app.flags.flag", side_effect=lambda name, default=None: name == "BCT_PREMIUM_ECONOMY"):
            block = prompts.cabins_we_quote("bct")
        assert block.startswith("CABINS WE QUOTE (Business Class Tickets):")
        assert "Premium Economy on request: their consultant can check it for their route and dates" in block

    def test_bct_unreadable_flags_keep_business_and_first(self):
        with patch("app.flags.flag", side_effect=RuntimeError("no flags")):
            assert prompts.bct_premium_economy() is False
            assert "Premium Economy on request" not in prompts.cabins_we_quote("bct")

    def test_the_block_ends_the_sales_rules_of_each_site(self):
        bbc, bct = _static("bbc"), _static("bct")
        assert "CABINS WE QUOTE (Buy Business Class):" in bbc and "Business Class Tickets):" not in bbc
        assert "CABINS WE QUOTE (Business Class Tickets):" in bct
        assert "Premium Economy, Economy, a price to compare or cabins by traveller or leg: CABINS WE QUOTE." in bbc
        # An unknown site is BBC's, as every brand variable is.
        assert "CABINS WE QUOTE (Buy Business Class):" in _static("other")

    def test_control_the_support_tunnel_has_no_cabins(self):
        static, _ = prompts.build_conversational_prompt(
            "support", VisitorInfo(), lead={}, history=[], entities={}, metadata={"site": "bbc"})
        assert "CABINS WE QUOTE" not in static

    def test_control_no_comparison_no_line(self):
        _, dynamic = prompts.build_conversational_prompt(
            "sales", VisitorInfo(), lead={}, history=[], entities={"cabin_class": "economy"},
            metadata={"site": "bbc"})
        assert "Cabin class: economy" in dynamic
        assert "To compare:" not in dynamic and "Cabins by traveller or leg" not in dynamic


# ── CodeRabbit #302, round 3: a comparison said again while the summary waits ─────────────────────────────────────

class TestCodeRabbitRound3:
    """The summary shown again says the comparison back ("Also to compare: Economy"). Said again, the same summary is
    the answer to what was asked: it never counts as a loop step, so the loop's template ("tell me the trip in one
    line") never takes its place. Through the pipeline, to the reply the client gets."""

    @classmethod
    def _lead(cls) -> dict:
        from tests.test_corrections_complete import ALISTAIR_LEAD

        return {**ALISTAIR_LEAD, "return_date": "2026-10-20", "intent_signals": {"cabin_compare": "Economy"}}

    @classmethod
    def _meta(cls, count: int = 2, shown: bool = True) -> dict:
        from app.ai.templates import build_summary
        from app.pipeline.corrections import summary_fingerprint

        return {
            **({"summary_shown_at": "2026-08-13T10:00:00+00:00"} if shown else {}),
            # Shown twice already (count 2): one more plain render would be the loop's third.
            "summary_render_count": count, "summary_fingerprint": summary_fingerprint(build_summary(cls._lead())),
        }

    @classmethod
    async def _turn(cls, message: str, shown: bool = True, count: int = 2, meta: dict | None = None):
        """The reply, the metadata the turn left on the chat, and whether it queued the chat for a person."""
        from app.pipeline.generator import GeneratedResponse
        from app.pipeline.orchestrator import _pipeline
        from tests.test_corrections_complete import _FULL_VISITOR, _patches

        lead = cls._lead()
        conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales",
                "metadata": dict(meta if meta is not None else cls._meta(count, shown))}
        stub = GeneratedResponse(text="Noted, your consultant will confirm the Economy price.", model_used="sonnet",
                                 tool_entities=None)
        update = AsyncMock()
        queue = AsyncMock(return_value=True)
        # No agent took the chat meanwhile (the guard reads the conversation again; the database is not there here).
        with _patches(conv, lead, update_conversation=update), \
                patch("app.pipeline.orchestrator.generate_response", return_value=stub), \
                patch("app.pipeline.orchestrator._taken_by_agent", new=AsyncMock(return_value=None)), \
                patch("app.services.routing.queue_for_person", new=queue):
            resp = await _pipeline(_CID, message, "sales", _FULL_VISITOR, None, _persist_state={"ai_persisted": False})
        written = dict(conv["metadata"])
        for call in update.await_args_list:
            written.update((call.args[1] if len(call.args) > 1 else call.kwargs.get("data", {})).get("metadata") or {})
        return resp, written, queue.await_count > 0

    @pytest.mark.asyncio
    async def test_a_comparison_said_again_gets_the_summary_back_not_the_loop(self):
        resp, written, _ = await self._turn("Can you also quote economy for the same trip?")
        assert "➕ Also to compare: Economy" in resp.message
        assert "one line" not in resp.message
        # The count stays as it was: the answer to what was asked is not a step towards the loop.
        assert written["summary_render_count"] == 2

    @pytest.mark.asyncio
    async def test_two_comparisons_in_a_row_both_get_the_summary(self):
        """CodeRabbit #302, round 3: the shown summary counted one more, so the second same request met the loop."""
        ask = "Can you also quote economy for the same trip?"
        first, written, _ = await self._turn(ask)
        second, written, _ = await self._turn(ask, meta=written)
        for resp in (first, second):
            assert "➕ Also to compare: Economy" in resp.message
            assert "one line" not in resp.message
        assert written["summary_render_count"] == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("count", [3, 4])
    async def test_a_comparison_past_the_loop_threshold_still_gets_the_summary(self, count):
        # 3 is the escalation's threshold, 4 the consultant's: a comparison asked again meets neither.
        resp, written, queued = await self._turn("Can you also quote economy for the same trip?", count=count)
        assert "➕ Also to compare: Economy" in resp.message
        assert "Is everything correct?" in resp.message
        assert "one line" not in resp.message and "Let me get a consultant on this" not in resp.message
        assert not queued
        assert written["summary_render_count"] == count

    @pytest.mark.asyncio
    async def test_control_past_the_threshold_a_message_that_asks_nothing_meets_the_consultant(self):
        resp, _, queued = await self._turn("hmm", shown=False, count=3)
        assert "Let me get a consultant on this" in resp.message
        assert queued

    @pytest.mark.asyncio
    async def test_control_a_message_that_asks_nothing_still_meets_the_loop(self):
        # As the loop breaker's own tests have it (test_corrections_complete): the third render of the same summary.
        resp, written, _ = await self._turn("hmm", shown=False)
        assert "one line" in resp.message
        assert "Also to compare" not in resp.message
        assert written["summary_render_count"] == 3


# ── CodeRabbit #302, round 4 (the combined head) ─────────────────────────────────────────────────────────────────

class TestCodeRabbitRound4:
    """"as well as" joins cabins as "and" does; a cabin named since replaces the split said before; the model's own
    cabin never does."""

    @pytest.mark.parametrize("text, reading", [
        # One clause's travellers are no cabin's own: Business asked, First beside it, as with "and".
        ("business as well as first class tickets for 2 adults", CabinReading(cabin="business", compare=("first",))),
        ("business as well as first class quotes for 2 adults", CabinReading(cabin="business", compare=("first",))),
        # Controls: the same with "and"; each cabin with its own travellers is still a split; "as well" alone is
        # still "also".
        ("business and first class tickets for 2 adults", CabinReading(cabin="business", compare=("first",))),
        ("Two business tickets as well as a quote in economy for the kids",
         CabinReading(cabin="business", mix="Two business tickets as well as a quote in economy for the kids")),
        ("1 business and 2 economy", CabinReading(cabin="business", mix="1 business and 2 economy")),
        ("Can you quote economy as well?", CabinReading(compare=("economy",))),
    ])
    def test_the_reading(self, text, reading):
        assert read_cabins(text) == reading

    @staticmethod
    def _held(**signals) -> dict:
        from app.services.lead_service import build_chat_context_line

        stored = {"cabin_mix": "1 business and 2 economy", **signals}
        # the notes as this service wrote them for those signals: its own "Chat:" line, the one a write replaces
        # (CodeRabbit #321)
        return {"cabin_class": "business", "intent_signals": stored, "notes": build_chat_context_line(stored)}

    @pytest.mark.asyncio
    async def test_a_cabin_named_since_replaces_the_split(self):
        from tests.test_after_email_chat import _lead_write

        lead = await _lead_write(self._held(), {"cabin_class": "business"})
        assert "cabin_mix" not in lead["intent_signals"]
        # Nothing else to say: our own "Chat:" line goes with it, from the notes the agent and the CRM read.
        assert "Cabins:" not in lead["notes"]
        # With something else to say, the line says only that.
        lead = await _lead_write(self._held(nonstop_only=True), {"cabin_class": "first"})
        assert "cabin_mix" not in lead["intent_signals"] and lead["intent_signals"]["nonstop_only"] is True
        assert "Cabins:" not in lead["notes"] and "Chat: " in lead["notes"]

    @pytest.mark.asyncio
    async def test_control_what_keeps_the_split(self):
        from tests.test_after_email_chat import _lead_write

        # A message that names no cabin.
        lead = await _lead_write(self._held(), {"travel_when": "June"})
        assert lead["intent_signals"]["cabin_mix"] == "1 business and 2 economy"
        # The model's tool saying the lead's cabin again: not the client's words.
        lead = await _lead_write(self._held(), {"cabin_class": "business", "_cabin_from_tool": True})
        assert "intent_signals" not in lead
        # A new split replaces the old one.
        lead = await _lead_write(self._held(), {"cabin_class": "first", "cabin_mix": "2 first and 1 business"})
        assert lead["intent_signals"]["cabin_mix"] == "2 first and 1 business"

    def test_the_tool_s_cabin_is_marked_as_the_tool_s(self):
        """The pipeline marks the cabin the tool filled in (the client's words named none): the lead writer keeps the
        split for it."""
        from app.pipeline import orchestrator

        src = inspect.getsource(orchestrator._pipeline)
        assert re.search(r"entities\[key\] = val\s+if key == \"cabin_class\":\s+(?:#[^\n]*\s+)*"
                         r"entities\[\"_cabin_from_tool\"\] = True", src)
