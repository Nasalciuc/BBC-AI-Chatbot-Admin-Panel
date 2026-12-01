"""A client who chose email, then answered Skye's own questions (#3932, 29 Nov 2026).

She asked for the fares by email and gave it, said "max one stop, Business on every segment, dates flexible",
named Heraklion, gave a range of dates "but flexible for best price", said two seniors, answered Skye's
"A name to go with the booking…, what should I pass along?" with her first name, and gave a number when Skye
said she could. The template after the number asked her name again (the answer had not been read as one), the
number was taken for a call-back request over her email, the stop limit reached nobody, and the agent was shown
a fixed 70-day trip. Each test below is one of those turns, written with invented names, numbers and dates.
"""

import os
import sys
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.models.chat import VisitorInfo
from app.pipeline.generator import GeneratedResponse
from app.pipeline.orchestrator import _pipeline

_CID = "22222222-3333-4444-5555-666666666666"
# Skye's question in #3932, as it was asked.
SKYE_NAME_Q = ("Got it, two travelers. A name to go with the booking would help personalize everything, "
               "what should I pass along?")


class _StopAfterMerge(Exception):
    """Raised by the patched validate_response: the pipeline reached STEP 7."""


async def _ai_turn(message: str, *, history: list | Exception | None = None, meta: dict | None = None,
                   visitor: VisitorInfo | None = None, lead: dict | None = None,
                   written: bool = True, since: list | Exception | None = None) -> tuple[dict, MagicMock]:
    """One turn the model answers: the entities STEP 5 hands the lead ({} when nothing), and the generator mock
    (its call carries the prompt context the turn built). `written` False: the lead does not take the write.
    `history` an exception: the messages cannot be read, and the reader answers as the real one does (db.
    get_recent_messages): no messages, unless the caller asks for the failure (raise_errors). `since`: the messages
    after the question after the contact was asked (db.get_messages_after, after_contact.read_ask); by default the
    history, read or not, as the database would give both. Unread, that reader too answers as the real one does: no
    messages unless the caller asks for the failure (CodeRabbit #302), so a caller that stops asking is caught."""
    update = AsyncMock(return_value=written)
    generate = MagicMock(return_value=GeneratedResponse(text="Noted!", model_used="sonnet", tool_entities=None))
    conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": dict(meta or {})}
    the_lead = {"id": "lead-b", "conversation_id": _CID, "notes": "", **(lead or {})}

    def _failed_read(_cid, limit=5, raise_errors=False):
        if raise_errors:
            raise history
        return []

    read = (AsyncMock(side_effect=_failed_read) if isinstance(history, Exception)
            else AsyncMock(return_value=list(history or [])))
    after = since if since is not None else history

    def _failed_after(_cid, _after=None, raise_errors=False):
        if raise_errors:
            raise after
        return []

    read_after = (AsyncMock(side_effect=_failed_after) if isinstance(after, Exception)
                  else AsyncMock(return_value=list(after or [])))
    with ExitStack() as stack:
        for target, value in (
            ("app.services.conversation_service.get_or_create_conversation", AsyncMock(return_value=conv)),
            ("app.services.conversation_service.add_message", AsyncMock(return_value={"id": "m1"})),
            ("app.pipeline.orchestrator.db.get_recent_messages", read),
            ("app.db.supabase.get_messages_after", read_after),
            ("app.services.moderation.moderate_message", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_conversation", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_lead", AsyncMock()),
            ("app.pipeline.orchestrator.lead_service.get_or_create_lead", AsyncMock(return_value=dict(the_lead))),
            ("app.pipeline.orchestrator.lead_service.update_lead_from_entities", update),
            ("app.pipeline.orchestrator.generate_response", generate),
        ):
            stack.enter_context(patch(target, new=value))
        stack.enter_context(patch("app.pipeline.intent.claude_classify", return_value=(None, 0.0)))
        stack.enter_context(patch("app.pipeline.orchestrator.validate_response",
                                  side_effect=_StopAfterMerge("stop after the merge")))
        with pytest.raises(_StopAfterMerge):
            await _pipeline(_CID, message, "sales", visitor or VisitorInfo(email="lena@example.com"), None,
                            _persist_state={"ai_persisted": False})
    calls = [c.args[1] for c in update.await_args_list]
    return (calls[0] if calls else {}), generate


# ── the name ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_first_name_given_to_skyes_own_question_is_kept():
    """#3932: the answer was read as free text, and the template after the number asked the name again."""
    ents, _ = await _ai_turn("Lena", history=[{"role": "ai", "content": SKYE_NAME_Q}])
    assert ents.get("name") == "Lena"


@pytest.mark.asyncio
async def test_a_word_after_a_question_that_asks_no_name_names_nobody():
    """Rule 5: free text never names the client; "Crete" after a question about the island is no name."""
    ents, _ = await _ai_turn("Crete", history=[{"role": "ai", "content": "Where in Greece are you headed?"}])
    assert not ents.get("name")


# ── the number after email ───────────────────────────────────────────────────

SKYE_NUMBER_OFFER = ("Lena, your fares will come to your email. If you'd like, you can also share a phone number "
                     "for your consultant.")


def _number_turn(message: str, *, lead_signals: dict | None = None, history: list | None = None):
    """One turn with a number in it (STEP 3.45): the reply, and the mocks of what it wrote and queued."""
    conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": {},
            "visitor_email": "lena@example.com", "visitor_name": "Lena"}
    lead = {"id": "lead-b", "conversation_id": _CID, "notes": "", "origin_code": "STL", "destination_code": "HER",
            "departure_date": "2027-07-07", "passengers": 2, "intent_signals": dict(lead_signals or {})}
    mocks = {
        "update_conversation": AsyncMock(return_value={"id": _CID}),
        "update_lead": AsyncMock(),
        "update_lead_from_entities": AsyncMock(return_value=True),
        "queue_for_person": AsyncMock(),
        "task_from_callback": AsyncMock(),
        "withdraw_call_tasks": AsyncMock(return_value=0),
    }

    async def run():
        with ExitStack() as stack:
            for target, value in (
                ("app.services.conversation_service.get_or_create_conversation", AsyncMock(return_value=conv)),
                ("app.services.conversation_service.add_message", AsyncMock(return_value={"id": "m1"})),
                ("app.pipeline.orchestrator.db.get_recent_messages",
                 AsyncMock(return_value=list(history or [{"role": "ai", "content": SKYE_NUMBER_OFFER}]))),
                ("app.services.moderation.moderate_message", AsyncMock()),
                ("app.pipeline.orchestrator.db.update_conversation", mocks["update_conversation"]),
                ("app.pipeline.orchestrator.db.update_lead", mocks["update_lead"]),
                ("app.pipeline.orchestrator.lead_service.get_or_create_lead", AsyncMock(return_value=dict(lead))),
                ("app.pipeline.orchestrator.lead_service.update_lead_from_entities",
                 mocks["update_lead_from_entities"]),
                ("app.services.routing.queue_for_person", mocks["queue_for_person"]),
                ("app.services.tasks_service.task_from_callback", mocks["task_from_callback"]),
                ("app.services.tasks_service.withdraw_call_tasks", mocks["withdraw_call_tasks"]),
            ):
                stack.enter_context(patch(target, new=value))
            return await _pipeline(_CID, message, "sales", VisitorInfo(), None,
                                   _persist_state={"ai_persisted": False})

    return run, mocks


@pytest.mark.asyncio
async def test_a_number_after_email_is_kept_and_the_fares_still_go_by_email():
    """#3932: "your consultant will reach you on {number}", a call-back flag and a call task, over her email."""
    run, mocks = _number_turn("210-555-0100", lead_signals={"contact_channel": "email"})
    resp = await run()
    assert "+12105550100" in resp.message and "still come by email" in resp.message
    assert "reach you on" not in resp.message and "call" not in resp.message.lower()
    assert "name" not in resp.message.lower()
    mocks["update_conversation"].assert_any_await(_CID, {"visitor_phone": "+12105550100"})
    payload = mocks["update_lead"].await_args.args[1]
    assert payload["intent_signals"]["contact_channel"] == "email"
    assert not payload["intent_signals"].get("callback_requested")
    assert payload["notes"].startswith("CLIENT CHOSE EMAIL, GAVE A NUMBER TOO — +12105550100")
    mocks["task_from_callback"].assert_not_called()
    assert mocks["queue_for_person"].await_args.kwargs["reason"] == "number given"


@pytest.mark.asyncio
async def test_call_me_after_email_is_still_a_call():
    """Rule 5: she asks to be called, so she is."""
    run, mocks = _number_turn("please call me on 210-555-0100", lead_signals={"contact_channel": "email"})
    resp = await run()
    assert "call you on +12105550100" in resp.message
    assert mocks["update_lead"].await_args.args[1]["intent_signals"]["callback_requested"] is True
    assert mocks["queue_for_person"].await_args.kwargs["reason"] == "call-back request"


@pytest.mark.asyncio
async def test_a_bare_number_with_no_channel_chosen_is_as_before():
    """Rule 5: no email chosen, so the number is a way to reach her, as before."""
    run, mocks = _number_turn("210-555-0100")
    resp = await run()
    assert "reach you on +12105550100" in resp.message
    assert mocks["update_lead"].await_args.args[1]["intent_signals"]["callback_requested"] is True


# ── the stop limit ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_stop_limit_said_to_skye_reaches_the_lead():
    """#3932: "maximum one stop, Business on every segment, dates flexible" kept the cabin and the dates' wish,
    and lost the stops."""
    ents, _ = await _ai_turn("max 1 stop, business on every segment, dates flexible for best price")
    assert ents.get("max_stops") == 1
    assert ents.get("cabin_class") == "business"
    assert ents.get("date_flexible") is True


@pytest.mark.parametrize("text, stops", [
    ("maximum one stop please", 1), ("no more than one layover", 1), ("1 stop max", 1),
    ("one connection at most", 1), ("only one stop", 1), ("one stop or direct", 1), ("2 stops max is fine", 2),
])
def test_the_limit_in_the_ways_it_is_said(text, stops):
    from app.pipeline.entity_extractor import max_stops_of

    assert max_stops_of(text) == stops


@pytest.mark.parametrize("text", [
    "one stop shop for travel", "the flight has 1 stop in Doha", "we stop in Paris for one night", "stop asking me",
])
def test_a_stop_that_sets_no_limit(text):
    """Rule 5: a stop named is no limit."""
    from app.pipeline.entity_extractor import extract_entities

    assert extract_entities(text).max_stops is None


def test_direct_only_says_more_than_a_limit():
    from app.pipeline.entity_extractor import extract_entities

    e = extract_entities("nonstop only please, max 1 stop if nothing else")
    assert e.nonstop_only is True and e.max_stops is None


def test_the_limit_is_on_the_line_the_consultant_and_the_crm_read():
    from app.services.lead_service import build_chat_context_line, signals_from_entities

    signals = signals_from_entities({"max_stops": 1, "date_flexible": True})
    assert signals["max_stops"] == 1
    assert build_chat_context_line(signals) == "Chat: Dates=flexible | Max 1 stop"
    assert "Max" not in build_chat_context_line({"max_stops": 1, "nonstop_only": True})


# ── the dates: a trip or a window ────────────────────────────────────────────

_WIDE = {"departure_date": "2027-07-07", "return_date": "2027-09-15", "intent_signals": {"date_flexible": True}}
_WINDOW_Q = ("Are July 7 and September 15 your approximate departure and return dates, or can the whole trip fall "
             "anywhere within that window?")


def test_far_apart_flexible_dates_are_asked_about_once():
    """#3932: "July 7–Sept 15 but dates are flexible for best price" was answered "You have a lot of flexibility"
    and the next question; the agent had to ask what the dates were."""
    from app.ai.prompts import _window_check

    line = _window_check(dict(_WIDE), {}, [])
    assert line and _WINDOW_Q in line
    assert "how long they want to stay" in line


@pytest.mark.parametrize("lead, meta, history", [
    ({**_WIDE, "return_date": "2027-07-28"}, {}, []),                               # three weeks: a trip
    ({**_WIDE, "intent_signals": {}}, {}, []),                                        # not said flexible
    ({**_WIDE, "intent_signals": {"date_flexible": True, "dates_window": True}}, {}, []),  # already a window
    ({**_WIDE, "dates_flexibility": "window"}, {}, []),
    (dict(_WIDE), {"confirmed_at": "2026-11-29T20:50:00+00:00"}, []),               # the summary confirmed
    (dict(_WIDE), {}, [{"role": "ai", "content": _WINDOW_Q}]),                       # asked already
    ({**_WIDE, "return_date": None}, {}, []),
])
def test_the_window_question_only_while_nobody_knows(lead, meta, history):
    """Rule 5: the lead says which, or the dates are a trip's, or it was asked: no question."""
    from app.ai.prompts import _window_check

    assert _window_check(lead, meta, history) is None


def test_the_question_waits_for_the_email_asked_first():
    """One question per reply: the email the client asked the fares by comes first."""
    from app.ai.prompts import build_conversational_prompt

    lead = {"id": "lead-b", **_WIDE, "origin_code": "STL", "destination_code": "HER", "passengers": 2,
            "intent_signals": {"date_flexible": True, "contact_channel": "email"}}
    _, waiting = build_conversational_prompt("sales", VisitorInfo(), lead=lead, history=[], entities={})
    assert "Check the dates: July 7 to September 15" not in waiting
    _, asked = build_conversational_prompt("sales", VisitorInfo(email="lena@example.com", name="Lena"), lead=lead,
                                           history=[], entities={})
    assert "Check the dates: July 7 to September 15" in asked


@pytest.mark.parametrize("text", [
    "anytime between July 7 and Sept 15", "anywhere in that window", "within that range please",
    "it's a travel window", "any dates between those two",
])
def test_a_window_said_so(text):
    from app.pipeline.entity_extractor import extract_entities

    e = extract_entities(text)
    assert e.dates_window is True and e.date_flexible is True


@pytest.mark.parametrize("text", [
    "July 7–Sept 15 but dates are flexible for best price",   # either: asked, never guessed
    "I'd like a window seat", "the window seat please", "a window would be nice",
])
def test_no_window_said(text):
    """Rule 5: two dates and "flexible" are no window until the client says so; a seat is no window."""
    from app.pipeline.entity_extractor import extract_entities

    assert extract_entities(text).dates_window is None


@pytest.mark.parametrize("text, stay", [
    ("we want to stay 2-3 weeks", "2-3 weeks"), ("for 10 nights", "10 nights"), ("about a month", "a month"),
    ("spending two weeks in Crete", "two weeks"), ("we'll stay a couple of weeks", "a couple of weeks"),
    ("for 2 to 3 weeks", "2-3 weeks"),
])
def test_how_long_they_stay(text, stay):
    from app.pipeline.entity_extractor import stay_length_of

    assert stay_length_of(text) == stay


@pytest.mark.parametrize("text", ["in 2 weeks", "in about 2 weeks", "3 months from now", "for 2 people"])
def test_a_when_is_no_stay(text):
    """Rule 5: "in 2 weeks" says when, not how long."""
    from app.pipeline.entity_extractor import stay_length_of

    assert stay_length_of(text) is None


async def _lead_write(lead_row: dict, entities: dict) -> dict:
    """update_lead_from_entities against a fake table: the lead payload it writes."""
    from unittest.mock import MagicMock

    from app.services import lead_service

    client = MagicMock()
    sel = client.table.return_value.select.return_value.eq.return_value.limit.return_value
    sel.execute.return_value = MagicMock(data=[{"id": "lead-b", "notes": "", **lead_row}])

    async def _run(fn, **kw):
        return fn()

    with patch("app.db.supabase.get_client", return_value=client), \
         patch("app.db.supabase._run_sync", new=_run), \
         patch.object(lead_service, "_stored_contacts", new=AsyncMock(return_value={})):
        await lead_service.update_lead_from_entities(_CID, entities)
    payloads = [c.args[0] for c in client.table.return_value.update.call_args_list]
    merged: dict = {}
    for p in payloads:
        merged.update(p)
    return merged


@pytest.mark.asyncio
async def test_a_window_and_its_stay_reach_the_lead_and_the_line_the_crm_reads():
    lead = await _lead_write({"intent_signals": {"date_flexible": True}, "dates_flexibility": None},
                             {"dates_window": True, "date_flexible": True, "stay_length": "2-3 weeks"})
    assert lead["dates_flexibility"] == "window"
    assert lead["intent_signals"]["dates_window"] is True and lead["intent_signals"]["stay_length"] == "2-3 weeks"
    assert "Dates=window (any trip between the two dates)" in lead["notes"]
    assert "Stay=2-3 weeks" in lead["notes"] and "Dates=flexible" not in lead["notes"]


def _ahead(days: int) -> str:
    from datetime import date, timedelta

    return (date.today() + timedelta(days=200 + days)).isoformat()


# #3932's window ("anytime between July 7 and Sept 15"), as the lead holds it: its two ends and both of its marks.
_WINDOW_LEAD = {"intent_signals": {"date_flexible": True, "dates_window": True}, "dates_flexibility": "window",
                "departure_date": _ahead(0), "return_date": _ahead(70)}


@pytest.mark.asyncio
async def test_exact_dates_said_after_a_window_replace_it():
    """ "The dates are fixed: depart July 5 and return July 12": both of the window's marks go in the same write
    (CodeRabbit #301), so the card shows Out, Back and Fixed, and the line the CRM reads says fixed."""
    lead = await _lead_write(dict(_WINDOW_LEAD), {"departure_date": _ahead(-2), "return_date": _ahead(5),
                                                   "date_flexible": False})
    assert lead["dates_flexibility"] == "exact"
    assert lead["intent_signals"]["dates_window"] is False and lead["intent_signals"]["date_flexible"] is False
    assert "Dates=fixed" in lead["notes"] and "Dates=window" not in lead["notes"]


@pytest.mark.asyncio
async def test_a_new_pair_said_with_no_word_of_fixed_replaces_the_window_and_leaves_fixed_unknown():
    lead = await _lead_write(dict(_WINDOW_LEAD), {"departure_date": _ahead(10), "return_date": _ahead(24)})
    assert "dates_flexibility" in lead and lead["dates_flexibility"] is None   # unknown, as migration 050 reads NULL
    assert lead["intent_signals"]["dates_window"] is False


@pytest.mark.asyncio
async def test_the_window_s_own_ends_again_keep_the_window():
    """Rule 5: the AI's tool writing the window's two ends again, or the window said again, is no new trip."""
    lead = await _lead_write(dict(_WINDOW_LEAD), {"departure_date": _ahead(0), "return_date": _ahead(70)})
    assert "dates_flexibility" not in lead
    assert (lead.get("intent_signals") or {}).get("dates_window") is not False
    lead = await _lead_write(dict(_WINDOW_LEAD), {"departure_date": _ahead(1), "return_date": _ahead(60),
                                                   "dates_window": True})
    # The signals unchanged are not written again: the window held stays.
    assert lead["dates_flexibility"] == "window"
    assert lead.get("intent_signals", _WINDOW_LEAD["intent_signals"])["dates_window"] is True
    # One end moved is the window narrowed ("we must be back by Aug 1"), not a new trip.
    lead = await _lead_write(dict(_WINDOW_LEAD), {"return_date": _ahead(25)})
    assert "dates_flexibility" not in lead


@pytest.mark.asyncio
async def test_the_newest_stop_limit_replaces_the_older():
    """ "direct only", then "max 1 stop": the card and the agent's line read "direct only" first, so the stale one
    hid the limit said since (CodeRabbit #301)."""
    lead = await _lead_write({"intent_signals": {"nonstop_only": True}}, {"max_stops": 1})
    assert "nonstop_only" not in lead["intent_signals"] and lead["intent_signals"]["max_stops"] == 1
    assert "Max 1 stop" in lead["notes"] and "Non-stop only" not in lead["notes"]
    lead = await _lead_write({"intent_signals": {"max_stops": 1}}, {"nonstop_only": True})
    assert "max_stops" not in lead["intent_signals"] and lead["intent_signals"]["nonstop_only"] is True
    # Rule 5: a turn that says no stop limit keeps the one held.
    lead = await _lead_write({"intent_signals": {"nonstop_only": True}}, {"date_flexible": True})
    assert lead["intent_signals"]["nonstop_only"] is True


@pytest.mark.asyncio
async def test_no_window_writes_no_window():
    """Rule 5: flexible dates alone leave dates_flexibility alone."""
    lead = await _lead_write({"intent_signals": {}, "dates_flexibility": None}, {"date_flexible": True})
    assert "dates_flexibility" not in lead
    assert "Dates=flexible" in lead["notes"]


@pytest.mark.asyncio
async def test_a_window_said_after_the_contact_is_kept():
    """The agent asked #3932 what the dates were, and she answered with the window."""
    from app.pipeline import after_contact

    write = AsyncMock(return_value=True)
    with patch("app.services.lead_service.update_lead_from_entities", new=write):
        saved = await after_contact.save_details(_CID, "anywhere in that window, we'd stay about 3 weeks")
    write.assert_awaited_once_with(_CID, {"dates_window": True, "date_flexible": True, "stay_length": "3 weeks"})
    assert "any dates in that window" in after_contact.noted(saved)


# ── the time promised on a Sunday ────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("online, promise", [
    (True, "I'm putting a consultant on this to call you on +12105550100"),
    (False, "first thing when the team is back"),     # rule 5: nobody online, as before
])
async def test_a_call_asked_for_on_a_sunday_promises_what_the_consultants_online_can_keep(online, promise):
    """#3932's chat was taken by an agent five minutes after the chat promised "first thing when our team is back"."""
    from app.services import closing

    closing._reset_presence_for_tests()
    run, mocks = _number_turn("please call me on 210-555-0100", lead_signals={"contact_channel": "email"})
    agents = AsyncMock(return_value=[{"id": "a1"}] if online else [])
    try:
        with patch("app.services.closing.is_within_team_hours", return_value=False), \
                patch("app.services.closing.db.get_available_agents", new=agents):
            resp = await run()
    finally:
        closing._reset_presence_for_tests()
    assert promise in resp.message
