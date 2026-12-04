"""Answer first (#301): the 30 Nov chat, read message by message, and what each reply may ask.

The chat: Perth to Rhodes in First for three, opened by the card. The client wrote "ai", then "give me two
airlinews to compare", then "no email"; each reply asked for a contact (the email twice, then a number) and the
client left. A question or a refusal is now answered in the chat, and a refusal holds every channel until the client
asks for the fares or chooses one. Each case has its control: the message that keeps today's flow (rule 5).

Every name, address and number here is invented."""

import os
import sys
import time
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai.prompts import build_conversational_prompt  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402
from app.pipeline import answer_first as af  # noqa: E402
from app.pipeline.intent import Intent  # noqa: E402

_CARD = {"role": "ai", "content": "Hi, I'm Skye from Buy Business Class. I see you're looking at Perth → Rhodes, "
                                  "Dec 10 – Dec 20, 3 adults in First. Want an agent to check private fares for "
                                  "exactly this trip?"}
_ANSWERED_AI = {"role": "ai", "content": "Yes, I'm Skye, the AI travel agent at Buy Business Class. What would you like "
                                         "to know about your trip?"}
_ASKED_EMAIL = {"role": "ai", "content": "Your consultant checks live routings and private First fares. What's the "
                                         "best email to send them to?"}
_META = {"proactive_trigger": "quote"}


@pytest.fixture(autouse=True)
def _health():
    """The card buttons' counts as they were: the leaving tests here add to them, and other files count from zero."""
    from app.pipeline import card_buttons

    saved = dict(card_buttons.CARD_BUTTONS_HEALTH)
    yield
    card_buttons.CARD_BUTTONS_HEALTH.clear()
    card_buttons.CARD_BUTTONS_HEALTH.update(saved)


def _row(cid, role, text, model_used=None):
    return {"id": "m1", "role": role, "content": text, "created_at": "2026-11-30T10:00:00Z"}


def _user(text: str) -> dict:
    return {"role": "user", "content": text}


def _in(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def _lead(**over) -> dict:
    lead = {"origin_code": "PER", "destination_code": "RHO", "departure_date": _in(10), "return_date": _in(20),
            "passengers": 3, "cabin_class": "first", "score": 40}
    lead.update(over)
    return lead


def _dynamic(history, lead=None, visitor=None, entities=None) -> str:
    _static, dynamic = build_conversational_prompt(
        "sales", visitor or VisitorInfo(), lead=lead if lead is not None else _lead(), history=history,
        entities={"_metadata": _META, **(entities or {})},
    )
    return dynamic


def _static() -> str:
    static, _dynamic_part = build_conversational_prompt("sales", VisitorInfo())
    return static


# The chat as it went, up to each of the client's messages.
_AI = [_CARD, _user("ai")]
_COMPARE = [_CARD, _user("ai"), _ANSWERED_AI, _user("give me two airlinews to compare")]
_NO_EMAIL = _COMPARE + [_ASKED_EMAIL, _user("no email")]
_NO_EMAIL_LEAD = _lead(intent_signals={"contact_channel": "no email"})


# ── One message, read ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, before, turn", [
    # The chat's three messages.
    ("ai", _CARD["content"], af.QUESTION),
    ("give me two airlinews to compare", _ANSWERED_AI["content"], af.QUESTION),
    ("no email", _ASKED_EMAIL["content"], af.REFUSAL),
    # Other ways to ask the same.
    ("Am I speaking to AI?", None, af.QUESTION),
    ("r u a bot", None, af.QUESTION),
    ("¿eres un bot?", None, af.QUESTION),
    ("Emirates vs Qatar", None, af.QUESTION),
    ("which airlines fly there?", None, af.QUESTION),
    ("is there a direct flight?", None, af.QUESTION),
    ("No problem, which airlines?", _CARD["content"], af.QUESTION),     # "no problem" turns nothing down
    # Other refusals.
    ("I don't want to give my phone number", None, af.REFUSAL),
    ("please don't call me", None, af.REFUSAL),
    ("no thanks", _CARD["content"], af.REFUSAL),                        # the agent's offer, declined
    ("neither", "Would a text or a quick call suit you better?", af.REFUSAL),
    # Consent: the fares asked for, a channel chosen, a contact given.
    ("no email, text me the options", _ASKED_EMAIL["content"], af.CONSENT),
    ("Yes, email me the fares", _CARD["content"], af.CONSENT),
    ("yes", _CARD["content"], af.CONSENT),
    ("yes please send them", _CARD["content"], af.CONSENT),
    ("call me", None, af.CONSENT),
    ("can you send me the quote", None, af.CONSENT),
    ("ana@example.com", None, af.CONSENT),
    ("+1 312 555 0100", None, None),                                   # the lead takes it; nothing to ask after it
    # "send" asks to receive only with what it sends (CodeRabbit #301): a comparison asked for here stays a question.
    ("Can you send me two airlines to compare?", None, af.QUESTION),
    ("send me two options to compare", None, af.QUESTION),
    ("send me the options", None, af.CONSENT),
    ("send them over", _CARD["content"], af.CONSENT),
    # None: today's flow.
    ("Perth to Rhodes, Dec 10", None, None),
    ("3 adults", None, None),
    ("how much is it?", None, None),                                   # asks for the fares: their way (#301)
    ("what's the price for 2 adults?", None, None),                    # the same
    ("$4,200 for business, flexible dates", None, None),               # a price said, nothing asked
    ("I want to save money, the dates can move", None, None),          # a wish, not a question
    ("can you save my search?", None, None),                           # CodeRabbit #314: no price in it
    # A question about a price (Amsterdam, PVD–Madrid, 4 Dec): answered here, never the fields or a channel.
    ("is this a good price?", None, af.QUESTION),
    ("Is $5,800 a good deal for First?", None, af.QUESTION),
    ("does that include taxes?", None, af.QUESTION),
    ("is that per person or the total?", None, af.QUESTION),
    ("how much would I save compared to the airline?", None, af.QUESTION),
    ("what are the savings vs booking direct?", None, af.QUESTION),
    ("would I save money if I book with you?", None, af.QUESTION),
    ("why is it cheaper than Google Flights?", None, af.QUESTION),
    ("¿es un buen precio?", None, af.QUESTION),
    ("is this a good price", None, af.QUESTION),                       # #4126, without the question mark
    ("hey skye why are the prices so high?", None, af.QUESTION),       # #4217 (Amsterdam), its words softened
    ("I prefer United airline", None, None),                           # a wish, not a question
    ("Non-stop please", None, None),
    ("no", "Is this a round trip?", None),                             # a trip answer, not a refusal
    ("yes", "Is this a round trip?", None),
    ("AI", "Which airline do you prefer?", None),                      # Air India, not "are you an AI"
    ("2026-12-10", None, None),                                        # a date is no number
])
def test_one_message(text, before, turn):
    assert af.turn_of(text, before) == turn


@pytest.mark.parametrize("text, about", [
    ("can you save my search?", False), ("will you save my details?", False),     # CodeRabbit #314
    ("how much would I save?", True), ("do I save on the fare?", True), ("any savings?", True),
])
def test_save_is_about_a_price_only_with_money_in_it(text, about):
    assert af.asks_about_price(text) is about


def test_the_message_is_read_once_when_the_history_ends_with_it():
    """The orchestrator saves the message before it reads the history: the turn is this message's, and the refusal
    it is does not count twice (nor does an older one count as this one)."""
    assert af.for_this_reply(_NO_EMAIL, "no email") == (af.REFUSAL, True)
    assert af.for_this_reply(_NO_EMAIL) == (af.REFUSAL, True)
    assert af.for_this_reply(_NO_EMAIL + [_ANSWERED_AI], "3 of us") == (None, True)        # the refusal stands
    assert af.for_this_reply(_NO_EMAIL + [_ANSWERED_AI, _user("ok, send me the options")]) == (af.CONSENT, False)


def test_the_system_note_after_the_message_is_not_read():
    raw = "ai\n\n(SYSTEM: the booking summary is awaiting the client's explicit confirmation.)"
    assert af.turn_of(raw) == af.QUESTION and af.asks_if_ai(raw)


# ── The chat, reply by reply: what the prompt lets the reply ask ───────────────

@pytest.mark.parametrize("history", [_AI, _COMPARE], ids=["ai", "compare"])
def test_a_question_is_answered_and_the_contact_waits(history):
    dynamic = _dynamic(history)
    assert "Ask next: the email" not in dynamic
    assert "Contact still missing: email, phone number (not asked for in this reply)" in dynamic
    assert "This message: a question for you" in dynamic
    assert "Still needed, after this reply: name" in dynamic


def test_the_refusal_is_said_fine_and_no_other_channel_is_asked():
    dynamic = _dynamic(_NO_EMAIL, lead=_NO_EMAIL_LEAD)
    assert "This message: they turned a channel down." in dynamic
    assert "Contact still missing: phone number (not asked for in this reply)" in dynamic
    assert "Ask next" not in dynamic
    assert "Contact wishes: no email" in dynamic


def test_the_refusal_stands_until_they_ask_for_the_fares():
    later = _dynamic(_NO_EMAIL + [_ANSWERED_AI, _user("ok")], lead=_NO_EMAIL_LEAD)
    assert "Contact: they turned a channel down and have chosen none since." in later
    assert "Contact still missing: phone number" in later
    asked = _dynamic(_NO_EMAIL + [_ANSWERED_AI, _user("ok, send me the options")], lead=_NO_EMAIL_LEAD)
    assert "Still needed: name, phone number" in asked
    assert "Contact still missing" not in asked and "This message" not in asked and "Contact:" not in asked


def test_the_lead_keeps_the_refusal_once_its_words_left_the_history():
    dynamic = _dynamic([_ANSWERED_AI, _user("ok")], lead=_NO_EMAIL_LEAD)
    assert "Contact: they turned a channel down and have chosen none since." in dynamic


def test_control_the_route_alone_still_brings_the_email_ask():
    """Rule 5: a message that is no question and no refusal keeps today's ask, in the same reply."""
    dynamic = _dynamic([_CARD, _user("Perth to Rhodes")])
    assert "Ask next: the email — in THIS reply" in dynamic
    assert "Still needed: email, name, phone number" in dynamic
    assert "This message" not in dynamic and "Contact still missing" not in dynamic


def test_another_channel_chosen_is_the_one_asked():
    lead = _lead(intent_signals={"contact_channel": "text, no email"})
    dynamic = _dynamic(_COMPARE + [_ASKED_EMAIL, _user("no email, text me the options")], lead=lead)
    assert "Still needed: name, phone number" in dynamic
    assert "Contact wishes: text, no email" in dynamic
    assert "Contact still missing" not in dynamic and "This message" not in dynamic


def test_the_typed_yes_to_the_email_still_gets_the_email_ask():
    """The tap on "Yes, email me the fares" is answered by card_buttons (unchanged); typed, it is consent."""
    lead = {"destination_code": "RHO", "intent_signals": {"contact_channel": "email"}, "score": 10}
    dynamic = _dynamic([_CARD, _user("Yes, email me the fares")], lead=lead)
    assert "Ask next: the email — they asked for the fares by email" in dynamic


def test_no_calls_alone_holds_only_the_reply_to_it():
    """"No calls" keeps a text open (#255): the reply to it asks nothing, the next one may ask for a number."""
    lead = _lead(intent_signals={"contact_channel": "no calls"})
    asked = [_CARD, _user("Perth to Rhodes"), {"role": "ai", "content": "Would a text or a quick call suit you better?"}]
    now = _dynamic(asked + [_user("no calls")], lead=lead, visitor=VisitorInfo(name="Ana", email="ana@example.com"))
    assert "This message: they turned a channel down." in now and "Contact still missing: phone number" in now
    later = _dynamic(asked + [_user("no calls"), _ANSWERED_AI, _user("ok")], lead=lead,
                     visitor=VisitorInfo(name="Ana", email="ana@example.com"))
    assert "Still needed: phone number" in later and "Contact:" not in later


# ── The rules the model reads ─────────────────────────────────────────────────

@pytest.mark.parametrize("phrase", [
    "ANSWER THE VISITOR'S QUESTION FIRST",
    "\"Yes, I'm Skye, the AI travel agent at Buy Business Class.\"",
    "\"Of course. We can compare them here. Which two options are you looking at?\"",
    "That reply asks for no contact.",
    "one no is enough",
    "ask for no other channel until",
])
def test_the_rules_say_it(phrase):
    assert phrase in _static()


@pytest.mark.parametrize("gone", [
    "I'm an AI Travel Agent. For a human consultant, call",       # the AI answer that offered the phone
    "A second no is final",
    "email works. Where should your consultant send the options?",  # an email asked right after a phone refusal
    "capture their contact information (email + phone number)",
])
def test_the_old_rules_are_gone(gone):
    assert gone not in _static()


# ── Without the model: the templates follow the same rule ─────────────────────

def _served(history, lead=None, visitor=None):
    """Which templates the generator looked up, and what it said, with the day's budget spent."""
    from app.pipeline import generator

    raw = history[-1]["content"]
    with patch.object(generator, "get_template", wraps=generator.get_template) as tpl:
        out = generator.generate_response(
            intent=Intent.GENERAL_QUESTION, entities={"_raw_message": raw}, kb_results=[],
            visitor=visitor or VisitorInfo(name="Ana"), lead=lead if lead is not None else _lead(), history=history,
            tunnel="sales", budget_remaining=0,
        )
    return [c.args[0] for c in tpl.call_args_list], out.text


_CHANNEL_ASKS = {"ask_email", "ask_phone"}


@pytest.mark.parametrize("history, lead, key", [
    (_AI, None, "ai_question"),
    (_COMPARE, None, "question_in_chat"),
    (_NO_EMAIL, _NO_EMAIL_LEAD, "answer_in_chat"),
    (_NO_EMAIL + [_ANSWERED_AI, _user("ok")], _NO_EMAIL_LEAD, "answer_in_chat"),      # the refusal stands
], ids=["ai", "compare", "no email", "after the refusal"])
def test_the_fallback_answers_in_the_chat(history, lead, key):
    keys, text = _served(history, lead)
    assert keys[-1] == key and not _CHANNEL_ASKS & set(keys)
    assert "email" not in text.lower() and "number" not in text.lower()


def test_the_fallback_to_the_ai_question_says_so():
    _keys, text = _served(_AI)
    assert text.startswith("Yes, I'm Skye")


_GOOD_PRICE = [_CARD, _user("I saw $5,800 per person, is this a good price?")]


@pytest.mark.parametrize("intent", [Intent.GENERAL_QUESTION, Intent.PRICE_INQUIRY])
def test_the_fallback_to_a_question_about_a_price_answers_it(intent):
    """With the model unavailable, "is this a good price?" got price_inquiry (the cities and the dates) or a channel:
    the fixed reply now says Skye sees no fares, judges none, and asks only for the price they saw."""
    from app.pipeline import generator

    with patch.object(generator, "get_template", wraps=generator.get_template) as tpl:
        out = generator.generate_response(
            intent=intent, entities={"_raw_message": _GOOD_PRICE[-1]["content"]}, kb_results=[],
            visitor=VisitorInfo(name="Ana"), lead=_lead(), history=_GOOD_PRICE, tunnel="sales", budget_remaining=0,
        )
    keys = [c.args[0] for c in tpl.call_args_list]
    # They said the price they saw: the reply does not ask it back (CodeRabbit #314).
    assert keys[-1] == "price_question_seen" and "price_inquiry" not in keys and not _CHANNEL_ASKS & set(keys)
    assert "won't guess or judge the price you saw" in out.text and "?" not in out.text
    assert "email" not in out.text.lower() and "travel dates" not in out.text.lower()


def _served_price(history, visitor=None, lead=None, intent=Intent.GENERAL_QUESTION):
    from app.pipeline import generator

    with patch.object(generator, "get_template", wraps=generator.get_template) as tpl:
        out = generator.generate_response(
            intent=intent, entities={"_raw_message": history[-1]["content"]}, kb_results=[],
            visitor=visitor or VisitorInfo(name="Ana"), lead=_lead() if lead is None else lead, history=history,
            tunnel="sales", budget_remaining=0,
        )
    return [c.args[0] for c in tpl.call_args_list], out.text


def test_without_a_price_said_the_fallback_asks_which_one_they_saw():
    keys, text = _served_price([_CARD, _user("is this a good price?")])
    assert keys[-1] == "price_question" and text.rstrip().endswith("what was it?")


def test_a_push_after_the_price_was_said_does_not_ask_it_again():
    history = [_CARD, _user("I saw $5,800 per person, is this a good price?"), _PRICE_ANSWER, _user("are u sure")]
    keys, _text = _served_price(history)
    assert keys[-1] == "price_question_seen"


def test_the_price_said_counts_the_clients_messages_not_the_replies_between():
    """CodeRabbit #314: the look-back counts the client's own messages; Skye's replies between them do not push the
    price out of it."""
    history = [_CARD, _user("I saw $5,800 per person")]
    for _ in range(6):
        history += [_PRICE_ANSWER, _user("ok")]
    history += [_PRICE_ANSWER, _user("is this a good price?")]
    assert af.price_said(history)
    # A weight in pounds is no price (CodeRabbit #314); pounds alone as money still are.
    assert not af.price_said([_CARD, _user("My checked bag weighs 50 pounds"), _PRICE_ANSWER,
                              _user("does that include taxes?")])
    assert af.price_said([_CARD, _user("I saw 900 pounds on BA, does that include taxes?")])
    # The control: no amount anywhere.
    assert not af.price_said([_CARD, _user("I saw a price on Google"), _PRICE_ANSWER, _user("is this a good price?")])


def test_with_both_channels_on_file_a_price_question_is_still_answered():
    """CodeRabbit #314: with the email and the phone on file the answer-first guard was skipped, and smart routing
    asked for the dates of a route without them."""
    visitor = VisitorInfo(name="Ana", email="ana@example.com", phone="+12105550100")
    lead = _lead(departure_date=None, return_date=None, visitor_email="ana@example.com", visitor_phone="+12105550100")
    keys, text = _served_price([_CARD, _user("is this a good price?")], visitor=visitor, lead=lead)
    assert keys[-1] == "price_question" and "confirm_route" not in keys and "ask_dates" not in keys
    # The control: with both on file, a question that is not about a price keeps today's flow.
    keys, _text = _served_price([_CARD, _user("which airlines fly there?")], visitor=visitor, lead=lead)
    assert "question_in_chat" not in keys and "price_question" not in keys


def test_control_a_request_for_the_fares_keeps_the_price_inquiry_template():
    from app.pipeline import generator

    history = [_CARD, _user("how much is it?")]
    with patch.object(generator, "get_template", wraps=generator.get_template) as tpl:
        generator.generate_response(
            intent=Intent.PRICE_INQUIRY, entities={"_raw_message": "how much is it?"}, kb_results=[],
            visitor=VisitorInfo(name="Ana"), lead=_lead(), history=history, tunnel="sales", budget_remaining=0,
        )
    keys = [c.args[0] for c in tpl.call_args_list]
    assert "price_inquiry" in keys and "price_question" not in keys


def test_the_prompt_says_skye_judges_no_price_and_stays_on_it():
    dynamic = _dynamic(_GOOD_PRICE)
    assert "This message: a question for you" in dynamic
    assert "never call a fare good or bad, never name a saving" in dynamic
    assert "do not go back to the trip's missing details in this reply" in dynamic
    assert "Ask next: the email" not in dynamic
    # The control: a question about the airlines gets the question's line, not the price's.
    other = _dynamic(_COMPARE)
    assert "This message: a question for you" in other and "never name a saving" not in other


_PRICE_ANSWER = {"role": "ai", "content": "I can't see or quote fares here, so I can't call a number good or not. "
                                          "Your consultant checks live private fares for your exact dates."}
_ASKED_PRICE = [_CARD, _user("is this a good price"), _PRICE_ANSWER]


@pytest.mark.parametrize("push", ["are u sure", "that not whaat im asking buddy", "That's not what I'm asking",
                                  "but is it good or not?", "really?", "why?", "but why", "so is it worth it?",
                                  "why is that?", "are you sure about that?", "what do you mean?", "how so?"])
def test_a_push_on_a_question_about_a_price_keeps_it_open(push):
    """#4126 (2 Dec): after the answer to "is this a good price", "are u sure" got a word about Trustpilot and the
    email ask, and "that not whaat im asking buddy" a call promised and the dates asked again."""
    history = _ASKED_PRICE + [_user(push)]
    assert af.for_this_reply(history) == (af.QUESTION, True)
    assert af.on_price(history)
    dynamic = _dynamic(history)
    assert "answer that question itself, never a reassurance about us" in dynamic
    assert "Ask next: the email" not in dynamic


def test_the_question_stays_open_through_a_chain_of_pushes():
    """#4126: "is this a good price" → "are u sure" → "that not whaat im asking buddy": the third is still about the
    price (the suite's scenario found the chain broken at the second push)."""
    history = _ASKED_PRICE + [_user("are u sure"), _PRICE_ANSWER, _user("that not whaat im asking buddy")]
    assert af.for_this_reply(history) == (af.QUESTION, True) and af.on_price(history)
    # The control: a trip answer in between closes it.
    closed = _ASKED_PRICE + [_user("Dec 6 to Dec 8"), _PRICE_ANSWER, _user("that's not what I'm asking")]
    assert not af.on_price(closed)


def test_a_greeting_with_a_question_in_it_gets_the_answer_not_the_welcome():
    """#4217 (4 Dec): "hey skye why are the prices so high?" was read as a greeting; without the model it got
    "Where are you flying from and to?"."""
    from app.pipeline import generator

    history = [{"role": "ai", "content": "Hi, I'm Skye. Want an agent to send you today's fares to Amsterdam?"},
               _user("hey skye why are the prices so high?")]
    with patch.object(generator, "get_template", wraps=generator.get_template) as tpl:
        out = generator.generate_response(
            intent=Intent.GREETING, entities={"_raw_message": history[-1]["content"]}, kb_results=[],
            visitor=VisitorInfo(), lead={}, history=history, tunnel="sales", budget_remaining=0,
        )
    keys = [c.args[0] for c in tpl.call_args_list]
    assert "welcome" not in keys and keys[-1] == "price_question", keys
    assert "flying from" not in out.text


def test_control_a_plain_hello_still_gets_the_welcome():
    from app.pipeline import generator

    with patch.object(generator, "get_template", wraps=generator.get_template) as tpl:
        generator.generate_response(
            intent=Intent.GREETING, entities={"_raw_message": "hello"}, kb_results=[], visitor=VisitorInfo(),
            lead={}, history=[_user("hello")], tunnel="sales", budget_remaining=0,
        )
    assert "welcome" in [c.args[0] for c in tpl.call_args_list]


@pytest.mark.parametrize("history", [
    _ASKED_PRICE + [_user("Dec 6 to Dec 8, 3 adults and a child")],           # a trip answer after it
    [_CARD, _user("which airlines fly there?"), _ANSWERED_AI, _user("are you sure")],   # a push on another topic
    [_CARD, _user("Perth to Rhodes"), _ANSWERED_AI, _user("really?")],                  # nothing asked about a price
    _ASKED_PRICE + [_user("Why do I need a visa?")],                     # CodeRabbit #314: a new question
    _ASKED_PRICE + [_user("but how do I get to the airport?")],
    _ASKED_PRICE + [_user("really, I want to fly to Madrid on Dec 10")],       # CodeRabbit #314: a new message
    _ASKED_PRICE + [_user("really, 12/10/2027")],                              # a date after it, in digits
    _ASKED_PRICE + [_user("so 2 adults")],
], ids=["trip answer", "other topic", "no price asked", "why visa", "but how airport", "really then a trip",
        "really then a date", "so then a count"])
def test_control_no_price_thread_without_a_price_question_just_before(history):
    assert not af.on_price(history)
    assert "answer that question itself" not in _dynamic(history)


@pytest.mark.parametrize("language, words", [("es", "no voy a adivinar"), ("fr", "ni deviner ni juger"),
                                             ("pt", "não vou adivinhar")])
def test_the_price_fallback_speaks_the_clients_language(language, words):
    from app.ai.templates import get_template
    from app.pipeline.language import current_lang

    token = current_lang.set(language)
    try:
        assert words in get_template("price_question", "sales", VisitorInfo(name="Ana"))
    finally:
        current_lang.reset(token)


@pytest.mark.parametrize("history, lead", [
    (_COMPARE + [_ASKED_EMAIL, _user("no email, text me the options")],
     _lead(intent_signals={"contact_channel": "text, no email"})),           # another channel, chosen
    ([_CARD, _user("Perth to Rhodes")], None),                                # the control: today's ask
], ids=["text chosen", "control"])
def test_control_the_fallback_still_asks_for_a_channel(history, lead):
    keys, _text = _served(history, lead)
    assert _CHANNEL_ASKS & set(keys)


@pytest.mark.parametrize("message, key", [
    ("ai", "ai_question"),                       # answered, not asked whether they contacted us before
    ("hello there", "ask_previous_contact"),     # the control: today's first follow-up
])
def test_the_first_message_after_the_welcome(message, key):
    """CodeRabbit #301: with the budget spent, "ai" right after the welcome got the previous-contact question."""
    welcome = {"role": "ai", "content": "Welcome! Where are you flying from and to?"}
    keys, _text = _served([welcome, _user(message)], lead={})
    assert keys[-1] == key


def test_with_the_contact_on_file_nothing_is_held():
    keys, _text = _served(_AI, visitor=VisitorInfo(name="Ana", email="ana@example.com", phone="+13125550100"))
    assert "ai_question" not in keys


# ── The slot policy's question ────────────────────────────────────────────────

@pytest.mark.parametrize("turn, appended", [(af.QUESTION, False), (af.REFUSAL, False), (None, True)])
def test_no_trip_question_over_an_answer(turn, appended):
    from app.pipeline import generator

    lead = _lead(passengers=None)
    with patch("app.flags.flag", side_effect=lambda name, default=None: True if name == "SLOT_POLICY_ENABLED" else default):
        text = generator._apply_slot_question("Happy to compare them here.", lead, "sales", turn)
    assert (text != "Happy to compare them here.") is appended


# ── As they leave: the before-you-go ──────────────────────────────────────────

async def _before_you_go(recent, lead):
    from app.pipeline import card_buttons

    conv = {"id": "c-1", "status": "active", "mode": "ai", "visitor_email": None, "visitor_phone": None,
            "metadata": {"site": "bbc"}}
    counts = {"user": 2, "agent": 0}
    claim = AsyncMock(return_value=True)
    saved = AsyncMock(side_effect=_row)
    with patch("app.db.supabase.get_conversation_simple", new=AsyncMock(return_value=conv)), \
            patch("app.db.supabase.count_messages", new=AsyncMock(side_effect=lambda cid, role=None: counts.get(role, 0))), \
            patch("app.db.supabase.get_recent_messages", new=AsyncMock(return_value=recent)), \
            patch("app.services.lead_service.get_or_create_lead", new=AsyncMock(return_value=lead)), \
            patch.object(card_buttons, "_claim", new=claim), patch.object(card_buttons, "_save", new=saved):
        out = await card_buttons.before_you_go("c-1", "hidden")
    return out, claim


@pytest.mark.asyncio
@pytest.mark.parametrize("recent, lead", [
    (_NO_EMAIL, _NO_EMAIL_LEAD),                                   # the chat, as the client left
    ([_ANSWERED_AI, _user("ok")], _NO_EMAIL_LEAD),                 # the refusal only on the lead
], ids=["just said", "on the lead"])
async def test_no_channel_offered_as_they_leave_after_a_refusal(recent, lead):
    out, claim = await _before_you_go(recent, lead)
    assert out == {"show": False, "why": "refused_channel"}
    claim.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("recent, lead", [
    (_COMPARE, _lead()),                                            # a question, no refusal: offered as before
    (_NO_EMAIL + [_ANSWERED_AI, _user("ok, send me the options")], _NO_EMAIL_LEAD),   # the fares asked for since
], ids=["question", "fares asked for"])
async def test_control_the_before_you_go_still_goes(recent, lead):
    out, claim = await _before_you_go(recent, lead)
    assert out["show"] is True
    claim.assert_awaited_once()


async def _goodbye(history):
    from app.pipeline import card_buttons

    claim = AsyncMock(return_value=True)
    saved = AsyncMock(side_effect=_row)
    with patch.object(card_buttons, "_claim", new=claim), patch.object(card_buttons, "_save", new=saved):
        out = await card_buttons.goodbye_without_contact("c-1", {}, VisitorInfo(), _lead(), None, history=history)
    return out, claim


@pytest.mark.asyncio
async def test_the_goodbye_after_a_no_to_the_email_asks_nothing():
    """The goodbye says the before-you-go words once; a "no" to the email question (no wish on the lead) counts."""
    out, claim = await _goodbye([_ASKED_EMAIL, _user("no thanks"), _ANSWERED_AI, _user("bye")])
    assert out.message == "Thanks for stopping by. Whenever you'd like the fares, just write here."
    assert not out.buttons
    claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_control_the_goodbye_after_questions_still_asks_where_to_write():
    out, claim = await _goodbye(_COMPARE + [_ANSWERED_AI, _user("bye")])
    assert [b["kind"] for b in out.buttons] == ["sms", "email"]
    claim.assert_awaited_once()


# ── Patterns that read what the client typed ──────────────────────────────────

_RUN = " " * 1990


@pytest.mark.parametrize("text", [
    "are you" + _RUN + "x", "is this" + _RUN + "x", "don't" + _RUN + "x", "rather not" + _RUN + "give x",
    "yes" + _RUN + "x", "no" + _RUN + "x", "which one" + _RUN + "x", "a" * 1990 + "@", "a" + _RUN + "i",
    "send" + _RUN + "x", "have the" + _RUN + "x", "1 " * 1000, "ai" * 1000, "no email " * 220,
])
def test_a_long_message_is_read_in_one_pass(text):
    started = time.perf_counter()
    for _ in range(5):
        af.turn_of(text, _ASKED_EMAIL["content"])
        af.refusal_stands([_ASKED_EMAIL, _user(text)], "no email")
    assert time.perf_counter() - started < 1.0
