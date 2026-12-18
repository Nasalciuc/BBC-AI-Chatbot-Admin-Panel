"""The chat's summary is written all through the chat, with what the lead holds.

#4716 (16 Dec 2026): the summary was due when len(history) + 2 was a multiple of 5, and the history is the last 10
messages: from the 10th message the count stayed at 12 and no summary came again. Nathalie's chat (19 messages) kept
the one written at the 10th, "the travellers not confirmed yet", after she wrote "1". (The phrasings below are
invented; none is copied from the chat.)
"""

import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline import chat_summary

_LEAD = {"origin_code": "LAX", "destination_code": "NCE", "departure_date": "2027-06-15",
         "return_date": "2027-08-03", "passengers": 1, "cabin_class": "business", "trip_type": "round_trip"}


# ── When a summary is due ─────────────────────────────────────


class TestDue:
    @pytest.mark.parametrize("before,added", [(3, 2), (4, 1), (8, 2), (9, 1), (13, 2), (18, 2), (19, 1), (48, 2)])
    def test_due_when_the_count_passes_a_multiple_of_five(self, before, added):
        assert chat_summary.due(before, added)

    @pytest.mark.parametrize("before,added", [(0, 2), (2, 2), (5, 2), (10, 2), (11, 2), (16, 2), (20, 1), (7, 0)])
    def test_not_due_between_multiples_or_before_the_fifth(self, before, added):
        assert not chat_summary.due(before, added)

    @pytest.mark.parametrize("before", [None, "", "x", -3])
    def test_a_count_that_is_no_count_reads_as_zero(self, before):
        assert not chat_summary.due(before, 2)
        assert chat_summary.due(before, 5)

    def test_a_long_chat_gets_one_all_through_not_only_at_the_fifth_and_the_tenth(self):
        # A chat the card opened (our first message), then the client and us, turn after turn, to 41 messages.
        count, at = 1, []
        while count < 41:
            if chat_summary.due(count, 2):
                at.append(count + 2)
            count += 2
        assert at == [5, 11, 15, 21, 25, 31, 35, 41]
        assert max(b - a for a, b in zip(at, at[1:])) <= 6

    def test_the_old_reading_stopped_at_the_tenth(self):
        # What the turn used to count: its history, the last 10 messages, and 2.
        old = [m for m in range(1, 41) if (min(m, 10) + 2) >= 5 and (min(m, 10) + 2) % 5 == 0]
        assert old == [3, 8]


# ── What the summary is written from ──────────────────────────


class TestInput:
    def test_the_lead_s_route_dates_travellers_cabin_and_type(self):
        assert chat_summary.lead_lines(_LEAD) == [
            "Route: LAX → NCE", "Departure: 2027-06-15", "Return: 2027-08-03", "Travellers: 1",
            "Cabin: business", "Trip type: round_trip"]

    @pytest.mark.parametrize("lead,first", [
        ({}, "Route: not confirmed yet"),
        (None, "Route: not confirmed yet"),
        ({"origin_code": "SFO"}, "Route: from SFO, destination not confirmed yet"),
        ({"destination_code": "NCE"}, "Route: to NCE, departure city not confirmed yet"),
    ])
    def test_a_route_the_lead_does_not_hold_is_said_so(self, lead, first):
        assert chat_summary.lead_lines(lead)[0] == first

    def test_empty_fields_are_left_out(self):
        assert chat_summary.lead_lines({"origin_code": "LAX", "destination_code": "NCE", "passengers": None,
                                        "return_date": ""}) == ["Route: LAX → NCE"]

    def test_the_last_ten_messages_with_who_said_them(self):
        msgs = [{"role": "ai", "content": f"q{i}"} for i in range(12)] + [
            {"role": "user", "content": "one"}, {"role": "agent", "content": "hello, Ana here"},
            {"role": "ai", "content": ""}]
        lines = chat_summary.transcript(msgs).splitlines()
        assert len(lines) == 9  # the last ten, the empty one left out
        assert lines[-2:] == ["Customer: one", "Agent: hello, Ana here"]
        assert lines[0] == "Assistant: q5"

    def test_the_input_puts_the_lead_before_the_messages(self):
        text = chat_summary.prompt_input(_LEAD, [{"role": "user", "content": "one traveller"}])
        assert text.startswith("Saved on the lead:\n- Route: LAX → NCE")
        assert "- Travellers: 1" in text
        assert text.endswith("Last messages:\nCustomer: one traveller")

    def test_the_instruction_says_english_and_the_lead_first(self):
        assert "in English" in chat_summary.SYSTEM and "Saved on the lead" in chat_summary.SYSTEM


# ── Writing it ────────────────────────────────────────────────

_MSGS = [{"role": "ai", "content": "Where from?"}, {"role": "user", "content": "lax"}]


def _db(messages=None, read_error=None, saved=True):
    read = AsyncMock(side_effect=read_error) if read_error else AsyncMock(return_value=_MSGS if messages is None
                                                                          else messages)
    write = AsyncMock(return_value={"id": "c1"} if saved else None)
    return read, write


class TestRefresh:
    @pytest.mark.asyncio
    async def test_written_with_the_lead_and_the_messages(self):
        read, write = _db()
        seen = {}

        def model(system, user, task):
            seen.update(system=system, user=user, task=task)
            return " Wants LAX to Nice. Awaiting fares. ", 0.0004

        with patch("app.db.supabase.get_recent_messages", read), patch("app.db.supabase.update_conversation", write):
            assert await chat_summary.refresh("c1", _LEAD, summarize=model) == "written"
        write.assert_awaited_once_with("c1", {"summary": "Wants LAX to Nice. Awaiting fares."})
        read.assert_awaited_once_with("c1", limit=chat_summary.WINDOW, raise_errors=True)
        assert "Route: LAX → NCE" in seen["user"] and seen["task"] == "summary"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", [None, "", "   "])
    async def test_no_text_keeps_the_summary_as_it_was(self, text):
        read, write = _db()
        with patch("app.db.supabase.get_recent_messages", read), patch("app.db.supabase.update_conversation", write):
            assert await chat_summary.refresh("c1", _LEAD, summarize=lambda *a: (text, 0.0)) == "nothing"
        write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_messages_is_nothing_to_summarize(self):
        read, write = _db(messages=[])
        model = AsyncMock()
        with patch("app.db.supabase.get_recent_messages", read), patch("app.db.supabase.update_conversation", write):
            assert await chat_summary.refresh("c1", _LEAD, summarize=model) == "nothing"
        model.assert_not_called()
        write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_read_that_breaks_is_failed_not_nothing(self):
        read, write = _db(read_error=RuntimeError("down"))
        with patch("app.db.supabase.get_recent_messages", read), patch("app.db.supabase.update_conversation", write):
            assert await chat_summary.refresh("c1", _LEAD, summarize=lambda *a: ("x", 0.0)) == "failed"
        write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_model_that_breaks_is_failed(self):
        read, write = _db()

        def model(*a):
            raise TimeoutError

        with patch("app.db.supabase.get_recent_messages", read), patch("app.db.supabase.update_conversation", write):
            assert await chat_summary.refresh("c1", _LEAD, summarize=model) == "failed"
        write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_write_that_saved_nothing_is_failed(self):
        read, write = _db(saved=False)
        with patch("app.db.supabase.get_recent_messages", read), patch("app.db.supabase.update_conversation", write):
            assert await chat_summary.refresh("c1", _LEAD, summarize=lambda *a: ("x", 0.0)) == "failed"


# ── The turn uses it ──────────────────────────────────────────


def test_the_turn_counts_the_chat_s_messages_not_its_history():
    src = (Path(__file__).resolve().parents[1] / "app" / "pipeline" / "orchestrator.py").read_text(encoding="utf-8")
    assert "len(history) + 2" not in src
    assert "chat_summary.due((conv or {}).get(\"message_count\"), _summary_added)" in src
    assert "chat_summary.refresh(cid, _fl_crm)" in src
