"""What a client writes once their contact is on the chat (app.pipeline.after_contact, app.api.chat).

The cruise chat (29 Nov 2026): after the email, a wish, a change and a smile. None reached the lead the agent
reads, and the smile got a second goodbye. Every name, address and message here is invented.
"""

import asyncio
import os
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline import after_contact  # noqa: E402

CID = "aaaaaaaa-bbbb-4ccc-8ddd-000000000429"

# Dates are relative to today: the suite also runs 120 days ahead (--as-of). A month seven months away, its
# days written the way a client writes them ("June 22"), and the day each one reads as.
_AHEAD = __import__("datetime").date.today() + timedelta(days=210)
MONTH = _AHEAD.strftime("%B")


def day(n: int) -> str:
    return _AHEAD.replace(day=n).isoformat()


def short(n: int) -> str:
    return f"{n} {_AHEAD.strftime('%b')}"


# ── A thanks, an "ok", a smile ───────────────────────────────


@pytest.mark.parametrize("text", [
    "thanks", "Thank you!", "Thanks so much 😊", ":)", "🙂", "👍", "ok", "OK 👍", "Perfect, thank you", "great thanks",
    "thank you for your help", "Cheers!", "ok thanks bye", "Gracias", "merci beaucoup", "Sounds good!", "<3",
    "Thanks!!!", "Got it, thanks", "lovely, thanks", "Have a nice day", "yes",
])
def test_a_thanks_or_a_smile(text):
    assert after_contact.is_social_ack(text)


@pytest.mark.parametrize("text", [
    "ok?", "thanks, and an aisle seat please", "thanks, we are 3", "ok from Chicago", "Thank you, when will they call?",
    "We'd prefer to fly overnight", "no thanks", "maybe", "2 of us", "Actually, the return is from Rome",
    "ok but can you check march", "", "   ", "Hello", None,
])
def test_anything_more_is_no_thanks(text):
    assert not after_contact.is_social_ack(text)


@pytest.mark.parametrize("text", [
    "k" * 32 + "x", "ok" + "k" * 30 + "x", "thanks " + "k" * 30 + "y", "so" * 16 + "x", "good bye " * 8 + "x",
])
def test_a_run_of_letters_is_read_at_once(text):
    # Pieces run together, with a letter no piece ends on: the matcher tried every way to cut the run, 32 "k" took
    # seconds and 79 never ended, all on the worker that answers every chat (CodeRabbit #301, Critical).
    started = time.perf_counter()
    assert not after_contact.is_social_ack(text)
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("text", ["bye bye", "Good bye!", "goodbye", "ok ok", "kk", "thank you, bye bye 👋"])
def test_two_pieces_in_a_goodbye_are_still_a_goodbye(text):
    assert after_contact.is_social_ack(text)


def test_only_a_question_mark_asks():
    assert after_contact.asks_something("Would you like me to add insurance?")
    assert not after_contact.asks_something("Your consultant will reach out soon. Let me know if there's anything else.")
    assert not after_contact.asks_something(None)


# ── What a message puts on the lead (save_details) ───────────

LEAD = {"id": "L1", "origin_code": "IND", "destination_code": None, "cabin_class": "first", "passengers": 2,
        "return_date": day(20), "trip_notes": {"page_trip": {"destination_code": "BCN"}}}


async def _save(message, *, written=True, lead=LEAD):
    write = AsyncMock(return_value=written)
    read = AsyncMock(return_value=dict(lead) if isinstance(lead, dict) else lead)
    with patch("app.services.lead_service.update_lead_from_entities", new=write), \
         patch("app.services.lead_service.get_or_create_lead", new=read):
        saved = await after_contact.save_details(CID, message)
    return saved, write, read


@pytest.mark.asyncio
async def test_a_wish_goes_on_the_lead_and_is_named_back():
    saved, write, read = await _save("We'd prefer to fly overnight, with lay down seats for bed")
    write.assert_awaited_once_with(CID, {"must_haves": "lie-flat seat; overnight flight"})
    read.assert_not_awaited()  # a wish needs no lead to be read
    assert after_contact.noted(saved) == (
        "Noted: lie-flat seat and overnight flight. Your consultant will see it with your request.")


@pytest.mark.asyncio
async def test_a_stop_limit_goes_on_the_lead_and_is_named_back():
    """#3932 (29 Nov 2026): "maximum one stop" reached nobody, and the agent asked again."""
    saved, write, read = await _save("Maximum one stop please")
    write.assert_awaited_once_with(CID, {"max_stops": 1})
    read.assert_not_awaited()
    assert after_contact.noted(saved) == "Noted: at most 1 stop. Your consultant will see it with your request."


@pytest.mark.asyncio
async def test_the_way_back_is_a_note_and_the_route_stays():
    saved, write, _ = await _save("Actually, the return is from Rome")
    entities = write.await_args.args[1]
    assert entities == {"_note_lines": ["Return from Rome (airport not confirmed)"]}
    assert after_contact.noted(saved) == "Noted: return from Rome. Your consultant will confirm the airport."


@pytest.mark.asyncio
async def test_a_change_said_in_so_many_words():
    saved, write, _ = await _save("Actually, make it 3 of us")
    assert write.await_args.args[1]["passengers"] == 3
    assert saved.labels == ["3 travellers"]


@pytest.mark.asyncio
async def test_a_date_change_reads_the_day_against_the_trip():
    saved, write, _ = await _save(f"Sorry, we fly back on {MONTH} 22 instead")
    entities = write.await_args.args[1]
    assert entities.get("return_date") == day(22) and "departure_date" not in entities
    assert f"back {short(22)}" in saved.labels


@pytest.mark.asyncio
async def test_the_same_numbers_without_a_change_word_change_nothing():
    """"There will be 3 of us" may be a question, a wish or a correction: the message is kept for the
    consultant, the lead stays (rule 5: the branch not taken)."""
    saved, write, read = await _save(f"Can you also check {MONTH} 2? There will be 3 of us")
    write.assert_not_awaited()
    read.assert_not_awaited()
    assert saved.labels == [] and not saved.failed


@pytest.mark.asyncio
async def test_an_impossible_change_is_not_guessed():
    # The trip holds no departure yet: the new return reads one way, and goes.
    saved, write, _ = await _save(f"Actually we return on {MONTH} 1")
    assert write.await_args.args[1]["return_date"] == day(1) and saved.labels == [f"back {short(1)}"]
    # A return before the departure the trip holds reads two ways: kept for the consultant, nothing written.
    saved, write, _ = await _save(f"Actually we return on {MONTH} 1", lead={**LEAD, "departure_date": day(9)})
    write.assert_not_awaited()
    assert saved.labels == [] and not saved.failed


ROUND_TRIP = {"id": "L1", "origin_code": "JFK", "destination_code": "LHR", "trip_type": "round_trip",
              "departure_date": day(5), "return_date": day(20), "passengers": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("message, note", [
    ("Also, sorry, add a flight from Paris to Rome", "Added leg: Paris → Rome (client-stated)"),
    # After the trip's return: still a leg, and its date is the note's (CodeRabbit #298, the second look).
    (f"Also, sorry, add a flight from Paris to Rome on {MONTH} 25",
     f"Added leg: Paris → Rome, 25 {_AHEAD.strftime('%b')} (client-stated)"),
])
async def test_an_added_leg_is_a_note_and_the_route_stays(message, note):
    """CodeRabbit #298: "Also, sorry, add a flight from CDG to FCO" made JFK→LHR into CDG→FCO."""
    saved, write, _ = await _save(message, lead=ROUND_TRIP)
    entities = write.await_args.args[1]
    assert "origin" not in entities and "destination" not in entities
    assert "departure_date" not in entities and "return_date" not in entities
    assert entities["_note_lines"] == [note]
    assert saved.labels == ["an added flight Paris to Rome"]


@pytest.mark.asyncio
async def test_a_new_route_said_as_a_change_is_still_the_route():
    """Rule 5: "actually" replaces the route; no leg is added."""
    saved, write, _ = await _save("Actually, from Boston to Rome", lead=ROUND_TRIP)
    entities = write.await_args.args[1]
    assert entities.get("origin") == "BOS" and entities.get("destination") == "FCO"
    assert "_note_lines" not in entities


@pytest.mark.asyncio
async def test_one_way_said_of_the_trip_makes_it_one_way():
    """CodeRabbit #298: "Actually, make it one way" kept the round trip and its return."""
    saved, write, _ = await _save("Actually, make it one way", lead=ROUND_TRIP)
    entities = write.await_args.args[1]
    assert entities["trip_type"] == "one_way" and entities["_clear_return_date"] is True
    assert saved.labels == ["one way"]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["Sorry, just a single traveller now", "Actually, make it 1 of us"])
async def test_a_single_traveller_is_no_one_way(message):
    """Rule 5: "single" said of a traveller never touches the trip's type or its return."""
    saved, write, _ = await _save(message, lead=ROUND_TRIP)
    entities = write.await_args.args[1] if write.await_args else {}
    assert "trip_type" not in entities and "_clear_return_date" not in entities


@pytest.mark.asyncio
async def test_a_write_that_fails_is_told_to_the_caller():
    saved, write, _ = await _save("We'd prefer an aisle seat", written=False)
    write.assert_awaited_once()
    assert saved.failed and saved.labels == []


@pytest.mark.asyncio
async def test_a_lead_that_cannot_be_read_keeps_the_change_off_and_says_so():
    saved, write, _ = await _save("Actually, make it 3 of us", lead=None)
    write.assert_not_awaited()
    assert saved.failed


def test_the_reply_has_no_long_dash():
    text = after_contact.noted(after_contact.Saved(labels=["aisle seat", "travel insurance", "return from Rome"],
                                                   airport=True))
    assert "—" not in text and "–" not in text
    assert text == ("Noted: aisle seat, travel insurance and return from Rome. "
                    "Your consultant will confirm the airport.")


# ── After the closing (_post_sale_reply) ─────────────────────


def _ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


class _Rows:
    """A conversation's rows: get_recent_messages reads them, add_message adds to them."""

    def __init__(self, rows, fail=None):
        self.rows, self.added, self.fail = list(rows), [], fail

    async def recent(self, cid, limit=5, **_):
        await asyncio.sleep(0)
        return [dict(r) for r in self.rows[-limit:]]

    async def add(self, cid, role, content, model_used=None, cost=0.0, **_):
        await asyncio.sleep(0)
        if role == self.fail:
            return None
        row = {"id": f"m{len(self.rows)}", "role": role, "content": content, "created_at": _ago(0)}
        self.rows.append(row)
        self.added.append((role, content))
        return row


CLOSED = [{"id": "u1", "role": "user", "content": "client@example.com", "created_at": _ago(300)},
          {"id": "a1", "role": "ai", "content": "Thank you! Your consultant will email you soon.",
           "created_at": _ago(290)}]


async def _after_closing(messages, rows, saved=None):
    from app.api import chat as chat_api

    save = AsyncMock(return_value=saved if saved is not None else after_contact.Saved())
    with patch.object(chat_api.db, "get_recent_messages", new=rows.recent), \
         patch.object(chat_api.conversation_service, "add_message", new=rows.add), \
         patch("app.services.closing.is_within_team_hours", return_value=True), \
         patch("app.pipeline.after_contact.save_details", new=save):
        out = [await chat_api._post_sale_reply(CID, m) for m in messages]
    return out, save


@pytest.mark.asyncio
async def test_a_thanks_after_the_closing_is_kept_and_not_answered():
    from app.api import chat as chat_api

    before = dict(chat_api.POST_SALE_HEALTH)
    rows = _Rows(CLOSED)
    [out], save = await _after_closing([":)"], rows)
    assert rows.added == [("user", ":)")]  # no answer stored: no second goodbye
    assert out.message == "" and out.type == "post_sale" and out.message_id is None
    save.assert_not_awaited()
    assert chat_api.POST_SALE_HEALTH["acks"] == before["acks"] + 1


@pytest.mark.asyncio
async def test_the_widget_s_resend_of_a_thanks_adds_nothing_and_says_nothing():
    rows = _Rows(CLOSED)
    out, _ = await _after_closing([":)", ":)"], rows)
    assert rows.added == [("user", ":)")]
    assert [o.message for o in out] == ["", ""]


@pytest.mark.asyncio
async def test_a_wish_after_the_closing_is_named_back_once_saved():
    from app.api import chat as chat_api

    before = chat_api.POST_SALE_HEALTH["noted"]
    rows = _Rows(CLOSED)
    saved = after_contact.Saved(labels=["lie-flat seat", "overnight flight"])
    [out], save = await _after_closing(["We'd prefer to fly overnight, with lay down seats for bed"], rows, saved)
    save.assert_awaited_once_with(CID, "We'd prefer to fly overnight, with lay down seats for bed")
    reply = "Noted: lie-flat seat and overnight flight. Your consultant will see it with your request."
    assert rows.added == [("user", "We'd prefer to fly overnight, with lay down seats for bed"), ("ai", reply)]
    assert out.message == reply and out.message_id == rows.rows[-1]["id"]
    assert chat_api.POST_SALE_HEALTH["noted"] == before + 1


@pytest.mark.asyncio
async def test_a_resend_of_the_wish_saves_it_once():
    rows = _Rows(CLOSED)
    saved = after_contact.Saved(labels=["aisle seat"])
    out, save = await _after_closing(["An aisle seat please", "An aisle seat please"], rows, saved)
    save.assert_awaited_once()
    assert [r for r, _ in rows.added] == ["user", "ai"]
    assert out[0].message == out[1].message == rows.rows[-1]["content"]


@pytest.mark.asyncio
async def test_a_lead_that_did_not_take_the_wish_gets_the_plain_receipt_and_is_counted(caplog):
    from app.api import chat as chat_api

    before = chat_api.POST_SALE_HEALTH["card_failed"]
    rows = _Rows(CLOSED)
    [out], _ = await _after_closing(["We need a wheelchair at the airport"], rows, after_contact.Saved(failed=True))
    assert out.message == "Thank you! Your consultant will reach out soon."  # received, nothing more promised
    assert chat_api.POST_SALE_HEALTH["card_failed"] == before + 1
    assert "the lead did not take it" in caplog.text and "wheelchair" not in caplog.text


@pytest.mark.asyncio
async def test_a_message_with_nothing_for_the_lead_gets_the_plain_receipt():
    rows = _Rows(CLOSED)
    [out], _ = await _after_closing([f"Can you also check {MONTH} 2?"], rows)
    assert out.message == "Thank you! Your consultant will reach out soon."


# ── Before the closing, once the chat holds the contact (the chat route) ──


def _request() -> MagicMock:
    req = MagicMock()
    req.headers = {}
    req.client = MagicMock(host="127.0.0.1")
    return req


async def _chat(message, rows, *, conv=None, cached=None):
    """One widget message on an AI chat that holds the client's email. Returns (the answer, the pipeline mock,
    the cache lookup mock)."""
    from app.api.chat import chat
    from app.models.chat import ChatRequest, VisitorInfo

    conv = conv or {"id": CID, "status": "active", "mode": "ai", "visitor_id": "visitor-1",
                    "visitor_email": "client@example.com", "metadata": {"site": "bbc"}}
    pipeline = AsyncMock(return_value=MagicMock(conversation_id=CID, message="model words", streaming=False))
    get_cached = MagicMock(return_value=cached)
    with ExitStack() as stack:
        for target, kw in (
            ("app.api.chat.db.count_messages", {"new_callable": AsyncMock, "return_value": 9}),
            ("app.api.chat.db.get_conversation_simple", {"new_callable": AsyncMock, "return_value": conv}),
            ("app.api.chat.db.get_conversation", {"new_callable": AsyncMock, "return_value": conv}),
            ("app.api.chat.db.get_conversation_mode", {"new_callable": AsyncMock, "return_value": "ai"}),
            ("app.api.chat.lead_service.get_or_create_lead", {"new_callable": AsyncMock, "return_value": None}),
            ("app.api.chat.is_blocked", {"new_callable": AsyncMock, "return_value": False}),
            ("app.security.behavior.chat_door", {"new_callable": AsyncMock, "return_value": None}),
            ("app.security.behavior.frustration_door", {"new_callable": AsyncMock, "return_value": None}),
            ("app.api.chat._fire_and_forget", {"side_effect": lambda coro: coro.close()}),
            ("app.services.response_cache.set_cached", {}),
        ):
            stack.enter_context(patch(target, **kw))
        stack.enter_context(patch("app.services.response_cache.get_cached", new=get_cached))
        stack.enter_context(patch("app.api.chat.db.get_recent_messages", new=rows.recent))
        stack.enter_context(patch("app.api.chat.conversation_service.add_message", new=rows.add))
        stack.enter_context(patch("app.api.chat.process_message", new=pipeline))
        resp = await chat(ChatRequest(message=message, conversation_id=CID, tunnel="sales", visitor=VisitorInfo(),
                                      visitor_id="visitor-1"), _request(), None)
    return resp, pipeline, get_cached


WRAPPED = [{"id": "u1", "role": "user", "content": "client@example.com", "created_at": _ago(300)},
           {"id": "a1", "role": "ai", "content": "Thank you! I've passed everything to your consultant.",
            "created_at": _ago(290)}]


@pytest.mark.asyncio
async def test_a_smile_once_the_contact_is_in_gets_no_second_goodbye():
    from app.api import chat as chat_api

    before = chat_api.AFTER_CONTACT_HEALTH["acks"]
    rows = _Rows(WRAPPED)
    resp, pipeline, cache = await _chat(":)", rows)
    assert resp.message == "" and resp.type == "ack"
    assert rows.added == [("user", ":)")]  # kept, once, for the consultant
    pipeline.assert_not_awaited()
    cache.assert_not_called()  # the cache answered a thanks too
    assert chat_api.AFTER_CONTACT_HEALTH["acks"] == before + 1


@pytest.mark.asyncio
async def test_the_widget_s_resend_of_the_smile_is_stored_once():
    rows = _Rows(WRAPPED)
    await _chat(":)", rows)
    resp, pipeline, _ = await _chat(":)", rows)
    assert rows.added == [("user", ":)")] and resp.message == ""
    pipeline.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_ok_to_our_question_is_an_answer():
    rows = _Rows([*WRAPPED[:1], {"id": "a1", "role": "ai", "content": "Shall I add travel insurance to the request?",
                                 "created_at": _ago(290)}])
    _, pipeline, _ = await _chat("ok", rows)
    pipeline.assert_awaited_once()  # the model answers it, as before
    assert rows.added == []  # the pipeline saves it, not this branch


@pytest.mark.asyncio
async def test_a_yes_to_a_new_question_is_an_answer_and_no_resend():
    """CodeRabbit #298: "yes" to two questions in a row within two minutes. The second answers the new question:
    it goes to the model like any answer, and is not swallowed as the widget's retry of the first."""
    from app.api import chat as chat_api

    before = chat_api.AFTER_CONTACT_HEALTH["resends"]
    rows = _Rows([WRAPPED[0], {"id": "u2", "role": "user", "content": "yes", "created_at": _ago(30)},
                  {"id": "a2", "role": "ai", "content": "Shall I add travel insurance to the request?",
                   "created_at": _ago(20)}])
    _, pipeline, _ = await _chat("yes", rows)
    pipeline.assert_awaited_once()
    assert rows.added == []  # the pipeline saves it, not this branch
    assert chat_api.AFTER_CONTACT_HEALTH["resends"] == before


@pytest.mark.asyncio
async def test_a_yes_to_a_later_question_is_an_answer_and_no_resend():
    """CodeRabbit #301: "yes", "Noted.", then "Shall I add insurance?", and "yes" again within two minutes. The
    answer to the first "yes" asked nothing, but our latest message does: the new "yes" answers it and goes to the
    model, it is not swallowed as a retry with "Noted." said again."""
    from app.api import chat as chat_api

    before = chat_api.AFTER_CONTACT_HEALTH["resends"]
    rows = _Rows([{"id": "u2", "role": "user", "content": "yes", "created_at": _ago(40)},
                  {"id": "a2", "role": "ai", "content": "Noted.", "created_at": _ago(35)},
                  {"id": "a3", "role": "agent", "content": "Shall I add travel insurance to the request?",
                   "created_at": _ago(20)}])
    _, pipeline, _ = await _chat("yes", rows)
    pipeline.assert_awaited_once()
    assert rows.added == []  # the pipeline saves it, not this branch
    assert chat_api.AFTER_CONTACT_HEALTH["resends"] == before


@pytest.mark.asyncio
async def test_a_resend_answered_without_a_question_is_still_a_resend():
    """Rule 5: our answer asked nothing, so the same words within two minutes are the widget's retry: the answer
    that send got is said again, and nothing is stored twice."""
    rows = _Rows([WRAPPED[0], {"id": "u2", "role": "user", "content": "thanks", "created_at": _ago(30)},
                  {"id": "a2", "role": "ai", "content": "You're welcome!", "created_at": _ago(20)}])
    resp, pipeline, _ = await _chat("thanks", rows)
    pipeline.assert_not_awaited()
    assert rows.added == [] and resp.message == "You're welcome!" and resp.message_id == "a2"


@pytest.mark.asyncio
async def test_without_a_contact_a_thanks_goes_to_the_model_as_before():
    rows = _Rows(WRAPPED)
    conv = {"id": CID, "status": "active", "mode": "ai", "visitor_id": "visitor-1", "metadata": {"site": "bbc"}}
    _, pipeline, _ = await _chat("thanks", rows, conv=conv)
    pipeline.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_number_kept_to_check_is_a_contact_too():
    rows = _Rows(WRAPPED)
    conv = {"id": CID, "status": "active", "mode": "ai", "visitor_id": "visitor-1",
            "metadata": {"site": "bbc", "phone_to_check": "0412 345 678"}}
    resp, pipeline, _ = await _chat("thank you!", rows, conv=conv)
    assert resp.message == "" and rows.added == [("user", "thank you!")]
    pipeline.assert_not_awaited()


@pytest.mark.asyncio
async def test_more_than_a_thanks_goes_to_the_model():
    rows = _Rows(WRAPPED)
    _, pipeline, _ = await _chat("thanks, and we'd like an aisle seat", rows)
    pipeline.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_smile_that_could_not_be_stored_is_a_503():
    from fastapi import HTTPException

    from app.api import chat as chat_api

    before = chat_api.AFTER_CONTACT_HEALTH["unsaved"]
    rows = _Rows(WRAPPED, fail="user")
    with pytest.raises(HTTPException) as err:
        await _chat(":)", rows)
    assert err.value.status_code == 503
    assert chat_api.AFTER_CONTACT_HEALTH["unsaved"] == before + 1


@pytest.mark.asyncio
async def test_after_the_crm_the_closing_sent_branch_answers_as_a_finished_chat():
    """created_in_crm with the closing sent: the same answer as _post_sale_reply, then the chat completed. Its
    "Noted — we'll include that in your request" said it of every message and wrote nothing."""
    from app.api import chat as chat_api

    conv = {"id": CID, "status": "active", "mode": "ai", "visitor_id": "visitor-1", "visitor_name": "Ana Test",
            "visitor_email": "client@example.com", "visitor_phone": "+13175550100",
            "metadata": {"site": "bbc", "closing_sent_at": _ago(100), "confirmed_at": _ago(120)}}
    lead = {"id": "L1", "created_in_crm": True, "origin_code": "IND", "destination_code": "BCN",
            "departure_date": day(8), "return_date": day(20), "passengers": 2, "cabin_class": "first",
            "trip_type": "round_trip"}
    post = AsyncMock(return_value=chat_api._post_sale_response(CID, "", None))
    update = AsyncMock()
    rows = _Rows(WRAPPED)
    with patch("app.api.chat.lead_service.get_or_create_lead", new=AsyncMock(return_value=lead)), \
         patch("app.api.chat._post_sale_reply", new=post), \
         patch("app.api.chat.db.update_conversation", new=update), \
         patch("app.api.chat._after_contact_ack", new=AsyncMock(return_value=None)):
        from app.api.chat import chat
        from app.models.chat import ChatRequest, VisitorInfo

        with ExitStack() as stack:
            for target, kw in (
                ("app.api.chat.db.count_messages", {"new_callable": AsyncMock, "return_value": 9}),
                ("app.api.chat.db.get_conversation_simple", {"new_callable": AsyncMock, "return_value": conv}),
                ("app.api.chat.db.get_conversation_mode", {"new_callable": AsyncMock, "return_value": "ai"}),
                ("app.api.chat.is_blocked", {"new_callable": AsyncMock, "return_value": False}),
                ("app.security.behavior.chat_door", {"new_callable": AsyncMock, "return_value": None}),
                ("app.security.behavior.frustration_door", {"new_callable": AsyncMock, "return_value": None}),
                ("app.api.chat._fire_and_forget", {"side_effect": lambda coro: coro.close()}),
            ):
                stack.enter_context(patch(target, **kw))
            stack.enter_context(patch("app.api.chat.conversation_service.add_message", new=rows.add))
            resp = await chat(ChatRequest(message=":)", conversation_id=CID, tunnel="sales", visitor=VisitorInfo(),
                                          visitor_id="visitor-1"), _request(), None)
    post.assert_awaited_once_with(CID, ":)")
    assert resp.message == "" and rows.added == []  # _post_sale_reply stores it, once
    assert update.await_args.args[1]["status"] == "completed"
