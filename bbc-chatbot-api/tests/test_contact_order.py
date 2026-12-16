"""A call wanted before any other way keeps its place (#4002, 1 Dec 2026).

KJ wrote "preferred is call. but i also like to have whatsapp chat so i can add my husband", then "I prefer to have
call first". The WhatsApp in the first message was read as calls turned down, the number she sent next was noted
"CLIENT ASKED FOR WHATSAPP, NOT CALLS", and she was told her consultant would write on WhatsApp. The agent must read
the order she asked for: a call first, then WhatsApp. The wording below is invented in her messages' shape.
"""

import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline.callback_intent import contact_order, notes_with_contact_order  # noqa: E402
from app.pipeline.contact_capture import callback_channel  # noqa: E402
from app.pipeline.entity_extractor import call_first_of, extract_entities  # noqa: E402


@pytest.mark.parametrize("text", [
    "preferred is call. but i also like to have whatsapp chat so i can add my wife",
    "I prefer to have call first",
    "we would prefer a phone call",
    "I'd prefer to be called",
    "a call first please, then whatsapp",
    "call me first and then send it on whatsapp",
    "a call is best for me",
    "I'd rather have a quick call",
    "prefiero una llamada",
    "je préfère un appel",
])
def test_a_call_wanted_first(text):
    assert call_first_of(text) is True


def test_a_no_about_another_way_never_turns_the_call_down():
    """CodeRabbit #305: the WhatsApp the client does not use cancelled the call they prefer."""
    assert call_first_of("I don't use WhatsApp and prefer a phone call") is True
    assert call_first_of("No WhatsApp for me, but a call is best") is True
    assert call_first_of("I don't want WhatsApp, I want you to call first") is True
    assert call_first_of("No WhatsApp or SMS please — a call first") is True


def test_a_call_first_turned_down_whoever_would_call():
    """CodeRabbit #305, round 5: the "not" was read from inside "don't", and the "or" between who would call
    stopped it."""
    assert call_first_of("I don't want you or your team to call first.") is None
    assert call_first_of("We do not really want the agent or anyone else to call first") is None


def test_a_call_first_turned_down_with_an_aside_s_commas():
    """CodeRabbit #305, round 6: the commas around "or your team" ended the refusal before its "to"."""
    assert call_first_of("I don't want you, or your team, to call first.") is None
    assert call_first_of("I don't want you or your team to call first.") is None


def test_a_request_verb_after_to_goes_on_with_the_refusal():
    """CodeRabbit #305, round 7: "get" ended the refusal, and "I don't want you to get your agent to call first" read
    as a call wanted first."""
    assert call_first_of("I don't want you to get your agent to call first.") is None
    assert call_first_of("I don't want you to ask anyone to call first") is None
    assert call_first_of("I do not want you to tell anyone to call first") is None


def test_an_adverb_before_the_request_verb_keeps_the_refusal():
    """CodeRabbit #305, round 8: only "to" and one space before "ask" kept the refusal; "to kindly ask" read as a call
    wanted first."""
    assert call_first_of("I don't want you to kindly ask your agent to call first.") is None
    assert call_first_of("I don't want you to  ask your agent to call first.") is None
    assert call_first_of("I don't want you to please also ask your agent to call first.") is None
    # Control: the request after the comma, with its adverb, still wants the call.
    assert call_first_of("I don't need emails, can you kindly ask your agent to call first?") is True


def test_a_frequency_adverb_before_the_request_verb_keeps_the_refusal():
    """CodeRabbit #305, round 9: "always" was neither listed nor an -ly word, and "to always ask" read as a call
    wanted first."""
    assert call_first_of("I don't want you to always ask your agent to call first.") is None
    assert call_first_of("I don't want you to really always ask your agent to call first.") is None
    # Controls: a request run on with no comma after two words stays a request, and the request after the comma stays one.
    assert call_first_of("I don't need you to email me ask your agent to call first") is True
    assert call_first_of("I don't need emails, can you kindly ask your agent to call first?") is True


def test_a_request_run_on_after_a_one_word_infinitive_records_nothing_never_a_call_turned_down():
    """The one word of any kind before the request verb (round 9) is also a run-on's: with no comma, "to wait ask" reads
    as the refusal. That records no wish (None); ending the refusal at such a word would record a call the client turned
    down, as "to go ask" does. With its comma, or a "please" before the request, the same sentence wants the call."""
    assert call_first_of("I don't want to wait ask your agent to call first") is None
    assert call_first_of("I don't want to wait and ask your agent to call first") is None
    assert call_first_of("I don't want you to go ask your agent to call first") is None
    # Controls: the comma, or a "please" before the request, ends the refusal.
    assert call_first_of("I don't want to wait, ask your agent to call first") is True
    assert call_first_of("I don't want to wait please ask your agent to call first") is True


def test_an_adverb_or_and_after_the_one_word_keeps_the_refusal():
    """CodeRabbit #305, round 10: an adverb was taken only before the one word of any kind, so "to go politely ask"
    read as a call wanted first; "to go and ask" and "to go ahead and ask" did too."""
    assert call_first_of("I don't want you to go politely ask your agent to call first.") is None
    assert call_first_of("I don't want you to go and ask your agent to call first") is None
    assert call_first_of("I don't want you to go ahead and ask your agent to call first") is None
    # Controls: an adverb a new request starts with, two unknown words and the comma still leave a request.
    assert call_first_of("I don't want to wait just ask your agent to call first") is True
    assert call_first_of("I don't need you to email me ask your agent to call first") is True
    assert call_first_of("I don't want to wait, ask your agent to call first") is True


def test_a_new_request_after_the_comma_ends_the_refusal():
    """CodeRabbit #305, round 7: with the commas allowed, "can you arrange" went on with the "don't need" before it."""
    assert call_first_of("I don't need emails, can you arrange for your agent to call first?") is True
    assert call_first_of("I don't need emails, tell your agent to call first") is True
    assert call_first_of("I don't need emails, arrange for your agent to call first") is True


def test_control_a_request_after_the_comma_wants_the_call():
    assert call_first_of("I don't need emails, get your agent to call first") is True
    assert call_first_of("I don't need much, my wife wants you to call first") is True
    assert call_first_of("I don't need emails, I'd love you to call first") is True


def test_a_wish_said_again_after_a_no_wants_the_call():
    """The "not" of one wish turned down the call the next wish asks for."""
    assert call_first_of("I don't need a long email but would like you to call first") is True
    assert call_first_of("I don't want to fill in forms and would like you to call first") is True
    assert call_first_of("I don't need much info, would like you to call first") is True


def test_control_a_no_whose_object_is_the_call_still_turns_it_down():
    assert call_first_of("I don't really want anyone to call first") is None
    assert call_first_of("I don't expect your team to call me first") is None
    assert call_first_of("I do not want you to call first, please WhatsApp") is None


def test_a_long_no_is_read_from_its_first_word():
    """The 120 characters before the call began inside "don't": its "not" was never read."""
    who = "you or your colleagues or anyone else from the agency or from the airline or from the hotel or from the bank"
    text = f"I don't want {who} to call first"
    assert 2 < text.index("call first") - 120 < 7   # the window's first character is inside "don't"
    assert call_first_of(text) is None


@pytest.mark.parametrize("text", [
    "I don't want a call first",
    "whatsapp please",
    "I'd rather not have a call",
    "please don't call first, text me",
    "I prefer not to be called",
    "I'll call you first thing tomorrow",
    "call me Alex",
    "the airline called me",
    "my first call was dropped",
    "can you text me",
    "",
    None,
])
def test_control_no_call_wanted_first(text):
    assert call_first_of(text) is None


def test_the_message_reads_both_the_call_and_whatsapp():
    e = extract_entities("preferred is call. but i also like to have whatsapp chat so i can add my wife")
    assert (e.call_first, e.contact_channel) == (True, "whatsapp")


@pytest.mark.parametrize("signals,order", [
    ({"call_first": True, "contact_channel": "whatsapp"}, "call first, then WhatsApp"),
    ({"call_first": True}, "call first"),
    ({"call_first": True, "contact_channel": "whatsapp, no email"}, "call first, then WhatsApp; no email"),
    ({"call_first": True, "contact_channel": "text, email"}, "call first, then SMS or email"),
    ({"call_first": True, "contact_channel": "no calls"}, None),        # turned down since
    ({"contact_channel": "whatsapp"}, None),
    ([], None),
])
def test_the_order(signals, order):
    assert contact_order(signals) == order


def test_the_order_line_sits_after_the_call_line_and_goes_with_the_wish():
    notes = "CLIENT ASKED TO BE CALLED — +61400000000\nA note from a person\nChat: Type=x"
    signals = {"call_first": True, "contact_channel": "whatsapp"}
    new = notes_with_contact_order(notes, signals)
    assert new.splitlines() == ["CLIENT ASKED TO BE CALLED — +61400000000",
                                "Contact order: call first, then WhatsApp", "A note from a person", "Chat: Type=x"]
    assert notes_with_contact_order(new, signals) is None
    assert notes_with_contact_order(new, {"contact_channel": "whatsapp"}) == notes


def test_a_person_s_contact_order_note_stays():
    """CodeRabbit #305, round 5: any line that started with "Contact order: " was taken for the pipeline's."""
    mine = "Contact order: ask the booker which number to use"
    signals = {"call_first": True, "contact_channel": "whatsapp, no email"}
    new = notes_with_contact_order(f"{mine}\nChat: Type=x", signals)
    assert new.splitlines() == ["Contact order: call first, then WhatsApp; no email", mine, "Chat: Type=x"]
    assert notes_with_contact_order(new, {}).splitlines() == [mine, "Chat: Type=x"]   # ours goes, the person's stays
    assert notes_with_contact_order(f"{mine}\nChat: Type=x", {}) is None              # control: nothing of ours to go


def test_the_chat_line_says_the_order():
    from app.services.lead_service import build_chat_context_line

    line = build_chat_context_line({"call_first": True, "contact_channel": "whatsapp", "occasion": "family"})
    assert "Reach by: call first, then WhatsApp" in line
    assert "Reach by: whatsapp" in build_chat_context_line({"contact_channel": "whatsapp"})   # control


def test_a_bare_number_after_a_call_wanted_first_is_a_call():
    assert callback_channel("+61 400 000 000", "number", "whatsapp", call_first=True) == "call"


def test_an_email_chosen_now_is_never_a_call():
    """CodeRabbit #305: a call wanted first earlier, then "Email me instead" with a number, was noted as a call."""
    assert callback_channel("Email me instead: jane@example.com; +61 412 345 678", "number", "email",
                            call_first=True) == "email"


@pytest.mark.parametrize("message,cue,stored,call_first,channel", [
    ("+61 400 000 000", "number", "whatsapp", False, "whatsapp"),       # as before: WhatsApp chosen stays
    ("whatsapp me on +61 400 000 000", "number", "whatsapp", True, "whatsapp"),   # this message wins
    ("text me on +61 400 000 000", "number", None, True, "text"),
])
def test_control_the_message_or_the_stored_wish(message, cue, stored, call_first, channel):
    assert callback_channel(message, cue, stored, call_first=call_first) == channel


def test_the_departure_task_is_a_call():
    from app.services.departure import departure_kind

    conv = {"visitor_phone": "+61400000000", "visitor_email": "ana@example.com"}
    signals = {"contact_channel": "whatsapp"}
    assert departure_kind(conv, {"intent_signals": {**signals, "call_first": True}}) == "call"
    assert departure_kind(conv, {"intent_signals": signals}) == "text"                       # control
    assert departure_kind(conv, {"intent_signals": {"call_first": True, "contact_channel": "no calls"}}) == "email"
    assert departure_kind(conv, {"intent_signals": ["legacy"]}) == "call"


def test_the_crm_reads_the_order():
    from app.models.chat import VisitorInfo
    from app.services.crm import build_crm_payload

    lead = {"origin_code": "MEL", "destination_code": "MAA", "departure_date": "2026-12-20", "passengers": 2,
            "trip_type": "one_way", "intent_signals": {"call_first": True, "contact_channel": "whatsapp"}}
    payload = build_crm_payload(lead, VisitorInfo(name="Ana", email="ana@example.com", phone="+61400000000"))
    assert payload["chat_context"] == "Chat: Reach by: call first, then WhatsApp"


# ── the lead write ─────────────────────────────────────────────────────────────────────────────────────────────

def _chain(rows):
    """One table as the client is called. An update is recorded in `executed` when it is executed, never when it is
    only built: read from the update() calls, a write the code built and never sent passed as one (CodeRabbit #321,
    round 50)."""
    t = MagicMock()
    for name in ("eq", "limit", "insert"):
        getattr(t, name).return_value = t
    t.executed, pending = [], []

    def update(payload):
        pending[:] = [payload]
        return t

    def select(*_a, **_k):
        pending.clear()
        return t

    def execute():
        t.executed.extend(pending)
        pending.clear()
        return MagicMock(data=rows)

    t.update.side_effect, t.select.side_effect, t.execute.side_effect = update, select, execute
    return t


async def _run_now(fn, *args, **kwargs):
    return fn()


async def _write(lead: dict, entities: dict) -> dict:
    """The lead after update_lead_from_entities: what it held, with what the writes changed."""
    out = dict(lead)
    for payload in await _payloads(lead, entities):
        out.update(payload)
    return out


async def _payloads(lead: dict, entities: dict) -> list:
    """The payloads update_lead_from_entities wrote to the lead, in order: those it executed (_chain)."""
    from app.services import lead_service

    leads = _chain([dict(lead, conversation_id="c-1", score=40)])
    convs = _chain([{}])
    client = MagicMock()
    client.table.side_effect = lambda name: {"leads": leads, "conversations": convs}[name]
    with patch("app.db.supabase.get_client", return_value=client), \
            patch("app.db.supabase._run_sync", side_effect=_run_now), \
            patch("app.services.lead_service._tell_the_panel_lead", new=AsyncMock()):
        assert await lead_service.update_lead_from_entities("c-1", entities) is True
    return list(leads.executed)


_CALLED = {"id": "L1", "notes": "CLIENT ASKED TO BE CALLED — +61400000000", "intent_signals": {}, "trip_notes": {}}


@pytest.mark.asyncio
async def test_whatsapp_said_with_a_call_wanted_first_keeps_the_call():
    lead = await _write(_CALLED, {"contact_channel": "whatsapp", "call_first": True})
    assert lead["intent_signals"]["call_first"] is True
    assert lead["intent_signals"]["callback_requested"] is True
    assert lead["notes"].splitlines()[:2] == ["CLIENT ASKED TO BE CALLED — +61400000000",
                                              "Contact order: call first, then WhatsApp"]
    assert "Reach by: call first, then WhatsApp" in lead["notes"]


@pytest.mark.asyncio
async def test_control_whatsapp_alone_later_still_turns_the_call_down():
    first = await _write(_CALLED, {"contact_channel": "whatsapp", "call_first": True})
    lead = await _write(first, {"contact_channel": "whatsapp"})
    assert "call_first" not in lead["intent_signals"]
    assert lead["intent_signals"]["callback_requested"] is False
    assert "Contact order:" not in lead["notes"] and "CLIENT ASKED TO BE CALLED" not in lead["notes"]


# ── the pipeline ───────────────────────────────────────────────────────────────────────────────────────────────

_LEAD = {"id": "lead-1", "conversation_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "origin_code": "MEL",
         "destination_code": "MAA", "departure_date": "2027-03-10", "passengers": 2, "cabin_class": "business",
         "trip_type": "one_way", "notes": "", "trip_notes": {}}


async def _turn(lead: dict, message: str):
    from app.models.chat import VisitorInfo
    from app.pipeline.generator import GeneratedResponse
    from app.pipeline.orchestrator import _pipeline
    from tests.test_corrections_complete import _CID, _patches

    conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": {}}
    stub = GeneratedResponse(text="Noted.", model_used="sonnet", tool_entities=None)
    update_lead = AsyncMock(return_value={"id": lead["id"]})
    writes = AsyncMock(return_value=True)
    withdraw = AsyncMock()
    with _patches(conv, dict(lead), update_lead=update_lead), \
            patch("app.pipeline.orchestrator.lead_service.update_lead_from_entities", new=writes), \
            patch("app.pipeline.orchestrator.generate_response", return_value=stub), \
            patch("app.pipeline.orchestrator._taken_by_agent", new=AsyncMock(return_value=None)), \
            patch("app.services.routing.queue_for_person", new=AsyncMock(return_value=True)), \
            patch("app.services.tasks_service.withdraw_call_tasks", new=withdraw), \
            patch("app.pipeline.orchestrator._fire_and_forget", side_effect=lambda coro: coro.close()):
        resp = await _pipeline(_CID, message, "sales", VisitorInfo(email="ana@example.com"), None,
                               _persist_state={"ai_persisted": False})
    return resp, [c.args[1] for c in writes.await_args_list], update_lead, withdraw


@pytest.mark.asyncio
async def test_pipeline_the_call_wanted_first_reaches_the_lead():
    _, written, _, withdraw = await _turn(
        _LEAD, "preferred is call. but i also like to have whatsapp chat so i can add my wife")
    assert any(w.get("call_first") is True and w.get("contact_channel") == "whatsapp" for w in written)
    withdraw.assert_not_called()                     # the call task an earlier ask made stays


@pytest.mark.asyncio
async def test_pipeline_a_bare_number_after_it_is_noted_as_a_call():
    lead = {**_LEAD, "intent_signals": {"call_first": True, "contact_channel": "whatsapp"}}
    resp, _, update_lead, _ = await _turn(lead, "+61 412 345 678")
    notes = update_lead.await_args_list[-1].args[1]["notes"]
    assert notes.splitlines()[:2] == ["CLIENT ASKED TO BE CALLED — +61412345678",
                                      "Contact order: call first, then WhatsApp"]
    assert "WhatsApp" not in resp.message.split(".")[0]


@pytest.mark.asyncio
async def test_pipeline_control_a_bare_number_after_whatsapp_alone():
    lead = {**_LEAD, "intent_signals": {"contact_channel": "whatsapp"}}
    _, _, update_lead, _ = await _turn(lead, "+61 412 345 678")
    assert update_lead.await_args_list[-1].args[1]["notes"].startswith("CLIENT ASKED FOR WHATSAPP, NOT CALLS")


@pytest.mark.asyncio
async def test_a_call_wanted_first_withdraws_an_older_no_calls():
    """CodeRabbit #305: "no calls" and the call wanted first stood together, and the order was read as none."""
    lead = await _write({**_CALLED, "intent_signals": {"contact_channel": "no calls, email"}}, {"call_first": True})
    assert lead["intent_signals"]["contact_channel"] == "email"
    assert any(ln.startswith("Contact order: call first") for ln in lead["notes"].splitlines())


@pytest.mark.asyncio
async def test_control_the_other_ways_said_before_stay():
    lead = await _write({**_CALLED, "intent_signals": {"contact_channel": "email"}}, {"call_first": True})
    assert lead["intent_signals"]["contact_channel"] == "email"


def test_the_notes_keep_their_edge_rows_and_indentation():
    # CodeRabbit #321, round 47: each rewrite of the notes stripped the whole, a blank row at either end and the first
    # row's indentation taken with the line it placed: "\n  Called twice.\nContact order: call first\n\n" came back
    # "Called twice.". The rows kept are kept as written; notes with nothing left are empty. Controls: notes a rewrite
    # does not change give None, and a row in the middle stays where it is
    from app.pipeline.leg_groups import with_agent_lines
    from app.services import lead_service

    staff = "\n  Called twice.\nContact order: call first\n\n"
    assert notes_with_contact_order(staff, {}) == "\n  Called twice.\n\n"   # its blank row at the end kept (round 48)
    assert notes_with_contact_order("\n  Called twice.\n", {}) is None
    line = "To quote and compare: a round trip LHR ⇄ JFK for 2 adults"
    assert with_agent_lines("\n  Called twice.", [line]) == f"\n  Called twice.\n{line}"
    assert with_agent_lines(f"\n  Called twice.\n{line}", []) == "\n  Called twice."
    assert with_agent_lines(f"\n  Called twice.\n{line}", [line]) is None
    assert (lead_service._append_note("\n  Called twice.", "Chat: Prefers=Delta")
            == "\n  Called twice.\nChat: Prefers=Delta")
    assert lead_service._append_note("\n  Called twice.\nChat: Prefers=Delta", "Chat: Avoid=Delta",
                                     ("Chat: Prefers=Delta",)) == "\n  Called twice.\nChat: Avoid=Delta"
    assert lead_service._without_lines_written("\n  Called twice.\nChat: Prefers=Delta\n  Ring after 5",
                                               ("Chat: Prefers=Delta",)) == "\n  Called twice.\n  Ring after 5"
    assert lead_service._without_lines_written("Chat: Prefers=Delta\n\n", ("Chat: Prefers=Delta",)) == ""
    assert lead_service._without_lines_written("\n  Called twice.", ("Chat: Prefers=Delta",)) is None
    assert lead_service._with_leg_lines("\n  Called twice.", {}, None, None) is None
    # ... and so the lines of a leg's range of dates, written and taken away
    from app.pipeline.date_ranges import DEPARTURE, leg_lines

    legs = {"dates_legs": [{"leg": DEPARTURE, "words": "1 day either side", "before": 1, "after": 1}]}
    one = leg_lines(legs["dates_legs"], None, None)
    assert len(one) == 1
    assert lead_service._with_leg_lines("\n  Called twice.\n", legs, None, None) == f"\n  Called twice.\n{one[0]}"
    assert lead_service._with_leg_lines(f"\n  Called twice.\n{one[0]}\n", {}, None, None) == "\n  Called twice."


def test_a_blank_row_at_the_end_lasts_through_the_next_rewrite():
    # CodeRabbit #321, round 48: the rows a rewrite kept, " Called twice." and a blank row, were joined as
    # " Called twice.\n", which reads back as the one row; the next rewrite of the notes lost the blank row. Every
    # writer now writes the rows with note_rows.rows_text, the blank row at the end with the line break that keeps it.
    # Controls: notes with no blank row at the end get no line break added, and notes of blank rows alone are empty
    from app.pipeline.leg_groups import with_agent_lines
    from app.pipeline.note_rows import rows_text
    from app.services import lead_service

    cleared = notes_with_contact_order("Contact order: call first\n Called twice.\n\n", {})
    assert cleared == " Called twice.\n\n"
    assert cleared.splitlines() == [" Called twice.", ""]
    assert lead_service._append_note(cleared, "Chat: Prefers=Delta") == " Called twice.\n\nChat: Prefers=Delta"
    # ... and notes that already end so are no change: compared as the writer writes them, a line of theirs that reads
    # as ours already there and a blank row last gave notes to write that were the same
    assert lead_service._append_note("Chat: Prefers=Delta\n\n", "Chat: Prefers=Delta") is None
    line = "To quote and compare: a round trip LHR ⇄ JFK for 2 adults"
    assert with_agent_lines(cleared, [line]) == f" Called twice.\n\n{line}"
    # ... each writer, a blank row last after its rewrite too: the agents' lines and a leg's dates, before a "Chat:"
    # row that ends on one
    assert with_agent_lines("Chat: by hand\n\n", [line]) == f"{line}\nChat: by hand\n\n"
    from app.pipeline.date_ranges import DEPARTURE, leg_lines

    legs = {"dates_legs": [{"leg": DEPARTURE, "words": "1 day either side", "before": 1, "after": 1}]}
    one = leg_lines(legs["dates_legs"], None, None)
    assert lead_service._with_leg_lines("Chat: by hand\n\n", legs, None, None) == f"{one[0]}\nChat: by hand\n\n"
    assert notes_with_contact_order(cleared, {}) is None
    assert notes_with_contact_order(cleared, {"call_first": True}) == "Contact order: call first\n Called twice.\n\n"
    for rows in ([" Called twice.", ""], ["", " Called twice.", "", ""], [" Called twice."], ["a", "", "b"]):
        assert rows_text(rows).splitlines() == rows
    assert rows_text([" Called twice."]) == " Called twice."
    assert rows_text(["", "  ", ""]) == ""
    assert rows_text([]) == ""


def test_notes_without_a_line_of_ours_are_left_as_they_are():
    # CodeRabbit #321, round 48: notes of whitespace alone, with no line of ours in them, were written back empty when
    # the stored airline value was no longer text: none of ours matched, and the rows written back collapsed to "".
    # Controls: a line of ours that is there is taken away, and notes with nothing else left are then empty
    from app.services import lead_service

    assert lead_service._without_lines_written("   ", ("Chat: Prefers=Delta",)) is None
    assert lead_service._without_lines_written("\n\n", ("Chat: Prefers=Delta",)) is None
    assert lead_service._without_lines_written("   \nChat: Prefers=Delta", ("Chat: Prefers=Delta",)) == ""
    assert lead_service._without_lines_written(" Called twice.\n\nChat: Prefers=Delta",
                                               ("Chat: Prefers=Delta",)) == " Called twice.\n\n"


def test_the_call_back_rewriters_keep_the_other_rows_as_they_are():
    # CodeRabbit #321, round 49: both call-back rewriters cut the notes they gave back, so a client who turned the call
    # down lost the blank row before " Called twice.", its indentation and the blank row after it, and the lead's
    # writer built every later rewrite on what was left. They write the rows with note_rows.rows_text. Controls: notes
    # with no call-back line are no change (None), and a call-back line alone leaves nothing
    from app.pipeline.callback_intent import notes_with_callback, notes_without_call

    number = "+12025550123"
    notes = f"\n  Called twice.\nCLIENT ASKED TO BE CALLED — {number}\n\n"
    assert notes_without_call(notes, texts=False) == "\n  Called twice.\n\n"
    texts = f"CLIENT ASKED FOR TEXTS, NOT CALLS — {number}"
    assert notes_without_call(notes, texts=True) == f"\n  Called twice.\n{texts}\n\n"
    assert notes_without_call("\n  Called twice.\n\n", texts=True) is None
    assert notes_without_call(f"CLIENT ASKED TO BE CALLED — {number}", texts=False) == ""
    call = f"CLIENT ASKED TO BE CALLED — {number}"
    assert notes_with_callback("  Called twice.\n\n", call) == f"{call}\n  Called twice.\n\n"
    assert notes_with_callback(f"{texts}\n  Called twice.", call) == (
        f"{call}\n  Called twice.")
    assert notes_with_callback(None, call) == call


@pytest.mark.asyncio
async def test_the_itinerary_rewrite_keeps_a_blank_row_at_the_end():
    # CodeRabbit #321, round 49: a new itinerary cut the notes it wrote, and " Called twice." lost the blank row after
    # it for good. Controls: the same itinerary is no write, the stored notes read as the writer writes them, and an
    # itinerary on notes with no blank row at the end adds none
    lead = {"id": "L1", "notes": "Itinerary: JFK → LHR\n  Called twice.\n\n", "intent_signals": {}, "trip_notes": {}}
    out = await _write(lead, {"itinerary": "JFK → CDG"})
    assert out["notes"] == "Itinerary: JFK → CDG\n  Called twice.\n\n"
    assert (await _write(lead, {"itinerary": "JFK → LHR"}))["notes"] == lead["notes"]
    assert not [p for p in await _payloads(lead, {"itinerary": "JFK → LHR"}) if "notes" in p]
    plain = dict(lead, notes="  Called twice.")
    assert (await _write(plain, {"itinerary": "JFK → CDG"}))["notes"] == "Itinerary: JFK → CDG\n  Called twice."


@pytest.mark.asyncio
async def test_our_line_word_for_word_goes_before_a_persons_indented_copy():
    # CodeRabbit #321, round 49: our "Chat: Prefers=Delta" and a person's "  Chat: Prefers=Delta" under it read the
    # same once cut, the last copy was taken for ours, and the client's refusal of Delta took the person's row away and
    # left ours, "Prefers=Delta" beside "Avoid=Delta". A copy as this service writes it comes first. Controls: two
    # copies word for word, the last goes; and the person's copy alone, with ours not there, is read as before
    from app.services import lead_service

    lead = {"id": "L1", "notes": "Chat: Prefers=Delta\n  Chat: Prefers=Delta",
            "intent_signals": {"airline_preference": "Delta"}, "trip_notes": {}}
    out = await _write(lead, {"airline_avoid": "Delta"})
    assert out["notes"] == "  Chat: Prefers=Delta\nChat: Avoid=Delta"
    assert lead_service._ours_among(["Chat: Prefers=Delta", "  Chat: Prefers=Delta"], ("Chat: Prefers=Delta",)) == {0}
    assert lead_service._ours_among(["  Chat: Prefers=Delta", "Chat: Prefers=Delta"], ("Chat: Prefers=Delta",)) == {1}
    assert lead_service._ours_among(["Chat: Prefers=Delta", "Chat: Prefers=Delta"], ("Chat: Prefers=Delta",)) == {1}
    assert lead_service._ours_among(["x", "  Chat: Prefers=Delta"], ("Chat: Prefers=Delta",)) == {1}
    # ... the check of whose the row is reads the rows as the rewrite does, uncut: the person's row first in the notes
    # is no copy of ours word for word, and the line is not written again beside it
    assert lead_service._line_is_theirs("  Chat: Prefers=Delta\nChat: Avoid=Delta", "Chat: Prefers=Delta",
                                        ("Chat: Avoid=Delta",)) is True
    assert lead_service._line_is_theirs("Chat: Avoid=Delta", "Chat: Prefers=Delta", ("Chat: Avoid=Delta",)) is False


@pytest.mark.asyncio
async def test_a_value_that_holds_a_reach_by_part_is_no_way_to_reach_the_client():
    # CodeRabbit #321, round 49: with "window seat | Reach by: email" stored as a must-have, our line read as
    # "Chat: Must-have=window seat | Reach by: email", and its part "Reach by: email" was cut away as one other writers
    # change; a person's "Chat: Must-have=window seat | Reach by: text" was then taken for our line, and went with the
    # client's next airline. The cores are built from the signals without those other writers change. Controls: a
    # real change of the way to reach the client still replaces our older line, and lines given as text alone are read
    # as before
    from app.services import lead_service

    staff = "Chat: Must-have=window seat | Reach by: text"
    lead = {"id": "L1", "notes": staff, "intent_signals": {"must_haves": "window seat | Reach by: email"},
            "trip_notes": {}}
    out = await _write(lead, {"airline_preference": "Delta"})
    assert out["notes"].splitlines()[0] == staff
    assert len(out["notes"].splitlines()) == 2
    older = {"id": "L1", "notes": "Chat: Prefers=Delta | Reach by: text",
             "intent_signals": {"airline_preference": "Delta", "contact_channel": "email"}, "trip_notes": {}}
    assert (await _write(older, {"airline_preference": "Emirates"}))["notes"] == (
        "Chat: Prefers=Emirates | Reach by: email")
    written = lead_service._lines_written({"must_haves": "window seat | Reach by: email"})
    assert written.cores == {"Chat: Must-have=window seat | Reach by: email"}
    assert not lead_service._ours(staff, written)
    assert lead_service._ours("Chat: Prefers=Delta | Reach by: text",
                              lead_service._lines_written({"airline_preference": "Delta", "contact_channel": "email"}))
    assert lead_service._ours(staff, ("Chat: Must-have=window seat | Reach by: email",))


@pytest.mark.asyncio
async def test_a_value_that_holds_a_reach_by_part_keeps_it_when_the_channel_changes():
    # CodeRabbit #321, round 50: our "Chat: Must-have=window seat | Reach by: email | Reach by: text", the must-have
    # holding "Reach by: email", was read with both parts cut away, matched nothing once another writer stored the
    # channel whatsapp, and the next line was written beside it. Each label's part is left out once at most. Control: a
    # person's line with the same must-have and a way to reach the client in words of their own stays
    stored = {"must_haves": "window seat | Reach by: email", "contact_channel": "whatsapp"}
    ours = "Chat: Must-have=window seat | Reach by: email | Reach by: text"
    out = await _write({"id": "L1", "notes": ours, "intent_signals": stored, "trip_notes": {}},
                       {"airline_avoid": "Delta"})
    assert out["notes"] == "Chat: Must-have=window seat | Reach by: email | Avoid=Delta | Reach by: whatsapp"
    staff = "Chat: Must-have=window seat | Reach by: email | Reach by: his cell after 6"
    out = await _write({"id": "L1", "notes": staff, "intent_signals": stored, "trip_notes": {}},
                       {"airline_avoid": "Delta"})
    assert out["notes"].splitlines() == [staff, "Chat: Must-have=window seat | Reach by: email | Avoid=Delta | "
                                                "Reach by: whatsapp"]
