"""One working channel is enough, behind CONTACT_ONE_CHANNEL, off (the handover plan of 2 Dec 2026, part 3).

Between 26 Nov and 2 Dec, of the 128 chats that went on after an email left on a card or beside the quote form, 55
were asked for a number as well; of the 19 that went on after a number left for texts, 16 were asked for an email.
With the switch on, the contact the client chose and gave closes the contact questions; the other one comes back only
when they ask for that channel themselves; the first name stays, asked once and as an option.

Off: the steps as they are. The probes are the plan's conversations, as shapes: an email left beside the form and a
number asked for after it (#3972, #3980, #4004), a number left for texts and an email asked for after it (#4024).
Every name, address, number and trip here is invented.
"""

import os
import re
from contextlib import contextmanager
from unittest.mock import patch

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai import prompts  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402

EMAIL = "client@example.com"
PHONE = "+13125550100"
EMAIL_GOES = ("CRM: The request goes to the team with the email the client chose. Promise an email from their "
              "consultant: no call and no time")
NUMBER_GOES = ("CRM: The request goes to the team with the number the client left. Promise their consultant reaches "
               "them on it the way they chose (a text, or a call they asked for): no email and no time")


@contextmanager
def _switches(one: bool, *, tone: bool = False, single: bool = True, online: bool = True):
    """CONTACT_ONE_CHANNEL `one`; SKYE_TONE_V2 `tone`; CRM_SINGLE_CONTACT `single` (on in the flags row today)."""
    from app import flags

    real = flags.flag

    def _flag(name, default):
        if name == "CONTACT_ONE_CHANNEL":
            return one
        if name == "SKYE_TONE_V2":
            return tone
        if name == "CRM_SINGLE_CONTACT":
            return single
        return real(name, default)

    flags._reset_for_tests()
    with patch("app.flags.flag", side_effect=_flag), \
         patch("app.services.closing.is_within_team_hours", return_value=online), \
         patch("app.ai.prompts.build_lessons_section", return_value=None):
        yield
    flags._reset_for_tests()


def _lead(channel: str = "email", **over):
    lead = {"id": "L1", "origin_code": "PHL", "destination_code": "HNL", "departure_date": "2027-05-25",
            "return_date": "2027-06-01", "passengers": 2, "cabin_class": "first", "trip_type": "round_trip",
            "score": 40, "trip_notes": {"trip_type_source": "client"}, "intent_signals": {"contact_channel": channel}}
    lead.update(over)
    return lead


def _context(lead, visitor, *, one, history=None, **switches):
    with _switches(one, **switches):
        static, dynamic = prompts.build_conversational_prompt(
            "sales", visitor, lead=lead, history=history or [], entities={},
            metadata={"site": "bbc", "proactive_trigger": "quote"})
    lines = {ln.split(":", 1)[0]: ln for ln in dynamic.splitlines() if ":" in ln}
    return static, dynamic, lines


# ── Off: the steps as they are ──────────────────────────────────────────────

def test_the_switch_is_off_unless_the_flag_says_so(caplog):
    with _switches(False):
        assert prompts.one_channel() is False
    with _switches(True):
        assert prompts.one_channel() is True
    with patch("app.flags.flag", side_effect=RuntimeError("flags down")):
        assert prompts.one_channel() is False
    assert "one_channel: flags unreadable" in caplog.text


def test_off_an_email_left_is_still_followed_by_the_number():
    _, dynamic, lines = _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), one=False)
    assert lines["Still needed"] == "Still needed: phone number"
    assert prompts.FIRST_NAME_ASK not in dynamic


def test_off_a_number_left_is_still_followed_by_the_email():
    _, dynamic, lines = _context(_lead("text"), VisitorInfo(name="Ana Test", phone=PHONE), one=False)
    assert lines["Still needed"] == "Still needed: email"
    assert "the number the client left" not in dynamic


# ── On: the contact they chose closes the contact questions ─────────────────

def test_probe_an_email_left_is_never_followed_by_the_number():
    """#3972, #3980, #4004: "would a quick call or a text suit you better?" after the email they chose."""
    _, _, lines = _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), one=True)
    assert "Still needed" not in lines
    assert lines["CRM"] == EMAIL_GOES


def test_probe_a_number_left_for_texts_is_never_followed_by_the_email():
    """#4024: chose texts, gave a number, said "I need 3 seats" and was asked "what's the best email to reach you?"."""
    _, _, lines = _context(_lead("text", passengers=3), VisitorInfo(name="Ana Test", phone=PHONE), one=True)
    assert "Still needed" not in lines
    assert lines["CRM"] == NUMBER_GOES
    assert "Contact wishes" in lines and "text" in lines["Contact wishes"]


@pytest.mark.parametrize("visitor, channel", [
    (VisitorInfo(email=EMAIL), "email"),
    (VisitorInfo(phone=PHONE), "text"),
])
def test_the_first_name_is_the_one_thing_left_and_an_option(visitor, channel):
    _, dynamic, lines = _context(_lead(channel), visitor, one=True)
    assert lines["Still needed"] == "Still needed: name"
    assert f'"{prompts.FIRST_NAME_ASK}"' in dynamic
    assert "never ask again" in dynamic
    assert dynamic.count("Ask next:") == 1
    # The request goes with or without the name: nothing is said to wait for it.
    assert lines["CRM"] == (EMAIL_GOES if channel == "email" else NUMBER_GOES)


def test_the_trip_comes_before_the_name_and_the_other_contact_never():
    """The route known, the dates not: the dates are asked, the name after them, the other contact not at all."""
    lead = _lead(departure_date=None, return_date=None)
    _, dynamic, lines = _context(lead, VisitorInfo(email=EMAIL), one=True)
    still = lines["Still needed"]
    assert "departure date" in still and "name" in still
    assert "phone number" not in still
    assert prompts.FIRST_NAME_ASK not in dynamic


# ── On: the first name is asked once (CodeRabbit #313) ──────────────────────
# With one contact in and no first name, "Ask next: the first name" came back on every reply, and once the question
# had left the ten messages the model reads, nothing said it had been asked.

_NAME_ASKED = [
    {"role": "ai", "content": f"Thanks, your quote goes to the contact you left. {prompts.FIRST_NAME_ASK}"},
    {"role": "user", "content": "no thanks"},
]
# Twelve messages on: the question is out of the history, and only the lead's mark says it was put.
_LATER = [{"role": role, "content": text} for role, text in
          [("user", "is the fare refundable?"), ("ai", "Your consultant confirms the fare rules with the quote.")] * 6]
_ONE_CONTACT = [(VisitorInfo(email=EMAIL), "email"), (VisitorInfo(phone=PHONE), "text")]


def _marked(channel: str = "email", **over):
    """The lead once a name question got no name (orchestrator, Step 4)."""
    return _lead(channel, intent_signals={"contact_channel": channel, "first_name_asked": True}, **over)


def _name_closed(dynamic, lines, channel):
    assert "Still needed" not in lines
    # The instruction is gone (it quotes the question); the question itself may still stand in the history shown.
    assert f'"{prompts.FIRST_NAME_ASK}"' not in dynamic and "Ask next: the first name" not in dynamic
    assert lines["First name"].startswith("First name: asked once already")
    # The request still goes with the one contact: nothing waits for the name.
    assert lines["CRM"] == (EMAIL_GOES if channel == "email" else NUMBER_GOES)


@pytest.mark.parametrize("visitor, channel", _ONE_CONTACT)
def test_the_first_name_is_not_asked_again_while_its_question_is_in_the_history(visitor, channel):
    _, dynamic, lines = _context(_lead(channel), visitor, one=True, history=_NAME_ASKED)
    _name_closed(dynamic, lines, channel)


@pytest.mark.parametrize("visitor, channel", _ONE_CONTACT)
def test_nor_once_its_question_has_left_the_history(visitor, channel):
    _, dynamic, lines = _context(_marked(channel), visitor, one=True, history=_LATER)
    _name_closed(dynamic, lines, channel)
    # The same chat without the mark is what the finding saw: the question put again.
    _, again, still = _context(_lead(channel), visitor, one=True, history=_LATER)
    assert still["Still needed"] == "Still needed: name" and f'"{prompts.FIRST_NAME_ASK}"' in again


def test_an_agents_name_question_is_the_one_ask_too():
    history = [{"role": "agent", "content": "Hi, Dana here. May I have your name, please?"},
               {"role": "user", "content": "just the quote, thanks"}]
    _, dynamic, lines = _context(_lead(), VisitorInfo(email=EMAIL), one=True, history=history)
    _name_closed(dynamic, lines, "email")


def test_the_branch_not_taken_a_name_only_spoken_of_leaves_the_first_ask():
    """A rule about the name is no question for it, and the client's own words never are."""
    history = [{"role": "ai", "content": "The name on the ticket must match the passport. Which cabin would you like?"},
               {"role": "user", "content": "business. what is your name?"}]
    _, dynamic, lines = _context(_lead(), VisitorInfo(email=EMAIL), one=True, history=history)
    assert lines["Still needed"] == "Still needed: name"
    assert f'"{prompts.FIRST_NAME_ASK}"' in dynamic and "First name" not in lines


def test_the_mark_changes_nothing_while_the_switch_is_off():
    _, dynamic, lines = _context(_marked(), VisitorInfo(email=EMAIL), one=False, history=_LATER)
    assert "name" in lines["Still needed"] and "phone number" in lines["Still needed"]
    assert "First name" not in lines and "asked once already" not in dynamic


def test_the_mark_changes_nothing_where_one_contact_does_not_reach_the_team():
    _, _, lines = _context(_marked(), VisitorInfo(email=EMAIL), one=True, single=False, history=_LATER)
    assert "name" in lines["Still needed"] and "phone number" in lines["Still needed"]
    assert "First name" not in lines


def test_a_name_given_after_all_is_simply_collected():
    _, _, lines = _context(_marked(), VisitorInfo(name="Ana Test", email=EMAIL), one=True, history=_LATER)
    assert "Still needed" not in lines and "First name" not in lines
    assert "name" in lines["Collected"] and lines["CRM"] == EMAIL_GOES


def test_the_trip_is_still_asked_for_once_the_name_is_closed():
    """The name asked and left, the dates not known: the dates are asked, the name never again."""
    _, dynamic, lines = _context(_marked(departure_date=None, return_date=None), VisitorInfo(email=EMAIL), one=True,
                                 history=_LATER)
    assert "departure date" in lines["Still needed"] and "name" not in lines["Still needed"]
    assert f'"{prompts.FIRST_NAME_ASK}"' not in dynamic and "First name" in lines


@pytest.mark.parametrize("channel", ["text", "email", None])
def test_with_both_contacts_in_the_name_asked_once_stays_closed(channel):
    """CodeRabbit #313, round 2: a number left for texts, the name asked and left, then the email given too. No
    contact closed the other, and the name came back to "Still needed"."""
    both = VisitorInfo(email=EMAIL, phone=PHONE)
    lead = _lead(channel, intent_signals={"contact_channel": channel, "first_name_asked": True} if channel
                 else {"first_name_asked": True})
    _, dynamic, lines = _context(lead, both, one=True, history=_LATER)
    assert "Still needed" not in lines
    assert f'"{prompts.FIRST_NAME_ASK}"' not in dynamic and lines["First name"].startswith("First name: asked once")
    if channel == "email":
        # The email they chose: the line the email chooser always had.
        assert lines["CRM"] == EMAIL_GOES
    else:
        assert lines["CRM"] == ("CRM: The request goes to the team with the email and the number the client left. "
                                "Promise their consultant reaches them the way they chose: no time")


def test_with_both_contacts_in_the_first_ask_and_the_switch_off_are_as_before():
    both = VisitorInfo(email=EMAIL, phone=PHONE)
    # Not asked yet: the name is still to ask, once.
    _, _, first = _context(_lead("text"), both, one=True, history=[])
    assert first["Still needed"] == "Still needed: name" and "First name" not in first
    # Off: the mark changes nothing.
    _, _, off = _context(_marked("text"), both, one=False, history=_LATER)
    assert off["Still needed"] == "Still needed: name" and "First name" not in off
    # Where one contact does not reach the team, nothing is closed either.
    _, _, gated = _context(_marked("text"), both, one=True, single=False, history=_LATER)
    assert gated["Still needed"] == "Still needed: name"


def test_the_one_rule_closes_the_name_with_the_contact():
    with _switches(True):
        assert prompts.one_channel_drops(_marked(), EMAIL, None, "email") == {"phone number", "name"}
        assert prompts.one_channel_drops(_marked("text"), None, PHONE, "text") == {"email", "name"}
        assert prompts.one_channel_drops(_lead(), EMAIL, None, "email", _NAME_ASKED) == {"phone number", "name"}
        # Not asked yet: the name is still to ask, once.
        assert prompts.one_channel_drops(_lead(), EMAIL, None, "email") == {"phone number"}
        assert prompts.one_channel_drops(_lead(), EMAIL, None, "email", _LATER) == {"phone number"}
        # Both contacts in: no contact closes the other, and the name asked once stays closed (round 2).
        assert prompts.one_channel_drops(_marked("text"), EMAIL, PHONE, "text") == {"name"}
        assert prompts.one_channel_drops(_lead("text"), EMAIL, PHONE, "text") == set()
        # No contact in: the mark closes nothing.
        assert prompts.one_channel_drops(_marked("text"), None, None, "text") == set()
    with _switches(False):
        assert prompts.one_channel_drops(_marked(), EMAIL, None, "email", _NAME_ASKED) == set()


def test_what_counts_as_the_first_name_already_asked():
    assert prompts.first_name_offered(_marked()) is True
    assert prompts.first_name_offered(_lead(), _NAME_ASKED) is True
    assert prompts.first_name_offered(_lead()) is False
    assert prompts.first_name_offered(_lead(), _LATER) is False
    # The client's own words never count; nor a lead of another shape (most rows hold a legacy list).
    assert prompts.first_name_offered(_lead(), [{"role": "user", "content": "what is your name?"}]) is False
    assert prompts.first_name_offered({"intent_signals": ["first_name_asked"]}) is False
    assert prompts.first_name_offered(None, None) is False


# ── On: the other contact comes back only when they ask for it ──────────────

@pytest.mark.parametrize("signals", [
    {"contact_channel": "email, text"},
    {"contact_channel": "email, whatsapp"},
    {"contact_channel": "email", "callback_requested": True},
])
def test_a_text_or_a_call_they_ask_for_brings_the_number_back(signals):
    _, _, lines = _context(_lead(intent_signals=signals), VisitorInfo(name="Ana Test", email=EMAIL), one=True)
    assert "phone number" in lines["Still needed"]
    assert lines["CRM"] != EMAIL_GOES


def test_an_email_they_ask_for_brings_the_email_back():
    """A number on file and "email me the fares": the newest wish is theirs."""
    _, dynamic, lines = _context(_lead("text, email"), VisitorInfo(name="Ana Test", phone=PHONE), one=True)
    assert lines["Still needed"] == "Still needed: email"
    assert "Ask next: the email" in dynamic
    assert lines["CRM"] != NUMBER_GOES


def test_both_contacts_on_file_ask_for_nothing_more():
    _, _, lines = _context(_lead("text"), VisitorInfo(name="Ana Test", email=EMAIL, phone=PHONE), one=True)
    assert "Still needed" not in lines
    assert lines["CRM"] == "CRM: Ready to submit"


# ── On: only where one contact reaches the team ─────────────────────────────

@pytest.mark.parametrize("visitor, channel, still", [
    (VisitorInfo(name="Ana Test", email=EMAIL), "email", "Still needed: phone number"),
    (VisitorInfo(name="Ana Test", phone=PHONE), "text", "Still needed: email"),
])
def test_without_the_single_contact_crm_the_other_contact_is_still_asked(visitor, channel, still):
    _, _, lines = _context(_lead(channel), visitor, one=True, single=False)
    assert lines["Still needed"] == still
    assert "goes to the team with" not in lines.get("CRM", "")


def test_without_the_abandoned_lead_job_the_other_contact_is_still_asked():
    from config.settings import settings

    with patch.object(settings, "abandoned_cron_enabled", False):
        _, _, email = _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), one=True)
        _, _, number = _context(_lead("text"), VisitorInfo(name="Ana Test", phone=PHONE), one=True)
    assert email["Still needed"] == "Still needed: phone number"
    assert number["Still needed"] == "Still needed: email"


# ── Beside the tone's switch ────────────────────────────────────────────────

def test_the_tone_alone_keeps_its_own_rule_and_asks_the_email_after_a_number():
    """SKYE_TONE_V2 on, this switch off: the email chooser's number is dropped as before; the rest is today's."""
    _, _, email = _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), one=False, tone=True)
    assert "Still needed" not in email and email["CRM"] == EMAIL_GOES
    _, dynamic, number = _context(_lead("text"), VisitorInfo(name="Ana Test", phone=PHONE), one=False, tone=True)
    assert number["Still needed"] == "Still needed: email"
    assert prompts.FIRST_NAME_ASK not in dynamic


def test_no_long_dash_and_no_price_in_the_new_lines():
    for text in (prompts.FIRST_NAME_ASK, NUMBER_GOES):
        assert "—" not in text and "$" not in text


# ── The same rule where no model writes: the template questions and the queue reply ─────────────────────────────

def _asked_by_template(channel, visitor, *, one, lead=None, history=None):
    """The templates the generator asked for with no budget left (its own questions, no model)."""
    from app.pipeline import generator
    from app.pipeline.intent import Intent

    with _switches(one), patch.object(generator, "get_template", wraps=generator.get_template) as tpl:
        generator.generate_response(
            intent=Intent.NEW_BOOKING, entities={"_raw_message": "ok"}, kb_results=[], visitor=visitor,
            lead=lead or _lead(channel), history=history or [], tunnel="sales", budget_remaining=0,
        )
    return [c.args[0] for c in tpl.call_args_list]


def test_the_templates_ask_for_the_other_contact_only_while_the_switch_is_off():
    email_only = VisitorInfo(name="Ana Test", email=EMAIL)
    number_only = VisitorInfo(name="Ana Test", phone=PHONE)
    assert "ask_phone" in _asked_by_template("email", email_only, one=False)
    assert "ask_email" in _asked_by_template("text", number_only, one=False)
    assert "ask_phone" not in _asked_by_template("email", email_only, one=True)
    assert "ask_email" not in _asked_by_template("text", number_only, one=True)
    # A text they ask for brings the number's question back.
    assert "ask_phone" in _asked_by_template("email, text", email_only, one=True)


async def _queue_reply(conv: dict, channel: str, *, one: bool):
    """The reply to "can I talk to a person?" with nobody free: it asks the next missing piece."""
    from unittest.mock import AsyncMock, MagicMock

    from app.services.handoff import get_handoff_response

    visitor = MagicMock(name="v")
    visitor.name = None; visitor.email = None; visitor.phone = None
    with _switches(one), \
         patch("app.services.routing.route_conversation",
               new=AsyncMock(return_value={"agent_id": None, "mode": "ai", "agent_name": None})), \
         patch("app.services.handoff._handoff_phrase_recently_sent", new=AsyncMock(return_value=False)), \
         patch("app.services.handoff.db.update_conversation", new=AsyncMock()), \
         patch("app.services.handoff.db.get_conversation_simple",
               new=AsyncMock(return_value={"id": "c1", "metadata": {"proactive_trigger": "quote"}, **conv})), \
         patch("app.services.lead_service.get_or_create_lead", new=AsyncMock(return_value=_lead(channel))), \
         patch("app.services.routing.queue_for_person", new=AsyncMock()), \
         patch("app.pipeline.orchestrator._fire_and_forget", lambda coro: coro.close()):
        text, _model = await get_handoff_response("c1", "sales", visitor)
    return text


@pytest.mark.asyncio
@pytest.mark.parametrize("conv, channel, word", [
    ({"visitor_name": "Ana Test", "visitor_email": EMAIL}, "email", "number"),
    ({"visitor_name": "Ana Test", "visitor_phone": PHONE}, "text", "email"),
])
async def test_the_queue_reply_asks_for_the_other_contact_only_while_the_switch_is_off(conv, channel, word):
    off = await _queue_reply(conv, channel, one=False)
    assert "While they join" in off and word in off.lower() and "?" in off
    on = await _queue_reply(conv, channel, one=True)
    assert "While they join" not in on and "?" not in on


def test_the_template_asks_the_first_name_once_too():
    """With no budget the generator asks from templates: the same one ask, the mark or the history closing it."""
    email_only = VisitorInfo(email=EMAIL)
    assert "ask_name" in _asked_by_template("email", email_only, one=True)
    assert "ask_name" not in _asked_by_template("email", email_only, one=True, lead=_marked())
    # Asked two replies back, so the template's own "did I just ask" check no longer sees it.
    earlier = _NAME_ASKED + [{"role": "ai", "content": "Got it. Your consultant will email the options."},
                             {"role": "user", "content": "ok"}]
    assert "ask_name" not in _asked_by_template("email", email_only, one=True, history=earlier)
    # Off, the mark closes nothing: with both contacts in, the name is asked as it is today. On, it stays closed.
    both = VisitorInfo(email=EMAIL, phone=PHONE)
    assert "ask_name" in _asked_by_template("email", both, one=False, lead=_marked())
    assert "ask_name" not in _asked_by_template("text", both, one=True, lead=_marked("text"))
    assert "ask_name" in _asked_by_template("text", both, one=True)


# ── The mark itself: written by the pipeline, kept on the lead ──────────────────────────────────────────────────

_CID = "aaaaaaaa-bbbb-cccc-dddd-000000000313"


class _Stop(Exception):
    """Raised by the patched validate_response: the pipeline reached STEP 7."""


async def _handed_to_the_lead(message, history, *, one, lead=None, visitor=None):
    """Run the pipeline up to STEP 7 and return every set of entities it handed the lead."""
    from contextlib import ExitStack
    from unittest.mock import AsyncMock

    from app.pipeline.generator import GeneratedResponse
    from app.pipeline.orchestrator import _pipeline

    conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": {}}
    update = AsyncMock()
    with _switches(one), ExitStack() as stack:
        for target, value in (
            ("app.services.conversation_service.get_or_create_conversation", AsyncMock(return_value=conv)),
            ("app.services.conversation_service.add_message", AsyncMock(return_value={"id": "m1"})),
            ("app.pipeline.orchestrator.db.get_recent_messages", AsyncMock(return_value=list(history))),
            ("app.services.moderation.moderate_message", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_conversation", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_lead", AsyncMock()),
            ("app.pipeline.orchestrator.lead_service.get_or_create_lead",
             AsyncMock(return_value=dict(lead or _lead(conversation_id=_CID)))),
            ("app.pipeline.orchestrator.lead_service.update_lead_from_entities", update),
        ):
            stack.enter_context(patch(target, new=value))
        stack.enter_context(patch("app.pipeline.intent.claude_classify", return_value=(None, 0.0)))
        stack.enter_context(patch("app.pipeline.orchestrator.validate_response", side_effect=_Stop("stop")))
        stack.enter_context(patch("app.pipeline.orchestrator.generate_response",
                                  return_value=GeneratedResponse(text="Noted.", model_used="sonnet")))
        with pytest.raises(_Stop):
            await _pipeline(_CID, message, "sales", visitor or VisitorInfo(email=EMAIL), None,
                            _persist_state={"ai_persisted": False})
    return [c.args[1] for c in update.await_args_list]


def _marks(handed) -> bool:
    return any(e.get("first_name_asked") is True for e in handed)


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["no thanks", "is the fare refundable?"])
async def test_a_name_question_left_without_a_name_is_marked_on_the_lead(message):
    """Turned down or passed over: either way the one ask is spent, and the lead is told so."""
    handed = await _handed_to_the_lead(message, _NAME_ASKED[:1], one=True)
    assert _marks(handed), handed
    assert all(not e.get("name") for e in handed)


@pytest.mark.asyncio
async def test_the_branch_not_taken_a_name_given_is_stored_and_nothing_is_marked():
    handed = await _handed_to_the_lead("Maria", _NAME_ASKED[:1], one=True)
    assert handed and handed[0].get("name") == "Maria"
    assert not _marks(handed)


@pytest.mark.asyncio
async def test_nothing_is_marked_without_a_name_question_or_with_the_switch_off():
    cabin = [{"role": "ai", "content": "Which cabin would you like?"}]
    assert not _marks(await _handed_to_the_lead("business please", cabin, one=True))
    assert not _marks(await _handed_to_the_lead("no thanks", _NAME_ASKED[:1], one=False))
    # A name already on file, or the mark already on the lead: nothing to write again.
    named = VisitorInfo(name="Ana Test", email=EMAIL)
    assert not _marks(await _handed_to_the_lead("no thanks", _NAME_ASKED[:1], one=True, visitor=named))
    assert not _marks(await _handed_to_the_lead("no thanks", _NAME_ASKED[:1], one=True,
                                                lead=_marked(conversation_id=_CID)))


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["skip", "Pass", "never mind", "I'm good", "Skip, thanks"])
async def test_a_reply_that_leaves_the_name_question_names_nobody(message):
    """Letters only and short, each was read as the client's name ("Skip", "Never Mind", "Good") and went to the team
    as one. With the first name an option, it is a no: nothing stored, and the one ask is spent."""
    handed = await _handed_to_the_lead(message, _NAME_ASKED[:1], one=True)
    assert all(not e.get("name") for e in handed), handed
    assert _marks(handed)


@pytest.mark.asyncio
async def test_the_branch_not_taken_a_name_is_a_name_and_off_nothing_changes():
    # A name that only holds such a word is still a name.
    handed = await _handed_to_the_lead("Skip Johnson", _NAME_ASKED[:1], one=True)
    assert handed[0].get("name") == "Skip Johnson" and not _marks(handed)
    # Off, the reply is read as it is today.
    handed = await _handed_to_the_lead("skip", _NAME_ASKED[:1], one=False)
    assert handed[0].get("name") == "Skip" and not _marks(handed)


def test_what_leaves_the_name_question():
    from app.pipeline.contact_capture import leaves_the_name

    for said in ("skip", "skip it", "Skip, thanks", "pass", "I'll pass", "nah", "nvm", "never mind", "nevermind",
                 "doesn't matter", "optional", "anonymous", "go ahead", "I’m good", "no name", "sin nombre",
                 # Beside the contact given with it (CodeRabbit #313, round 2).
                 "skip, client@example.com", "client@example.com skip", "skip. my email is client@example.com",
                 "never mind, client@example.com", "I'm good, client@example.com", "nah 2105550100",
                 "pass - +1 312 555 0100"):
        assert leaves_the_name(said), said
    for said in ("Maria", "John Smith", "Skip Johnson", "Marie Blank", "my name is Skip", "Good", "", None,
                 "skip the return flight", "pass me to an agent", "no thanks",
                 "Skip Johnson, skip@example.com", "my name is Skip, skip@example.com", "Ana Popescu, ana@example.com",
                 "client@example.com", "2105550100"):
        assert not leaves_the_name(said), said


@pytest.mark.asyncio
async def test_a_decline_beside_a_contact_keeps_the_contact_and_names_nobody():
    handed = await _handed_to_the_lead("skip, client@example.com", _NAME_ASKED[:1], one=True,
                                       visitor=VisitorInfo(phone=PHONE))
    assert handed and all(not e.get("name") for e in handed), handed
    assert handed[0].get("email") == "client@example.com" and _marks(handed)
    # The branch not taken: a name beside the same contact is the client's name.
    handed = await _handed_to_the_lead("Ana Popescu, ana@example.com", _NAME_ASKED[:1], one=True,
                                       visitor=VisitorInfo(phone=PHONE))
    assert handed[0].get("name") == "Ana Popescu" and not _marks(handed)


# ── The callback branch: a number given ends the turn before the model, and follows the same rule ─────────────

async def _callback_reply(message, history, *, one, lead=None, visitor=None):
    """Run a turn that gives a number to be reached on (STEP 3.45); returns the reply and what was saved as a name."""
    from contextlib import ExitStack
    from unittest.mock import AsyncMock

    from app.pipeline.orchestrator import _pipeline

    conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": {}}
    named = AsyncMock()
    lead_writes = AsyncMock()
    with _switches(one), ExitStack() as stack:
        for target, value in (
            ("app.services.conversation_service.get_or_create_conversation", AsyncMock(return_value=conv)),
            ("app.services.conversation_service.add_message", AsyncMock(return_value={"id": "m1"})),
            ("app.pipeline.orchestrator.db.get_recent_messages", AsyncMock(return_value=list(history))),
            ("app.services.moderation.moderate_message", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_conversation", AsyncMock(return_value={"id": _CID})),
            ("app.pipeline.orchestrator.db.update_lead", lead_writes),
            ("app.pipeline.orchestrator.lead_service.get_or_create_lead",
             AsyncMock(return_value=dict(lead or _lead("text", conversation_id=_CID)))),
            ("app.pipeline.orchestrator.lead_service.update_lead_from_entities", named),
            ("app.services.routing.queue_for_person", AsyncMock()),
            ("app.services.tasks_service.task_from_callback", AsyncMock()),
            ("app.services.tasks_service.withdraw_call_tasks", AsyncMock(return_value=0)),
        ):
            stack.enter_context(patch(target, new=value))
        resp = await _pipeline(_CID, message, "sales", visitor or VisitorInfo(name="Ana Test"), None,
                               _persist_state={"ai_persisted": False})
    _callback_reply.signals = [c.args[1].get("intent_signals") or {} for c in lead_writes.await_args_list]
    return resp.message, [c.args[1].get("name") for c in named.await_args_list]


_TEXT_OR_CALL = [{"role": "ai", "content": "Would a text or a quick call suit you better?"}]


@pytest.mark.asyncio
async def test_the_callback_branch_does_not_ask_for_the_email_after_the_number():
    """CodeRabbit #313, round 2: the trip complete, a name on file, a number given for texts. The branch asked
    "what's the best email" after it, the one question the switch closes."""
    on, _ = await _callback_reply("text me on 2105550100", _TEXT_OR_CALL, one=True)
    assert "text you on +12105550100" in on
    assert "email" not in on.lower(), on
    # The branch not taken: off, the email is asked after the number, as today.
    off, _ = await _callback_reply("text me on 2105550100", _TEXT_OR_CALL, one=False)
    assert "email" in off.lower(), off
    # An email the client asked for is still asked: the newest wish is theirs.
    wants = await _callback_reply("text me on 2105550100", _TEXT_OR_CALL, one=True,
                                  lead=_lead("text, email", conversation_id=_CID))
    assert "email" in wants[0].lower(), wants[0]


@pytest.mark.asyncio
async def test_the_callback_branch_takes_no_decline_for_a_name_and_asks_it_no_more():
    """"skip, 2105550100" to the optional name question: the number is kept, nobody is named "Skip", and neither the
    name nor the email is asked after it."""
    asked = [{"role": "ai", "content": f"Got it. {prompts.FIRST_NAME_ASK}"}]
    reply, names = await _callback_reply("skip, text me on 2105550100", asked, one=True, visitor=VisitorInfo())
    assert names == [] and "Skip" not in reply
    assert "text you on +12105550100" in reply and "name" not in reply.lower() and "email" not in reply.lower()
    # The branch not taken: off, the reply is read as it is today, and the name is asked again.
    _, names_off = await _callback_reply("skip, text me on 2105550100", asked, one=False, visitor=VisitorInfo())
    assert names_off == ["Skip"]


@pytest.mark.asyncio
async def test_the_callback_branch_marks_the_name_question_it_leaves_and_a_later_one_asks_no_more():
    """CodeRabbit #313, round 3: the callback branch ends the turn before step 4, so it marks the name question
    itself. A later callback turn, the question long out of the history, reads the mark and asks for no name."""
    asked = [{"role": "ai", "content": f"Got it. {prompts.FIRST_NAME_ASK}"}]
    await _callback_reply("skip, text me on 2105550100", asked, one=True, visitor=VisitorInfo())
    assert any(s.get("first_name_asked") is True for s in _callback_reply.signals), _callback_reply.signals
    # Later: the question is gone from the history; the lead holds the mark.
    marked = _lead("text", conversation_id=_CID, intent_signals={"contact_channel": "text", "first_name_asked": True})
    later, names = await _callback_reply("text me on 2105550111 instead", _LATER, one=True, lead=marked,
                                         visitor=VisitorInfo())
    assert names == [] and "name" not in later.lower() and "email" not in later.lower(), later
    # The branch not taken: without the mark, the same later turn asks for the name, as the first ask.
    unmarked = _lead("text", conversation_id=_CID)
    first, _ = await _callback_reply("text me on 2105550111 instead", _LATER, one=True, lead=unmarked,
                                     visitor=VisitorInfo())
    assert "name" in first.lower(), first
    # A name given, or the switch off: nothing is marked.
    await _callback_reply("Ana Popescu, text me on 2105550100", asked, one=True, visitor=VisitorInfo())
    assert not any(s.get("first_name_asked") for s in _callback_reply.signals)
    await _callback_reply("skip, text me on 2105550100", asked, one=False, visitor=VisitorInfo())
    assert not any(s.get("first_name_asked") for s in _callback_reply.signals)


def test_the_mark_is_kept_with_the_leads_signals_and_says_nothing_to_the_agent():
    from app.services import lead_service

    assert "first_name_asked" in lead_service.SIGNAL_KEYS
    assert lead_service.signals_from_entities({"first_name_asked": True}) == {"first_name_asked": True}
    assert lead_service.signals_from_entities({"first_name_asked": None}) == {}
    assert lead_service.build_chat_context_line({"first_name_asked": True}) is None


# ── The tracking query reads Skye's question the same way (scripts/one_channel_tracking.sql) ────────────────────

def _tracking():
    """The query and its patterns as it holds them. Postgres and Python read these patterns alike."""
    sql = open(os.path.join(os.path.dirname(__file__), "..", "scripts", "one_channel_tracking.sql")).read()
    phone = "".join(re.search(r"select '([^']+)'\s*\|\| '([^']+)'\s*as phone", sql).groups())
    email = re.search(r"'([^']+)' as email", sql).group(1)
    to_the_question = re.search(r"'([^']+)' as to_the_question", sql).group(1)
    return sql, phone, email, to_the_question


@pytest.mark.parametrize("said, asked, named", [
    # The number named inside the question: an ask by both readings.
    ("Thanks! What's the best number to reach you?", True, True),
    ("Would a text or a quick call suit you better?", True, True),
    ("Can I take a phone number for your consultant?", True, True),
    # An ask spread over two sentences: only the wider reading sees it.
    ("Your consultant may need a phone number as well. Could you share it?", False, True),
    # CodeRabbit #313: a fare called "numbers", or "a number of", beside a question about something else.
    ("I'll have real numbers for you shortly. Does a morning departure work?", False, False),
    ("There are a number of ways to route this. Which date suits you best?", False, False),
    # The number named before a semicolon, the question after it (CodeRabbit #313, round 2): no ask, by the strict one.
    ("Your phone is already saved; which dates work?", False, True),
    # The branch not taken: no question at all, and a question that names no contact.
    ("Your consultant will write to the email you left.", False, False),
    ("Which cabin would you like?", False, False),
])
def test_the_tracking_counts_a_number_asked_for_only_inside_the_question(said, asked, named):
    _sql, phone, _email, to_the_question = _tracking()
    assert bool(re.search(phone + to_the_question, said, re.I)) is asked
    assert bool("?" in said and re.search(phone, said, re.I)) is named


@pytest.mark.parametrize("said, asked, named", [
    ("And what's the best email for the quote?", True, True),
    ("I'll send it by email. Any flexibility on the dates?", False, True),
    ("Got it, a text it is. Which cabin would you like?", False, False),
])
def test_the_tracking_counts_an_email_asked_for_only_inside_the_question(said, asked, named):
    _sql, _phone, email, to_the_question = _tracking()
    assert bool(re.search(email + to_the_question, said, re.I)) is asked
    assert bool("?" in said and re.search(email, said, re.I)) is named


def test_the_tracking_rate_is_a_share_of_the_chats_that_went_on():
    """CodeRabbit #313: the chats asked for the other contact are counted among those that went on, so the rate
    cannot pass 100; the ones where the client never wrote again have their own column."""
    sql, *_ = _tracking()
    assert "count(*) filter (where r.went_on and r.other_asked) as other_asked" in sql
    assert "count(*) filter (where r.went_on and r.other_named) as other_named" in sql
    rate = sql[sql.index("round(100.0"):sql.index("as other_asked_per_100_that_went_on")]
    assert "filter (where r.went_on and r.other_asked)" in rate
    assert "nullif(count(*) filter (where r.went_on), 0)" in rate
    assert "count(*) filter (where not r.went_on and r.other_named) as asked_and_silent" in sql
    assert "filter (where r.other_asked)" not in sql
    # Both readings keep Skye's own channel question out ("a text or email?").
    assert sql.count("m.content !~* 'text or email'") == 2
    # The query selects counts only.
    assert "m.content as" not in sql and "visitor_email," not in sql and "visitor_phone," not in sql
