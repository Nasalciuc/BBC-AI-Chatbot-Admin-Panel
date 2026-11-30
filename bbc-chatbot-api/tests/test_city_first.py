"""The city first, after the contact (Codex on #3977, 30 Nov 2026), prepared behind AFTER_CONTACT_CITY_FIRST, off.

#3977 left an email 3 seconds in on a page about Amsterdam, read "Are you looking to fly to Amsterdam? If so, what city
are you leaving from?" (two questions) and closed the window 55 seconds later. One question a city answers instead:
"For Amsterdam, what city would you fly from?", with a button for a different destination. The owner, 30 Nov: prepared
and off, so the live A/B of the question after the contact keeps collecting its data first.

Off: everything as it is. On: the new arm's "confirm" is asked with a city; "Boston" (or "Athens") is where they fly
from and Amsterdam the trip's; "No, Honolulu" makes Honolulu the destination; "Different destination" asks where to.

Every contact, route and date here is invented."""

import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags  # noqa: E402
from app.models.trip_context import TripContext  # noqa: E402
from app.pipeline import after_contact, card_buttons  # noqa: E402
from app.services import card_words  # noqa: E402
from tests.test_after_contact_ask import _tap  # noqa: E402
from tests.test_card_buttons import _buttons_patches, _conv, _req  # noqa: E402

SAVED = "I've saved +13125550100 for texts, and an agent will write to you within about 30 minutes."


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    flags._reset_for_tests()
    monkeypatch.delenv("AFTER_CONTACT_CITY_FIRST", raising=False)
    saved = dict(card_buttons.CARD_BUTTONS_HEALTH)
    answers = dict(after_contact.ANSWER_HEALTH)
    card_buttons.CARD_BUTTONS_HEALTH.update({k: 0 for k in saved})
    after_contact.ANSWER_HEALTH.update({k: 0 for k in answers})
    yield
    card_buttons.CARD_BUTTONS_HEALTH.clear()
    card_buttons.CARD_BUTTONS_HEALTH.update(saved)
    after_contact.ANSWER_HEALTH.clear()
    after_contact.ANSWER_HEALTH.update(answers)
    flags._reset_for_tests()


def _amsterdam_page(**trip):
    return _conv({"proactive_trigger": "ads", "proactive_trip": TripContext(
        source="title", destination_name="Amsterdam", **trip).model_dump(mode="json")})


def _ago(minutes: float = 1.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _city_ask() -> dict:
    """ "For Amsterdam, what city would you fly from?", asked a minute ago."""
    return {"arm": "next", "shown": "next", "next": "from_city", "awaits": ["origin", "destination"],
            "place": "Amsterdam", "code": "AMS", "at": _ago(), "message_id": "m0"}


# ── The question ─────────────────────────────────────────────────────────────


class TestTheQuestion:
    @pytest.mark.asyncio
    async def test_off_the_question_is_as_it_was(self, monkeypatch):
        out, _, record = await _tap(monkeypatch, 100, _amsterdam_page(), lead={"id": "L1", "intent_signals": {}})
        assert out.message == SAVED + " Are you looking to fly to Amsterdam? If so, what city are you leaving from?"
        assert out.buttons is None
        assert record.await_args.args[1][card_buttons.ASK_KEY]["next"] == "confirm"

    @pytest.mark.asyncio
    async def test_on_one_question_a_city_answers_and_a_button_for_another_destination(self, monkeypatch):
        monkeypatch.setenv("AFTER_CONTACT_CITY_FIRST", "true")
        out, _, record = await _tap(monkeypatch, 100, _amsterdam_page(), lead={"id": "L1", "intent_signals": {}})
        assert out.message == SAVED + " For Amsterdam, what city would you fly from?"
        assert [(b["kind"], b["label"]) for b in out.buttons] == [("change_trip", "Different destination")]
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        assert (ask["arm"], ask["shown"], ask["next"], ask["awaits"], ask["place"], ask["code"]) == (
            "next", "next", "from_city", ["origin", "destination"], "Amsterdam", "AMS")

    @pytest.mark.asyncio
    async def test_on_the_other_arm_keeps_its_words_and_records_what_the_new_ones_ask(self, monkeypatch):
        monkeypatch.setenv("AFTER_CONTACT_CITY_FIRST", "true")
        out, _, record = await _tap(monkeypatch, 0, _amsterdam_page(), lead={"id": "L1", "intent_signals": {}})
        assert "For Amsterdam" not in out.message and out.buttons is None
        ask = record.await_args.args[1][card_buttons.ASK_KEY]
        assert (ask["arm"], ask["shown"], ask["next"]) == ("same", "same", "from_city")

    @pytest.mark.asyncio
    async def test_control_on_with_the_origin_known_the_question_is_as_it_was(self, monkeypatch):
        monkeypatch.setenv("AFTER_CONTACT_CITY_FIRST", "true")
        out, _, record = await _tap(monkeypatch, 100, _amsterdam_page(),
                                    lead={"id": "L1", "intent_signals": {}, "origin_code": "ORD"})
        assert out.message == SAVED + " Are you looking to fly to Amsterdam?"
        assert record.await_args.args[1][card_buttons.ASK_KEY]["next"] == "confirm_only"

    @pytest.mark.asyncio
    async def test_control_on_with_no_city_from_the_page_the_question_is_as_it_was(self, monkeypatch):
        monkeypatch.setenv("AFTER_CONTACT_CITY_FIRST", "true")
        conv = _conv({"proactive_trigger": "ads",
                      "proactive_trip": TripContext(source="title", destination_name="Europe").model_dump(mode="json")})
        out, _, record = await _tap(monkeypatch, 100, conv, lead={"id": "L1", "intent_signals": {}})
        assert out.message.endswith("where in Europe are you headed? City names are fine.")
        assert record.await_args.args[1][card_buttons.ASK_KEY]["next"] == "region"

    @pytest.mark.parametrize("lang, question, button", [
        ("es", " Para Ámsterdam, ¿desde qué ciudad volaría?", "Otro destino"),
        ("fr", " Pour Amsterdam, de quelle ville partiriez-vous ?", "Autre destination"),
    ])
    def test_in_spanish_and_french(self, lang, question, button):
        place = "Ámsterdam" if lang == "es" else "Amsterdam"
        words = card_words.channel_done_next("sms", "+13125550100", lang, True, "from_city", place)
        assert words.endswith(question)
        assert card_words.from_city_buttons(lang) == [{"kind": "change_trip", "label": button}]

    def test_with_no_place_the_route_is_asked(self):
        words = card_words.channel_done_next("email", "ana@example.com", "en", True, "from_city", None)
        assert words.endswith(" Where are you flying from, and where to? City names are fine.")

    def test_unreadable_flags_keep_the_question_as_it_is(self):
        with patch("app.flags.flag", side_effect=RuntimeError("no flags")):
            assert card_words.city_first() is False


# ── The answer ───────────────────────────────────────────────────────────────

ASK = {"next": "from_city", "shown": "next", "place": "Amsterdam", "code": "AMS"}


class TestTheAnswer:
    @pytest.mark.parametrize("text, filled", [
        # A city alone is where they fly from, wherever it lies; the page's city is the trip's.
        ("Boston", {"origin": "BOS", "destination": "AMS"}),
        ("Athens", {"origin": "ATH", "destination": "AMS"}),
        ("boston please", {"origin": "BOS", "destination": "AMS"}),
        # Not Amsterdam: the place said instead is where they go, the origin still to ask.
        ("No, Honolulu", {"destination": "HNL"}),
        ("Honolulu, not Amsterdam", {"destination": "HNL"}),
        # Yes alone: Amsterdam is the trip's.
        ("Yes", {"destination": "AMS"}),
    ])
    def test_what_the_answer_fills(self, text, filled):
        assert after_contact.answer_to_ask(text, ASK, {}) == filled

    @pytest.mark.parametrize("text", [
        "Amsterdam",              # the page's city again: nothing new
        "Boston or Chicago",      # two cities: the AI's reading and the agent's
        "No",                     # not Amsterdam, and nothing instead
        "maybe later",
    ])
    def test_control_nothing_is_filled(self, text):
        assert after_contact.answer_to_ask(text, ASK, {}) == {}

    def test_from_boston_said_with_its_word_makes_amsterdam_the_trips(self):
        # The origin read by its word ("from"): the side the lead has none of, and the page's city the destination.
        reading = after_contact.trip_fills("From Boston", _extracted(), {"id": "L1"}, ASK)
        assert reading == {"origin": "BOS", "destination": "AMS"}

    def test_control_the_confirm_question_leaves_a_city_elsewhere_as_before(self):
        assert after_contact.answer_to_ask("Athens", {**ASK, "next": "confirm"}, {}) == {}

    def test_a_side_already_known_is_never_filled_again(self):
        assert after_contact.answer_to_ask("Boston", ASK, {"origin_code": "ORD"}) == {}
        assert after_contact.answer_to_ask("Boston", ASK, {"destination_code": "FCO"}) == {"origin": "BOS"}


def _extracted(text="From Boston"):
    from app.pipeline.entity_extractor import extract_entities

    return extract_entities(text)


# ── "Different destination" ──────────────────────────────────────────────────


async def _press(kind, label, ask, recorded=True):
    conv = _conv({after_contact.ASK_KEY: {"arm": "next", "shown": "next", "awaits": [], "at": _ago(),
                                          "message_id": "m0", **ask}})
    saved, ps = _buttons_patches(conv)
    record = AsyncMock(return_value=recorded)
    ps.append(patch("app.db.supabase.patch_conversation_presence", new=record))
    started = [p.start() for p in ps]
    try:
        out = await card_buttons.answer(_req(kind, label), label, {})
    finally:
        for p in ps:
            p.stop()
    return out, saved, started[3], record


class TestADifferentDestination:
    @pytest.mark.asyncio
    async def test_the_tap_asks_where_to_and_its_answer_is_the_destination(self):
        out, saved, write, record = await _press(
            "change_trip", "Different destination", {"next": "from_city", "place": "Amsterdam", "code": "AMS"})
        assert [r["content"] for r in saved.rows] == ["Different destination", "Of course. Where would you like to fly to?"]
        assert out.message == "Of course. Where would you like to fly to?" and out.buttons is None
        write.assert_not_awaited()                                                # nothing on the lead yet
        patch_ = record.await_args.args[1]
        assert patch_[after_contact.TAP_KEY]["kind"] == "other_destination"
        assert patch_[after_contact.TAP_KEY]["user_message_id"] == saved.rows[0]["id"]
        follow = patch_[after_contact.FOLLOWUP_KEY]
        # Recorded before it is asked (CodeRabbit #302): the message that asks it is not saved yet.
        assert (follow["next"], follow["awaits"], follow["message_id"]) == ("destination", ["destination"], None)
        assert card_buttons.CARD_BUTTONS_HEALTH["other_destination"] == 1
        # The answer to "Where would you like to fly to?": the destination.
        assert after_contact.answer_to_ask("Rome", {"next": "destination", "followup": True}, {}) == {"destination": "FCO"}

    @pytest.mark.asyncio
    async def test_a_question_not_recorded_asks_both_ends_and_is_counted(self):
        """CodeRabbit #302: with "For Amsterdam, what city would you fly from?" still recorded, a city written after
        "Where would you like to fly to?" would be read as the origin. Not recorded: both ends are asked, which that
        question reads in their order ("Boston to Rome")."""
        out, saved, _, _ = await _press(
            "change_trip", "Different destination", {"next": "from_city", "place": "Amsterdam", "code": "AMS"},
            recorded=False)
        assert out.message == "Of course. Where are you flying from, and where to? City names are fine."
        assert saved.rows[-1]["content"] == out.message
        assert card_buttons.CARD_BUTTONS_HEALTH["other_destination_unrecorded"] == 1
        # The answer "Boston to Rome" is read in its order, and the question still waiting adds nothing to it:
        # Amsterdam does not become the destination.
        reading = _extracted("Boston to Rome")
        assert (reading.origin_code, reading.destination_code) == ("BOS", "FCO")
        assert after_contact.trip_fills("Boston to Rome", reading, {"id": "L1"}, ASK) == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("history, text, side", [
        # The tap saved, its follow-up not recorded, our question for both ends not saved either: the tap's own words
        # turn the city question down (CodeRabbit #302, round 2), and a city alone fills nothing.
        ([{"role": "user", "content": "Different destination"}], "Boston", {}),
        ([{"role": "user", "content": "Otro destino"}], "Boston", {}),
        # Our question for both ends after it, in any language.
        ([{"role": "ai", "content": "Of course. Where are you flying from, and where to? City names are fine."}],
         "Boston", {}),
        ([{"role": "ai", "content": "Por supuesto. ¿Desde qué ciudad vuela y a cuál? Basta con el nombre de la ciudad."}],
         "Boston", {}),
        # Both ends, in their order.
        ([{"role": "user", "content": "Different destination"}], "Boston to Rome", {"origin": "BOS", "destination": "FCO"}),
        # Control: under the city question itself, a city alone is where they fly from, and Amsterdam the trip's.
        ([{"role": "ai", "content": "I've saved +13125550100 for texts. For Amsterdam, what city would you fly from?"}],
         "Boston", {"origin": "BOS", "destination": "AMS"}),
    ])
    async def test_a_city_after_amsterdam_was_turned_down_is_not_read_as_the_origin(self, history, text, side):
        from tests.test_after_email_chat import _ai_turn

        ents, _ = await _ai_turn(text, history=history, meta={after_contact.ASK_KEY: _city_ask()},
                                 lead={"intent_signals": {}})
        assert {k: ents.get(k) for k in ("origin", "destination") if ents.get(k)} == side

    @pytest.mark.parametrize("history, kind", [
        ([{"role": "user", "content": "Different destination"}], after_contact.ROUTE_REST),
        ([{"role": "user", "content": "autre destination"}], after_contact.ROUTE_REST),
        ([{"role": "ai", "content": "Bien sûr. De quelle ville partez-vous, et pour où ? Le nom des villes suffit."}],
         after_contact.ROUTE_REST),
        # Said before the question was asked: not an answer to it.
        ([{"role": "user", "content": "Different destination", "created_at": "2020-01-01T00:00:00+00:00"}],
         "from_city"),
        ([{"role": "user", "content": "Boston"}], "from_city"),
        ([], "from_city"),
        (None, "from_city"),
    ])
    def test_what_turns_the_city_question_down(self, history, kind):
        assert after_contact.as_answered(_city_ask(), history)["next"] == kind

    def test_control_other_questions_and_the_recorded_follow_up_stay_as_they_are(self):
        tapped = [{"role": "user", "content": "Different destination"}]
        assert after_contact.as_answered({**_city_ask(), "next": "confirm"}, tapped)["next"] == "confirm"
        follow = {"next": "destination", "followup": True, "at": _ago()}
        assert after_contact.as_answered(follow, tapped) == follow
        assert after_contact.as_answered(None, tapped) is None

    @pytest.mark.asyncio
    async def test_the_agents_path_reads_the_tap_too(self):
        """operator_card and save_details read the question through open_ask: the same reading (CodeRabbit #302)."""
        conv = {"id": "c1", "metadata": {after_contact.ASK_KEY: _city_ask()}}
        with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value=conv)), \
                patch("app.db.supabase.get_messages_after",
                      new=AsyncMock(return_value=[{"role": "user", "content": "Different destination"}])):
            assert (await after_contact.open_ask("c1"))["next"] == after_contact.ROUTE_REST
        with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value=conv)), \
                patch("app.db.supabase.get_messages_after", new=AsyncMock(return_value=[])):
            assert (await after_contact.open_ask("c1"))["next"] == "from_city"

    @pytest.mark.asyncio
    async def test_messages_that_cannot_be_read_never_make_a_city_the_origin(self, caplog):
        conv = {"id": "c1", "metadata": {after_contact.ASK_KEY: _city_ask()}}

        async def _down(_cid, _after=None, raise_errors=False):
            # As the real reader: no messages, unless the caller asks for the failure (CodeRabbit #302).
            if raise_errors:
                raise RuntimeError("down")
            return []

        with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value=conv)), \
                patch("app.db.supabase.get_messages_after", new=_down):
            assert (await after_contact.open_ask("c1"))["next"] == after_contact.ROUTE_REST
        assert after_contact.ANSWER_HEALTH["ask_unread"] == 1

    @pytest.mark.asyncio
    async def test_the_reader_tells_a_failed_read_from_no_messages(self, caplog):
        """CodeRabbit #302, round 3: the reader caught a failed read and gave back no messages, so the tap could not be
        seen and the city question stayed the origin's. It is logged now, and raises for a caller that asks."""
        from app.db import supabase as db

        with patch("app.db.supabase._run_sync", new=AsyncMock(side_effect=RuntimeError("down"))), \
                patch("app.db.supabase.get_client", return_value=object()):
            assert await db.get_recent_messages("c1", limit=10) == []
            with pytest.raises(RuntimeError):
                await db.get_recent_messages("c1", limit=10, raise_errors=True)
        assert "get_recent_messages failed conv=c1: RuntimeError" in caplog.text
        # open_ask asks for the failure: the question reads as the route's, and the miss is counted.
        conv = {"id": "c1", "metadata": {after_contact.ASK_KEY: _city_ask()}}
        with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value=conv)), \
                patch("app.db.supabase._run_sync", new=AsyncMock(side_effect=RuntimeError("down"))), \
                patch("app.db.supabase.get_client", return_value=object()):
            assert (await after_contact.open_ask("c1"))["next"] == after_contact.ROUTE_REST
        assert after_contact.ANSWER_HEALTH["ask_unread"] == 1

    @pytest.mark.asyncio
    async def test_the_pipeline_whose_history_cannot_be_read_never_makes_a_city_the_origin(self):
        """The same failure in the model's turn: the history is read as none, as before, the miss is counted
        (PIPELINE_HEALTH history_unread), and "Boston" fills nothing under the city question when its own messages
        cannot be read either (CodeRabbit #302)."""
        from app.pipeline.orchestrator import PIPELINE_HEALTH
        from tests.test_after_email_chat import _ai_turn

        before = PIPELINE_HEALTH["history_unread"]
        ents, _ = await _ai_turn("Boston", history=RuntimeError("down"), meta={after_contact.ASK_KEY: _city_ask()},
                                 lead={"intent_signals": {}})
        assert not ents.get("origin") and not ents.get("destination")
        assert PIPELINE_HEALTH["history_unread"] == before + 1
        # Control: read, with nothing that turned the question down, "Boston" is where they fly from.
        ents, _ = await _ai_turn("Boston", history=[], meta={after_contact.ASK_KEY: _city_ask()},
                                 lead={"intent_signals": {}})
        assert (ents.get("origin"), ents.get("destination")) == ("BOS", "AMS")
        assert PIPELINE_HEALTH["history_unread"] == before + 1

    @pytest.mark.asyncio
    async def test_the_city_question_is_read_apart_from_the_turn_s_history(self):
        """The city question reads its own messages, since it was asked (after_contact.read_ask, CodeRabbit #302):
        the turn's ten messages unread no longer decide it, and its own messages unread do, whatever the turn read."""
        from app.pipeline.orchestrator import PIPELINE_HEALTH
        from tests.test_after_email_chat import _ai_turn

        history_before, ask_before = PIPELINE_HEALTH["history_unread"], after_contact.ANSWER_HEALTH["ask_unread"]
        # The turn's history unread, the question's messages read and nothing turned it down: "Boston" is the origin.
        ents, _ = await _ai_turn("Boston", history=RuntimeError("down"), since=[],
                                 meta={after_contact.ASK_KEY: _city_ask()}, lead={"intent_signals": {}})
        assert (ents.get("origin"), ents.get("destination")) == ("BOS", "AMS")
        assert PIPELINE_HEALTH["history_unread"] == history_before + 1
        assert after_contact.ANSWER_HEALTH["ask_unread"] == ask_before
        # The turn's history read, the question's messages unread: the route's, never a city taken as the origin, and
        # the miss is counted where the question's misses are.
        ents, _ = await _ai_turn("Boston", history=[], since=RuntimeError("down"),
                                 meta={after_contact.ASK_KEY: _city_ask()}, lead={"intent_signals": {}})
        assert not ents.get("origin") and not ents.get("destination")
        assert after_contact.ANSWER_HEALTH["ask_unread"] == ask_before + 1
        assert PIPELINE_HEALTH["history_unread"] == history_before + 1

    @pytest.mark.asyncio
    async def test_a_tap_further_back_than_ten_messages_still_turns_the_question_down(self):
        """CodeRabbit #302: the city question waits 30 minutes, and the last ten messages lost a "Different destination"
        said before them: a city said then was the origin again, and the page's city the destination. Every message
        since the question was asked is read now."""
        ask = _city_ask()
        conv = {"id": "c1", "metadata": {after_contact.ASK_KEY: ask}}
        chatter = [{"role": r, "content": f"line {i}"} for i in range(30) for r in ("user", "ai")]
        read_after = AsyncMock(return_value=[{"role": "user", "content": "Different destination"}, *chatter])
        with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value=conv)), \
                patch("app.db.supabase.get_messages_after", new=read_after):
            assert (await after_contact.open_ask("c1"))["next"] == after_contact.ROUTE_REST
        # Read from the question's own time on.
        assert read_after.await_args.args == ("c1", ask["at"])

    @pytest.mark.asyncio
    async def test_the_pipeline_reads_the_tap_further_back_than_its_ten_messages(self):
        from tests.test_after_email_chat import _ai_turn

        tap = [{"role": "user", "content": "Different destination"}]
        chatter = [{"role": r, "content": f"line {i}"} for i in range(5) for r in ("user", "ai")]
        # The turn's ten messages no longer hold the tap; the messages since the question do.
        ents, _ = await _ai_turn("Boston", history=chatter, since=tap + chatter,
                                 meta={after_contact.ASK_KEY: _city_ask()}, lead={"intent_signals": {}})
        assert not ents.get("origin") and not ents.get("destination")
        # Control: nothing turned it down since it was asked, and "Boston" is where they fly from.
        ents, _ = await _ai_turn("Boston", history=chatter, since=chatter,
                                 meta={after_contact.ASK_KEY: _city_ask()}, lead={"intent_signals": {}})
        assert (ents.get("origin"), ents.get("destination")) == ("BOS", "AMS")

    def test_unread_turns_only_the_city_question_down(self):
        assert after_contact.as_answered(_city_ask(), None, unread=True)["next"] == after_contact.ROUTE_REST
        assert after_contact.as_answered({**_city_ask(), "next": "origin"}, None, unread=True)["next"] == "origin"
        follow = {"next": "destination", "followup": True, "at": _ago()}
        assert after_contact.as_answered(follow, None, unread=True) == follow
        assert after_contact.as_answered(None, None, unread=True) is None

    @pytest.mark.asyncio
    async def test_control_another_question_reads_no_messages(self):
        conv = {"id": "c1", "metadata": {after_contact.ASK_KEY: {**_city_ask(), "next": "origin"}}}
        read, read_after = AsyncMock(return_value=[]), AsyncMock(return_value=[])
        with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value=conv)), \
                patch("app.db.supabase.get_recent_messages", new=read), \
                patch("app.db.supabase.get_messages_after", new=read_after):
            assert (await after_contact.open_ask("c1"))["next"] == "origin"
        read.assert_not_awaited()
        read_after.assert_not_awaited()

    @pytest.mark.parametrize("text, known, filled", [
        # Two places with no word of their own, in their order ("Boston to Rome" is the extractor's, with its roles).
        ("Boston, Rome", {}, {"origin": "BOS", "destination": "FCO"}),
        ("Rome", {"origin_code": "BOS"}, {"destination": "FCO"}),
        ("Boston", {"destination_code": "FCO"}, {"origin": "BOS"}),
        ("Boston", {}, {}),                                            # from, or to? nothing guessed
        ("Boston", {"origin_code": "BOS"}, {}),                        # the side it already has
    ])
    def test_the_route_s_sides_still_missing(self, text, known, filled):
        assert after_contact.answer_to_ask(text, {"next": after_contact.ROUTE_REST}, known) == filled

    @pytest.mark.asyncio
    async def test_control_change_trip_under_the_dates_question_is_as_it_was(self):
        out, _, _, record = await _press("change_trip", "Change trip", {
            "next": "flex", "dates": {"depart": "2027-05-12", "back": "2027-06-01"}})
        assert out.message == "Of course. What would you like to change?"
        assert record.await_args.args[1][after_contact.TAP_KEY]["kind"] == "change_trip"

    @pytest.mark.asyncio
    async def test_control_another_dates_button_under_the_city_question_is_the_models(self):
        out, saved, _, _ = await _press("keep_dates", "Keep these dates",
                                        {"next": "from_city", "place": "Amsterdam", "code": "AMS"})
        assert out is None and saved.rows == []
        assert card_buttons.CARD_BUTTONS_HEALTH["dates_unasked"] == 1
