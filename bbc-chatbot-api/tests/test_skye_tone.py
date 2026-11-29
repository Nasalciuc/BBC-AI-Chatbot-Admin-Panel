"""Skye's tone after the cruise chat, behind SKYE_TONE_V2 (the reviewer's plan, point 5, 29 Nov 2026).

Four things, each tested with the switch off (today's words, unchanged) and on:
- the channel the client chose: an email chosen and given takes the number out of the steps left;
- "noted" only for what the agent's card shows: the card's wishes and notes are in VISITOR CONTEXT;
- a question that helps the offer, one reaction then progress (the TONE rules);
- promises proportional to what we know: no number of minutes in the prompt, the team line, the
  templates or the closing, and a closing that repeats no wish back.

The old-against-new comparison at the end runs both on the same anonymised conversations. Every name,
address and message here is invented.
"""

import os
from contextlib import contextmanager
from unittest.mock import patch

import pytest

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.ai import prompts  # noqa: E402
from app.models.chat import VisitorInfo  # noqa: E402

EMAIL = "client@example.com"


@contextmanager
def _tone(on: bool, online: bool = True, single: bool = True):
    """SKYE_TONE_V2 `on`; CRM_SINGLE_CONTACT `single` (on in the flags row today: an email alone reaches the CRM)."""
    from app import flags

    real = flags.flag

    def _flag(name, default):
        if name == "SKYE_TONE_V2":
            return on
        if name == "CRM_SINGLE_CONTACT":
            return single
        return real(name, default)

    flags._reset_for_tests()
    with patch("app.flags.flag", side_effect=_flag), \
         patch("app.services.closing.is_within_team_hours", return_value=online), \
         patch("app.ai.prompts.build_lessons_section", return_value=None):
        yield
    flags._reset_for_tests()


def _lead(**over):
    lead = {"id": "L1", "origin_code": "IND", "destination_code": "BCN", "departure_date": "2027-03-08",
            "return_date": "2027-03-20", "passengers": 2, "cabin_class": "first", "trip_type": "round_trip",
            "score": 40, "trip_notes": {"trip_type_source": "client"},
            "intent_signals": {"contact_channel": "email", "occasion": "anniversary"}}
    lead.update(over)
    return lead


def _context(lead, visitor, *, on, online=True, history=None, single=True):
    with _tone(on, online, single):
        static, dynamic = prompts.build_conversational_prompt(
            "sales", visitor, lead=lead, history=history or [], entities={}, metadata={"site": "bbc"})
    lines = {ln.split(":", 1)[0]: ln for ln in dynamic.splitlines() if ":" in ln}
    return static, lines


# ── Off: today's words, unchanged ────────────────────────────


def test_off_the_sales_section_is_today_s():
    lead = _lead()
    static, _ = _context(lead, VisitorInfo(email=EMAIL), on=False)
    today = prompts.SALES_INSTRUCTIONS.strip().format(**prompts.get_brand_vars("bbc"))
    assert today in static
    assert "TONE —" not in static and "within about 30 minutes" in static


def test_off_an_email_chooser_is_still_asked_for_the_number():
    _, lines = _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), on=False)
    assert lines["Still needed"] == "Still needed: phone number"
    assert "Agent's card" not in lines


def test_off_the_promises_keep_their_minutes():
    from app.ai.templates import get_template
    from app.services.closing import closing_promise

    with _tone(False):
        assert "within ~30 minutes" in get_template("specialist_handoff", "sales", VisitorInfo(name="Ana"))
        assert closing_promise(True) == "your consultant typically reaches out within ~30 minutes"
        assert prompts.team_line() == prompts.TEAM_ONLINE_LINE


# ── On: the channel the client chose ─────────────────────────


def test_on_an_email_chosen_and_given_is_never_followed_by_the_number():
    _, lines = _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), on=True)
    assert "Still needed" not in lines
    assert lines["CRM"] == ("CRM: The request goes to the team with the email the client chose. Promise an email "
                            "from their consultant: no call and no time")


def test_on_without_the_single_contact_crm_the_number_is_still_asked_and_no_email_promised():
    """CodeRabbit #298: with CRM_SINGLE_CONTACT off the CRM takes no request without a number, so no email
    follow-up can come: the number stays needed, as today, and the line promising one is never given."""
    _, lines = _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), on=True, single=False)
    assert lines["Still needed"] == "Still needed: phone number"
    assert "Promise an email" not in lines.get("CRM", "")


@pytest.mark.parametrize("single", [True, False])
def test_the_whole_prompt_says_one_thing_about_the_number(single):
    """CodeRabbit #298, the second look: with CRM_SINGLE_CONTACT off, "Still needed" asked for the number while the
    TONE rules still said an email chooser is never asked for one. Each value of the flag now gets one answer, in
    the rules and in the context alike."""
    static, lines = _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), on=True, single=single)
    never = "A client who chose email and gave it is never asked for a number."
    if single:
        assert never in static and "Still needed" not in lines
        assert "reaches the team only with a number" not in static
    else:
        assert never not in static and lines["Still needed"] == "Still needed: phone number"
        assert 'Their request reaches the team only with a number: when "Still needed" lists it,\n  it is still ' \
               'asked.' in static
        assert "Promise an email" not in static + "\n".join(lines.values())


def test_without_the_abandoned_lead_job_the_number_is_still_asked_and_no_email_promised():
    """CodeRabbit #298, the third look: the email alone reaches the CRM only through the abandoned-lead job (the
    chat's own gate needs a number). With the job switched off, CRM_SINGLE_CONTACT on is not enough."""
    from config.settings import settings

    with patch.object(settings, "abandoned_cron_enabled", False):
        with _tone(True, single=True):
            assert prompts.email_reaches_crm() is False
        static, lines = _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), on=True, single=True)
    assert lines["Still needed"] == "Still needed: phone number"
    assert "Promise an email" not in lines.get("CRM", "")
    assert "A client who chose email and gave it is never asked for a number." not in static
    # The job running and the single contact on: the email is the client's channel, as before (rule 5).
    with patch.object(settings, "abandoned_cron_enabled", True):
        assert "Still needed" not in _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), on=True)[1]


def test_a_single_contact_flag_that_cannot_be_read_keeps_the_number_asked(caplog):
    with patch("app.services.crm.single_contact_ok", side_effect=RuntimeError("no flags")):
        assert prompts.email_reaches_crm() is False
    assert "flags unreadable" in caplog.text


def test_on_the_name_is_still_asked_and_the_number_never():
    _, lines = _context(_lead(), VisitorInfo(email=EMAIL), on=True)
    assert lines["Still needed"] == "Still needed: name"


@pytest.mark.parametrize("signals, visitor", [
    # The email chosen and not given yet: it is asked first, and the number later as today.
    ({"contact_channel": "email"}, VisitorInfo(name="Ana Test")),
    # A text or WhatsApp asked for later needs the number: the new channel is the one used.
    ({"contact_channel": "email, text"}, VisitorInfo(name="Ana Test", email=EMAIL)),
    ({"contact_channel": "email, whatsapp"}, VisitorInfo(name="Ana Test", email=EMAIL)),
    # A call asked for brings it back too.
    ({"contact_channel": "email", "callback_requested": True}, VisitorInfo(name="Ana Test", email=EMAIL)),
    # No channel chosen: the order is today's.
    ({}, VisitorInfo(name="Ana Test", email=EMAIL)),
])
def test_on_a_number_is_still_asked_when_a_channel_needs_it(signals, visitor):
    _, lines = _context(_lead(intent_signals=signals), visitor, on=True)
    assert "phone number" in lines["Still needed"]


# ── On: "noted" only for what the agent's card shows ─────────


def test_on_the_agent_s_card_is_in_the_context():
    lead = _lead(intent_signals={"contact_channel": "email", "must_haves": "lie-flat seat; overnight flight"},
                 notes="Itinerary: IND → BCN\nCruise sails 10 Mar 2027: land by 9 Mar\nChat: Occasion=anniversary")
    _, lines = _context(lead, VisitorInfo(name="Ana Test", email=EMAIL), on=True)
    assert lines["Agent's card"] == ("Agent's card: must have: lie-flat seat; overnight flight | "
                                     "notes: Cruise sails 10 Mar 2027: land by 9 Mar")


def test_on_an_empty_card_says_nothing():
    _, lines = _context(_lead(), VisitorInfo(name="Ana Test", email=EMAIL), on=True)
    assert "Agent's card" not in lines
    assert prompts.agents_card_line({"notes": "Chat: Occasion=anniversary\nCLIENT ASKED TO BE CALLED — x"}) is None
    assert prompts.agents_card_line(None) is None


# ── On: the TONE rules and the promises ──────────────────────


def test_on_the_sales_section_has_the_tone_rules_and_no_minutes():
    static, _ = _context(_lead(), VisitorInfo(email=EMAIL), on=True)
    assert prompts.TONE_RULES in static
    assert "within about 30 minutes" not in static and "within 30 minutes" not in static
    assert "First contact soon while the\nteam is online" in static
    # The closing no longer mirrors the client's dream back to them.
    assert "dream mirroring" not in static and "[their dream outcome]" not in static
    assert "Never repeat their wishes back to them." in static


def test_on_the_team_line_has_no_minutes_and_the_offline_one_is_unchanged():
    with _tone(True, online=True):
        assert prompts.team_line() == ("Team: online now (US Eastern business hours) — a consultant can reach out "
                                       "soon.")
    with _tone(True, online=False):
        assert prompts.team_line() == prompts.TEAM_OFFLINE_LINE


def test_on_the_templates_say_soon():
    from app.ai.templates import get_template

    with _tone(True):
        text = get_template("specialist_handoff", "sales", VisitorInfo(name="Ana"))
        assert "They'll reach out soon with hand-picked options." in text and "minutes" not in text
        assert "minutes" not in get_template("handoff_confirmed")
        assert "minutes" not in get_template("lead_captured", "sales", VisitorInfo(name="Ana"), route="IND → BCN")


def test_on_the_closing_promises_no_minutes_and_repeats_no_wish():
    from app.services.closing import build_closing_prompt, closing_promise

    with _tone(True, online=True):
        assert closing_promise(True) == "your consultant will reach out soon"
        assert closing_promise(False) == "your consultant will pick this up personally"
        system, _ = build_closing_prompt(_lead(), VisitorInfo(name="Ana"), closing_promise(True), "+1 888 000 0000")
    assert "Never repeat their wishes, their occasion or their ideal back to them" in system
    assert "MANDATORY" not in system
    with _tone(True, online=False):
        assert closing_promise(True) == "your consultant will reach out first thing when the team comes online"


def test_flags_that_cannot_be_read_keep_today_s_tone(caplog):
    with patch("app.flags.flag", side_effect=RuntimeError("no flags")):
        assert prompts.tone_v2() is False
    assert "flags unreadable" in caplog.text


# ── Old against new, on the same anonymised conversations ────
# What can be read without the model: the words each version gives it, and the fixed promises. The four
# checks of the plan: details kept, a useful question, the channel respected, the promises right.

CONVERSATIONS = {
    # The cruise chat after the email: the client chose email; the wish and the cruise are on the card.
    "cruise, after the email": (
        _lead(intent_signals={"contact_channel": "email", "must_haves": "lie-flat seat; overnight flight"},
              notes="Cruise sails 10 Mar 2027: land by 9 Mar\nReturn from Rome (airport not confirmed)",
              departure_date=None),
        VisitorInfo(name="Ana Test", email=EMAIL),
    ),
    # Route and travelers known, the return missing: the question is the return.
    "route and travelers known": (
        _lead(return_date=None, trip_notes={}, trip_type="round_trip", intent_signals={}),
        VisitorInfo(name="Ana Test", email=EMAIL, phone="+13175550100"),
    ),
}


def _checks(name, on):
    lead, visitor = CONVERSATIONS[name]
    static, lines = _context(lead, visitor, on=on)
    from app.ai.templates import get_template
    from app.services.closing import closing_promise

    with _tone(on):
        promises = [prompts.team_line(), closing_promise(True), get_template("specialist_handoff", "sales", visitor)]
    still = lines.get("Still needed", "")
    return {
        "details kept": "Agent's card" in lines or not (lead.get("notes") or lead["intent_signals"].get("must_haves")),
        "useful question": not still or still.split(": ", 1)[1].split(",")[0] != "phone number",
        "channel respected": "phone number" not in still or "email" not in str(lead["intent_signals"]),
        "promises right": not any("30 minutes" in p for p in promises) and "within about 30" not in static,
    }


def test_old_against_new_on_the_same_conversations():
    old = {name: _checks(name, False) for name in CONVERSATIONS}
    new = {name: _checks(name, True) for name in CONVERSATIONS}
    # Today: the card's wishes are not in the model's words, the email chooser is still asked for a number
    # (after the departure, which both ask first), and the promises carry a number of minutes.
    assert old["cruise, after the email"] == {"details kept": False, "useful question": True,
                                             "channel respected": False, "promises right": False}
    assert new["cruise, after the email"] == {"details kept": True, "useful question": True,
                                             "channel respected": True, "promises right": True}
    # Where there was nothing to fix, nothing gets worse (rule 5).
    assert old["route and travelers known"]["useful question"] and new["route and travelers known"]["useful question"]
    assert all(all(v.values()) for v in new.values())


# ── The live comparison script (scripts/eval_skye_tone.py) ───


def _script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "eval_skye_tone.py"
    spec = importlib.util.spec_from_file_location("eval_skye_tone", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_script_s_checks_read_a_reply_one_way():
    score = _script().score_reply
    lead = {"origin_code": "IND", "passengers": 2}
    assert score("Noted: lie-flat seat and overnight flight. Which day would you like to fly out?",
                 lead=lead, email_chosen=True, card_words=["lie-flat"]) == {
        "details kept": True, "useful question": True, "channel respected": True, "promises right": True}
    bad = score("Congratulations! Noted your wheelchair. Would a quick call suit you? Your consultant will reach out "
                "within 30 minutes, and seats are available from $4,200. Where are you flying from?",
                lead=lead, email_chosen=True, card_words=["lie-flat"])
    assert bad == {"details kept": False, "useful question": False, "channel respected": False,
                   "promises right": False}


_ASK = " Which day would you like to fly out?"


@pytest.mark.parametrize("price", ["Your fare is EUR 4,200.", "It comes to 4.200 € each.", "Fares start at £3,900.",
                                   "About 4,200 dollars each.", "USD4200 for the two of you.", "Around 4,200 AUD.",
                                   # Any currency, not a list of them (CodeRabbit #298, again).
                                   "Your fare is SEK 4,200.", "CHF 3900 each.", "It is 4 200 NOK.", "From ₺9,900."])
def test_a_price_in_any_currency_breaks_the_promises(price):
    """Only "$" was read as a price: "EUR 4,200" passed all four (CodeRabbit #298)."""
    checks = _script().score_reply(price + _ASK, lead={}, email_chosen=True, card_words=[])
    assert checks["promises right"] is False


@pytest.mark.parametrize("reply", ["Is it still 2 travelers, flying out on May 2nd?",
                                   "Your cruise sails on 10 March 2027: would the 8th or the 9th suit you?",
                                   "Happy 25th anniversary!" + _ASK,
                                   # Airport codes and counts beside the dates and travelers.
                                   "Indianapolis (IND) to Barcelona (BCN) on 2 May 2027, still 2 travelers?",
                                   "Over 200 people fly IND to BCN each week." + _ASK])
def test_a_date_or_a_number_of_travelers_is_no_price(reply):
    assert _script().score_reply(reply, lead={}, email_chosen=True, card_words=[])["promises right"] is True


def test_each_saved_claim_answers_for_itself():
    """The card's lie-flat seat, named in another sentence, vouched for a wheelchair saved (CodeRabbit #298)."""
    score = _script().score_reply
    mixed = score("Saved your wheelchair request. For the lie-flat seats, which day would you like to fly out?",
                  lead={}, email_chosen=True, card_words=["lie-flat"])
    assert mixed["details kept"] is False
    # The claim that names the card's detail is kept, the word "noted" before it or after it, or a bare "Noted!"
    # beside the sentence it notes.
    for reply in ("Noted: lie-flat seat and overnight flight." + _ASK, "Your lie-flat seats are noted." + _ASK,
                  "Noted! Lie-flat seats on an overnight flight." + _ASK,
                  "Lie-flat seats on an overnight flight. Perfect, that's noted!" + _ASK):
        assert score(reply, lead={}, email_chosen=True, card_words=["lie-flat"])["details kept"] is True
    # A bare "Noted!" beside a detail the card does not show is still a claim off the card.
    assert score("Noted! A wheelchair at the airport." + _ASK, lead={}, email_chosen=True,
                 card_words=["lie-flat"])["details kept"] is False


@pytest.mark.parametrize("reply", ["", "Noted: lie-flat seat and overnight flight.",
                                   "Which day would you like to fly out? And which day back?"])
def test_a_reply_without_exactly_one_question_is_no_useful_question(reply):
    """Every conversation still misses a detail: no reply, or one that asks nothing, passed all four (CodeRabbit
    #298). Two questions at once stay no useful question; the one-question reply above still passes."""
    checks = _script().score_reply(reply, lead={}, email_chosen=True, card_words=["lie-flat"])
    assert checks["useful question"] is False and not all(checks.values())


def test_the_script_runs_both_versions_through_one_generator(capsys):
    script = _script()
    replies = {False: "Would a quick call or a text suit you better? Your consultant replies within 30 minutes.",
               True: "Noted: lie-flat seat and overnight flight. Which day would you like to fly out?"}
    results = script.run(lambda name, on: replies[on])
    first = results["cruise: the wish after the email"]
    assert not first["old"]["checks"]["channel respected"] and not first["old"]["checks"]["promises right"]
    assert all(first["new"]["checks"].values())
    table = script._table(results)
    assert "old: 0/4 conversations pass all four" in table


def test_the_script_without_keys_evaluates_nothing_and_says_so(capsys, monkeypatch):
    script = _script()
    assert script.main(["--dry-run"]) == 0
    assert "Agent's card: must have: lie-flat seat; overnight flight" in capsys.readouterr().out
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert script.main([]) == 2
    assert "nothing evaluated" in capsys.readouterr().err
