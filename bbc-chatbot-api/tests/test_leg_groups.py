"""Who flies out and who flies back, when they are not the same people (app.pipeline.leg_groups, #4002).

The case is KJ's (1 Dec 2026): two adults and a child out, one adult and the child back, then one more adult out.
The route, the dates and the messages below are invented in her chat's shape, typos included ("retunr", "on1 adult",
"1adult i kid"); no client's words or details are used.

The three checks the owner set:
1. a correction of the way back changes only the way back, even when the message starts with the way back's cities;
2. "one more adult for onward" changes only the way out when the count it adds to is clear, and a count said two
   ways gets one question before the summary;
3. the agent gets both legs, and the explicit ask to price a round trip for those who fly both ways with a separate
   one-way for the rest (the contact order is tested in test_contact_order.py).
"""

import copy
import functools
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun import freeze_time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline import leg_groups as lg  # noqa: E402
from app.pipeline.entity_extractor import extract_entities  # noqa: E402

_OUT, _BACK = "2026-12-20", "2027-01-17"
# Melbourne → Chennai, two adults and a child, there and back.
_LEAD = {"id": "lead-1", "conversation_id": "c-1", "origin_code": "MEL", "destination_code": "MAA",
         "departure_date": _OUT, "return_date": _BACK, "trip_type": "round_trip", "passengers": 3,
         "children_count": 1, "infant_count": 0, "cabin_class": "business", "notes": "", "trip_notes": {}}


def _split(out=(2, 1, 0), back=(1, 1, 0), **more) -> dict:
    """The lead once its legs differ, as lead_service keeps it."""
    lead = {**_LEAD, "passengers": max(sum(out), sum(back))}
    lead["children_count"] = (out if sum(out) >= sum(back) else back)[1]
    groups = {"out": dict(zip(("adults", "children", "infants"), out)),
              "back": dict(zip(("adults", "children", "infants"), back)), **more}
    lead["trip_notes"] = {"leg_groups": groups}
    return lead


def _legs(lead: dict, message: str, pending=None):
    reading = lg.read(message, lead, pending=pending)
    return reading, lg.merge(lead, reading)


def _groups(outcome) -> dict:
    return {leg: lg.Group.of(outcome.groups.get(leg)) for leg in ("out", "back")}


@freeze_time("2026-12-01")
class TestTheWayBackAlone:
    """Check 1: a correction of the way back changes only the way back."""

    def test_the_way_back_named_by_its_cities_first(self):
        reading, out = _legs(_LEAD, "return from chennai to melbourne its just 1 adult and 1 kid.")
        assert reading.reversed_route
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(1, 1)}
        assert out.lead_group == lg.Group(2, 1)          # the lead keeps the larger group: everyone who flies out

    def test_the_way_back_s_cities_never_become_the_route(self):
        message = "return from chennai to melbourne its just 1 adult and 1 kid."
        probe = extract_entities(message)
        assert (probe.origin_code, probe.destination_code) == ("MAA", "MEL")   # what the extractor alone reads
        fixed = lg.on(probe, lg.read(message, _LEAD))
        assert (fixed.origin_code, fixed.destination_code, fixed.passengers) == (None, None, None)

    def test_the_way_back_s_date_is_no_departure(self):
        # "Same day there and back?" was the answer to this shape: the return's day read as the departure.
        message = "MAA - mel - 17-01-2027 - 2 adults - 1adult i kid"
        probe = extract_entities(message)
        assert probe.departure_date == _BACK
        reading = lg.read(message, _split())
        fixed = lg.on(probe, reading)
        assert (fixed.departure_date, fixed.return_date) == (None, _BACK)
        assert reading.said["back"].total == 2 and reading.said["back"].adults == 1   # two: one adult, one child
        assert lg.merge(_split(), reading).changed is False                          # what the lead holds already

    def test_a_return_added_to_a_one_way_with_fewer_travellers(self):
        lead = {**_LEAD, "return_date": None, "trip_type": "one_way"}
        reading, out = _legs(lead, "return ticket for 17th jan but for on1 adult and 1 child")
        assert reading.dates == {"back": _BACK}
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(1, 1)}
        assert out.way_back                                  # the trip becomes a round trip

    @pytest.mark.parametrize("message", [
        "retunr 2 passengers",                               # a total: the child stays, the rest are adults
        "the return is for 1 adult and 1 kid only",
        "and the way back just 1 adult with 1 child",
    ])
    def test_other_ways_to_say_it(self, message):
        _, out = _legs(_LEAD, message)
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(1, 1)}

    def test_both_legs_in_one_message_each_after_its_date(self):
        message = f"{_OUT} - 3 passengers, 2 adult - 1 kid - business classs, {_BACK} -  1 adult and i kid"
        probe = extract_entities(message)
        assert probe.passengers == 4                         # the two legs added up, as the summary showed
        _, out = _legs(_LEAD, message)
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(1, 1)}
        assert out.lead_group.total == 3

    def test_both_legs_in_one_message_by_their_words(self):
        message = ("the passengers. there are only three passenger, 2 adult and 1 kid for onward and return just 1 "
                   "adult and 1 kid")
        _, out = _legs(_LEAD, message)
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(1, 1)}

    def test_a_bare_count_after_the_way_back_s_word(self):
        _, out = _legs(_LEAD, "MEL to MAA\n2026-12-20  3 passengers onward its three passenger and retun its just two")
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(1, 1)}

    def test_the_same_travellers_both_ways_ends_the_split(self):
        _, out = _legs(_split(), "3 adults and 1 child both ways")
        assert out.groups == {} and out.lead_group == lg.Group(3, 1)


@freeze_time("2026-12-01")
class TestOneMoreAdultOut:
    """Check 2: "one more adult for onward" changes only the way out when its count is clear."""

    def test_one_more_adult_out_on_a_split(self):
        _, out = _legs(_split(), "and one more ticket for1 more adult for onward")
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(1, 1)}   # the ticket is the adult's
        assert out.lead_group == lg.Group(3, 1)

    def test_one_more_adult_out_when_everyone_flew_both_ways(self):
        _, out = _legs(_LEAD, "one more adult on the outbound please")
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(2, 1)}

    def test_one_more_with_no_count_to_add_it_to_is_asked(self):
        lead = {**_LEAD, "passengers": None, "children_count": None}
        _, out = _legs(lead, "one more adult for onward")
        assert out.groups["unclear"][0]["leg"] == "out" and out.lead_group is None
        assert lg.question({**lead, "trip_notes": {"leg_groups": out.groups}}) == (
            "One check before I confirm: how many adults and children fly MEL → MAA on 2026-12-20?")

    def test_one_more_while_its_leg_is_asked_about_waits_for_the_answer(self):
        lead = _split(out=(3, 1, 0), unclear={"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                              "asked": True})
        _, out = _legs(lead, "one more adult for onward")
        assert out.groups["unclear"][0]["leg"] == "out"
        assert _groups(out)["out"] == lg.Group(3, 1)        # nothing added to a count being asked about


@freeze_time("2026-12-01")
class TestOneQuestionWhenTheCountsDiffer:
    """Check 2: a count said two ways gets one question before the summary, never a guess."""

    def test_adults_only_for_a_leg_with_a_child(self):
        lead = _split(out=(3, 1, 0))
        _, out = _legs(lead, "MEL - > MAA - 3 adults - 2026-12-20 -")
        assert out.groups["unclear"] == [{"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                          "asked": False}]
        assert _groups(out)["out"] == lg.Group(3, 1)        # kept as it was until answered
        asking = {**lead, "trip_notes": {"leg_groups": out.groups}}
        assert lg.question(asking, "en") == (
            "One check before I confirm: how many adults and children fly MEL → MAA on 2026-12-20?")
        assert lg.question(asking, "es") == (
            "Una comprobación antes de confirmar: ¿cuántos adultos y niños vuelan MEL → MAA el 2026-12-20?")

    def test_two_counts_for_one_leg_in_one_message(self):
        _, out = _legs(_split(), "onward 3 passengers, 4 adults")
        assert out.groups["unclear"][0]["leg"] == "out"

    def test_asked_once_only(self):
        lead = _split(out=(3, 1, 0), unclear={"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                              "asked": False})
        marked = lg.asked(lead["trip_notes"])
        assert marked["leg_groups"]["unclear"][0]["asked"] is True
        assert lg.question({**lead, "trip_notes": marked}) is None

    def test_the_answer_names_no_leg_and_goes_to_the_one_asked_about(self):
        lead = _split(out=(3, 1, 0), unclear={"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                              "asked": True})
        assert lg.pending_leg(lead) == "out"
        reading, out = _legs(lead, "3 adults and 1 kid", pending="out")
        assert reading.answer
        assert "unclear" not in out.groups
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(1, 1)}

    def test_an_answer_of_adults_only_means_no_children(self):
        lead = _split(out=(3, 1, 0), unclear={"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                              "asked": True})
        _, out = _legs(lead, "just 3 adults", pending="out")
        assert _groups(out)["out"] == lg.Group(3) and "unclear" not in out.groups

    def test_control_a_count_with_no_leg_and_no_question_waiting(self):
        lead = _split()
        lead["trip_notes"]["leg_groups"]["unclear"] = {"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                                       "asked": False}
        assert lg.pending_leg(lead) is None


@freeze_time("2026-12-01")
class TestTheTripsOwnCount:
    """Rule 5: the messages that tie no count to a leg stay the extractor's, as before."""

    @pytest.mark.parametrize("message", [
        "Hi, I want to fly Melbourne to Chennai on 20 Dec, return on 17 Jan, 2 adults",
        "fly on 20 Dec, return on 17 Jan, 2 adults",
        "2 adults return on 17 Jan",
        "2 adults, return on 17 Jan",
        "We need return tickets for 2 adults",               # British English: the whole trip
        "I need 2 return tickets",
        "Melbourne to Chennai 20 Dec, 2 adults",
        "MEL to MAA on 20 Dec and MAA to MEL on 17 Jan for 2 adults",
        "Departure 2026-12-20, return 2027-01-17, 2 adults",
        "flying out the 20th with 3 adults, coming back the 17th",
        "the 2 adults want aisle seats",
        "return date 17 jan",
        "I will return on Jan 17 with my 2 kids",
        "We are 3 adults. Return tickets please",
        "Round trip for 3 adults",
    ])
    def test_no_leg(self, message):
        assert lg.merge(_LEAD, lg.read(message, _LEAD)) is None

    def test_a_way_back_said_of_with_no_way_out_to_set_it_against(self):
        lead = {**_LEAD, "passengers": None, "children_count": None}
        assert lg.merge(lead, lg.read("return just 1 adult", lead)) is None

    def test_once_the_legs_differ_a_count_with_no_leg_is_the_way_out_s(self):
        _, out = _legs(_split(), "4 passengers")
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(1, 1)}


class TestWhatTheLeadKeeps:
    def test_each_leg_keeps_its_route_and_date(self):
        lead = _split()
        tn = lg.synced(lead["trip_notes"], lead)
        assert tn["leg_groups"]["out"] == {"adults": 2, "children": 1, "infants": 0, "from": "MEL", "to": "MAA",
                                           "date": _OUT}
        assert tn["leg_groups"]["back"] == {"adults": 1, "children": 1, "infants": 0, "from": "MAA", "to": "MEL",
                                            "date": _BACK}
        assert lg.synced(tn, lead) is None                   # nothing changes the second time

    def test_a_new_date_reaches_the_leg(self):
        lead = _split()
        tn = lg.synced(lead["trip_notes"], lead)
        moved = lg.synced(tn, {**lead, "return_date": "2027-01-24"})
        assert moved["leg_groups"]["back"]["date"] == "2027-01-24"

    def test_a_one_way_has_no_way_back(self):
        lead = _split()
        assert "leg_groups" not in lg.synced(lead["trip_notes"], {**lead, "trip_type": "one_way", "return_date": None})

    def test_the_other_notes_stay(self):
        tn = lg.synced({"trip_type_source": "client", "page_trip": {"source": "kayak"}}, _LEAD,
                       {"out": {"adults": 2, "children": 1, "infants": 0},
                        "back": {"adults": 1, "children": 1, "infants": 0}})
        assert tn["trip_type_source"] == "client" and tn["page_trip"] == {"source": "kayak"}


class TestWhatEveryoneReads:
    def test_the_summary_rows(self):
        assert lg.summary_lines(_split()) == [
            "✈ MEL → MAA · 2026-12-20 · 2 adults, 1 child",
            "✈ MAA → MEL · 2027-01-17 · 1 adult, 1 child",
        ]
        assert lg.summary_lines(_split(), "pt")[1] == "✈ MAA → MEL · 2027-01-17 · 1 adulto, 1 criança"

    def test_the_agent_reads_both_legs_and_what_to_price(self):
        """Check 3: a round trip for those who fly both ways, a separate one-way for the rest."""
        assert lg.agent_lines(_split(out=(3, 1, 0))) == [
            "Travellers out: MEL → MAA, 20 Dec 2026: 3 adults, 1 child",
            "Travellers back: MAA → MEL, 17 Jan 2027: 1 adult, 1 child",
            "To quote and compare: a round trip MEL ⇄ MAA for 2 (1 adult, 1 child), and a separate one-way "
            "MEL → MAA for 2 adults; first check who flies both ways and adjust the quote",
        ]

    def test_more_back_than_out(self):
        lines = lg.agent_lines(_split(out=(1, 0, 0), back=(2, 0, 0)))
        assert lines[-1] == ("To quote and compare: a round trip MEL ⇄ MAA for 1 adult, and a separate one-way "
                             "MAA → MEL for 1 adult; first check who flies both ways and adjust the quote")

    def test_a_count_to_check(self):
        lead = _split(out=(3, 1, 0), unclear={"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                              "asked": True})
        assert lg.agent_lines(lead)[-1] == ("Travellers to check: MEL → MAA, 20 Dec 2026: the client said 3 adults; "
                                            "before: 3 adults, 1 child (Skye asked once)")

    def test_the_lines_replace_their_old_selves_before_the_chat_line(self):
        old = "Travellers out: MEL → MAA, 20 Dec 2026: 2 adults, 1 child"
        notes = f"CLIENT ASKED TO BE CALLED — +61400000000\n{old}\nA note from a person\nChat: Type=x"
        lines = lg.agent_lines(_split(out=(3, 1, 0)))
        new = lg.with_agent_lines(notes, lines)
        assert new.splitlines() == ["CLIENT ASKED TO BE CALLED — +61400000000", "A note from a person", *lines,
                                    "Chat: Type=x"]
        assert lg.with_agent_lines(new, lines) is None
        assert lg.with_agent_lines(new, []).splitlines() == [
            "CLIENT ASKED TO BE CALLED — +61400000000", "A note from a person", "Chat: Type=x"]

    def test_a_person_s_quote_note_in_our_words_stays(self):
        # CodeRabbit #305, round 3: any text after "a round trip" was taken for ours.
        mine = "To quote and compare: a round trip with flexible dates"
        assert lg.with_agent_lines(f"{mine}\nChat: Type=x", []) is None
        new = lg.with_agent_lines(f"{mine}\nChat: Type=x", lg.agent_lines(_split()))
        assert new.splitlines()[0] == mine and new.count("To quote and compare:") == 2

    def test_a_person_s_check_note_in_our_words_stays(self):
        # CodeRabbit #305, round 4: any text after "the client said" was taken for ours.
        mine = "Travellers to check: SYD → BLR: the client said she may change dates"
        assert lg.with_agent_lines(f"{mine}\nChat: Type=x", []) is None
        new = lg.with_agent_lines(f"{mine}\nChat: Type=x", lg.agent_lines(_split()))
        assert new.splitlines()[0] == mine
        assert lg.with_agent_lines(new, []).splitlines() == [mine, "Chat: Type=x"]   # ours go, the person's stays

    @pytest.mark.parametrize("unclear", [
        {"leg": "out", "said": "3 adults", "had": "3 adults, 1 child", "asked": True},
        {"leg": "out", "said": "1 more adult, 0 children", "had": ""},
        {"leg": "back", "said": "", "had": "1 adult, 1 child"},                     # "a count"
        [{"leg": "out", "said": "3 travellers, 2 adults, 1 child", "had": "2 adults, 1 child", "asked": True},
         {"leg": "back", "said": "1 adult", "had": "1 adult, 1 child", "asked": True}],
    ])
    def test_control_every_check_line_we_write_is_ours(self, unclear):
        line = lg.agent_lines(_split(out=(3, 1, 0), unclear=unclear))[-1]
        assert line.startswith("Travellers to check: ") and lg._generated(line)
        new = lg.with_agent_lines(f"Prefers an aisle seat\n{line}\nChat: Type=x", [])
        assert new.splitlines() == ["Prefers an aisle seat", "Chat: Type=x"]                 # replaced, not kept

    def test_a_person_s_line_that_starts_like_ours_stays(self):
        # CodeRabbit #305: "Travellers back: …" written by an agent went with the next update.
        mine = "Travellers back: confirm which adults return"
        new = lg.with_agent_lines(f"{mine}\nChat: Type=x", lg.agent_lines(_split()))
        assert mine in new.splitlines()
        assert lg.with_agent_lines(new, []).splitlines() == [mine, "Chat: Type=x"]   # ours go, the person's stays

    def test_control_no_split_no_lines(self):
        assert lg.agent_lines(_LEAD) == [] and lg.summary_lines(_LEAD) == [] and lg.prompt_line(_LEAD) is None

    def test_a_lead_that_is_no_dict(self):
        assert lg.agent_lines([]) == [] and lg.rows(None) == [] and lg.question("x") is None


# ── the summary, the CRM and the prompt ────────────────────────────────────────────────────────────────────────

def test_the_summary_shows_the_two_rows():
    from app.ai.templates import build_summary

    text = build_summary(_split())
    assert "✈ MEL → MAA · 2026-12-20 · 2 adults, 1 child\n✈ MAA → MEL · 2027-01-17 · 1 adult, 1 child\n💺" in text
    assert "👥" not in text and "📅" not in text
    assert text.endswith("Is everything correct? Reply YES to confirm.")


def test_the_summary_in_spanish():
    from app.ai.templates import build_summary
    from app.pipeline.language import current_lang

    token = current_lang.set("es")
    try:
        text = build_summary(_split())
    finally:
        current_lang.reset(token)
    assert "✈ MAA → MEL · 2027-01-17 · 1 adulto, 1 niño" in text and "pasajero" not in text


def test_control_the_summary_of_one_group():
    from app.ai.templates import build_summary

    text = build_summary(_LEAD)
    assert "✈ MEL → MAA\n📅 2026-12-20" in text and "👥 3 passenger(s)" in text


def test_the_crm_gets_the_two_rows_before_the_chat_line():
    from app.models.chat import VisitorInfo
    from app.services.crm import build_crm_payload

    lead = {**_split(), "intent_signals": {"occasion": "family"}}
    payload = build_crm_payload(lead, VisitorInfo(name="Ana", email="ana@example.com"))
    assert payload["chat_context"].startswith(
        "Travellers out: MEL → MAA, 20 Dec 2026: 2 adults, 1 child | Travellers back: MAA → MEL, 17 Jan 2027: "
        "1 adult, 1 child | To quote and compare: ")
    assert "Chat: " in payload["chat_context"]
    assert payload["passengers"] == {"adult": 2, "child": 1, "infant": 0}   # the larger group


def test_control_the_crm_without_a_split():
    from app.models.chat import VisitorInfo
    from app.services.crm import build_crm_payload

    payload = build_crm_payload({**_LEAD, "intent_signals": {}}, VisitorInfo(name="Ana", email="ana@example.com"))
    assert "chat_context" not in payload


def test_the_crm_leads_api_note_has_the_rows_after_the_agent_s_note():
    from app.services.crm_leads_api import build_payload

    conv = {"id": "c-1", "metadata": {}, "lead": _split(), "messages": []}
    note = build_payload(conv, agent_email="agent@example.com", note="Call her after 5pm")["note"]
    assert note.splitlines()[0] == "Call her after 5pm"
    assert note.splitlines()[1] == "Travellers out: MEL → MAA, 20 Dec 2026: 2 adults, 1 child"
    assert "note" not in build_payload({**conv, "lead": _LEAD}, agent_email="agent@example.com")


def test_the_prompt_says_each_leg():
    from app.ai.prompts import build_conversational_prompt
    from app.models.chat import VisitorInfo

    _static, text = build_conversational_prompt(
        "sales", VisitorInfo(email="ana@example.com"), lead=_split(), history=[{"role": "user", "content": "thanks"}],
        entities={"_raw_message": "thanks", "passengers": 3})
    assert "Travellers by leg (on the request for the agent): MEL → MAA 2026-12-20: 2 adults, 1 child; " \
           "MAA → MEL 2027-01-17: 1 adult, 1 child." in text
    assert "Passengers: 3" not in text and "passengers (3)" not in text


# ── the lead write ─────────────────────────────────────────────────────────────────────────────────────────────

def _chain(rows):
    t = MagicMock()
    for name in ("select", "eq", "limit", "update", "insert"):
        getattr(t, name).return_value = t
    t.execute.return_value = MagicMock(data=rows)
    return t


async def _run_now(fn, *args, **kwargs):
    return fn()


def _row_db(held: dict, *, saves: bool = True):
    """A database whose one lead row is `held`: a read gives the row as it is now, a write puts its payload on it.
    `saves=False`: the write answers and the row stays as it was, as when the database drops it."""
    leads = _chain(None)
    leads.execute.side_effect = lambda: MagicMock(data=[copy.deepcopy(held)])

    def _update(payload):
        if saves:
            held.update(copy.deepcopy(payload))
        return leads

    leads.update.side_effect = _update
    client = MagicMock()
    client.table.side_effect = lambda name: {"leads": leads, "conversations": _chain([{}])}[name]
    return client


async def _on_the_row(held: dict, write, *args, saves: bool = True):
    """`write` (lead_service's own) on the lead row `held`, as the pipeline's writes reach it."""
    with patch("app.db.supabase.get_client", return_value=_row_db(held, saves=saves)), \
            patch("app.db.supabase._run_sync", side_effect=_run_now), \
            patch("app.services.lead_service._tell_the_panel", new=AsyncMock()), \
            patch("app.services.lead_service._tell_the_panel_lead", new=AsyncMock()):
        return await write(*args)


async def _write(lead: dict, entities: dict) -> list[dict]:
    from app.services import lead_service

    leads = _chain([dict(lead, score=40)])
    convs = _chain([{}])
    client = MagicMock()
    client.table.side_effect = lambda name: {"leads": leads, "conversations": convs}[name]
    with patch("app.db.supabase.get_client", return_value=client), \
            patch("app.db.supabase._run_sync", side_effect=_run_now), \
            patch("app.services.lead_service._tell_the_panel_lead", new=AsyncMock()):
        assert await lead_service.update_lead_from_entities("c-1", entities) is True
    return [c.args[0] for c in leads.update.call_args_list]


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_the_write_keeps_the_legs_and_the_agent_s_lines():
    groups = {"out": {"adults": 2, "children": 1, "infants": 0}, "back": {"adults": 1, "children": 1, "infants": 0}}
    written = await _write({**_LEAD, "notes": "Chat: Type=x"}, {"_leg_groups": groups, "passengers": 3})
    payload = next(p for p in written if "trip_notes" in p)
    assert payload["trip_notes"]["leg_groups"]["back"] == {"adults": 1, "children": 1, "infants": 0, "from": "MAA",
                                                           "to": "MEL", "date": _BACK}
    assert payload["notes"].splitlines() == [
        "Travellers out: MEL → MAA, 20 Dec 2026: 2 adults, 1 child",
        "Travellers back: MAA → MEL, 17 Jan 2027: 1 adult, 1 child",
        "To quote and compare: a round trip MEL ⇄ MAA for 2 (1 adult, 1 child), and a separate one-way MEL → MAA "
        "for 1 adult; first check who flies both ways and adjust the quote",
        "Chat: Type=x",
    ]


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_a_one_way_takes_the_legs_and_their_lines_away():
    lead = _split()
    lead["notes"] = "\n".join(lg.agent_lines(lead))
    written = await _write(lead, {"trip_type": "one_way", "_clear_return_date": True})
    payload = next(p for p in written if "trip_notes" in p)
    assert "leg_groups" not in payload["trip_notes"]
    assert payload["notes"] == ""


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_control_a_write_with_no_legs_touches_no_trip_notes():
    written = await _write(_LEAD, {"cabin_class": "first"})
    assert all("trip_notes" not in p for p in written)


# ── the pipeline ───────────────────────────────────────────────────────────────────────────────────────────────

_FULL = None


def _visitor():
    from app.models.chat import VisitorInfo

    return VisitorInfo(name="Ana", email="ana@example.com", phone="+61400000000")


async def _turn(lead: dict, message: str, meta: dict, update_lead=None, *, saves: bool = True, visitor=None,
                reads_back: bool = True):
    """One message through the pipeline; (the reply, what the lead writes were given, the lead as the turn left it).

    The lead writes are lead_service's own, on a lead row the later steps read (Step 7.5's summary and question,
    CodeRabbit #305): what the tests read of the lead is what production would have saved (CodeRabbit #305, round 7).
    `saves=False`: the writes never reach it, as when the database drops them. `reads_back=False`: once a write went,
    the lead reads as None, as when the database stops answering."""
    from app.pipeline.generator import GeneratedResponse
    from app.pipeline.orchestrator import _pipeline
    from app.services import lead_service
    from tests.test_corrections_complete import _CID, _patches

    conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": dict(meta)}
    stub = GeneratedResponse(text="Noted.", model_used="sonnet", tool_entities=None)
    update_lead = update_lead or AsyncMock(return_value={"id": lead["id"]})
    held = copy.deepcopy(lead)
    write, mark = lead_service.update_lead_from_entities, lead_service.mark_leg_question_asked
    note = lead_service.note_time_preference

    wrote: list = []

    async def _writes(_cid, entities, **kwargs):
        wrote.append(True)
        return await _on_the_row(held, functools.partial(write, **kwargs), _cid, entities, saves=saves)

    async def _asked(_cid, legs=None):
        return await _on_the_row(held, mark, _cid, legs)

    async def _time(_cid, preference):
        return await _on_the_row(held, note, _cid, preference, saves=saves)

    async def _updates(lead_id, payload):
        # The orchestrator's own lead writes (db.update_lead: the trip type) on the same row, once the given mock says
        # they landed.
        out = await update_lead(lead_id, payload)
        if out and saves:
            held.update(copy.deepcopy(payload))
        return out

    writes = AsyncMock(side_effect=_writes)
    with _patches(conv, dict(lead), update_lead=AsyncMock(side_effect=_updates)), \
            patch("app.pipeline.orchestrator.lead_service.get_or_create_lead",
                  new=AsyncMock(side_effect=lambda _cid: None if wrote and not reads_back else copy.deepcopy(held))), \
            patch("app.pipeline.orchestrator.lead_service.update_lead_from_entities", new=writes), \
            patch("app.pipeline.orchestrator.lead_service.mark_leg_question_asked", new=AsyncMock(side_effect=_asked)), \
            patch("app.pipeline.orchestrator.lead_service.note_time_preference", new=AsyncMock(side_effect=_time)), \
            patch("app.pipeline.orchestrator.generate_response", return_value=stub), \
            patch("app.pipeline.orchestrator._taken_by_agent", new=AsyncMock(return_value=None)), \
            patch("app.pipeline.orchestrator._fire_and_forget", side_effect=lambda coro: coro.close()):
        resp = await _pipeline(_CID, message, "sales", visitor or _visitor(), None,
                               _persist_state={"ai_persisted": False})
    return resp, [c.args[1] for c in writes.await_args_list], held


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_way_back_correction_while_the_summary_waits():
    resp, written, _ = await _turn(_LEAD, "return from chennai to melbourne its just 1 adult and 1 kid.",
                                   {"summary_shown_at": "2026-12-01T00:40:00+00:00"})
    leg_write = next(w for w in written if "_leg_groups" in w)
    assert leg_write["_leg_groups"]["back"] == {"adults": 1, "children": 1, "infants": 0}
    assert leg_write["origin"] is None and leg_write["destination"] is None     # the route stays MEL → MAA
    assert (leg_write["passengers"], leg_write["_children_count"]) == (3, 1)    # the larger group
    assert "Just to confirm" not in resp.message                                # read as a correction
    # The summary shown again reads the lead the correction saved: the new way back, the way out as it was.
    assert "✈ MEL → MAA · 2026-12-20 · 2 adults, 1 child\n✈ MAA → MEL · 2027-01-17 · 1 adult, 1 child" in resp.message


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_the_way_back_s_date_is_not_a_same_day_trip():
    resp, written, _ = await _turn(_split(), "MAA - mel - 17-01-2027 - 2 adults - 1adult i kid",
                                   {"summary_shown_at": "2026-12-01T00:40:00+00:00"})
    assert "Same day there and back" not in resp.message
    assert all(w.get("departure_date") != _BACK for w in written)


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_one_more_adult_out_while_the_summary_waits():
    _, written, _ = await _turn(_split(), "and one more ticket for1 more adult for onward",
                                {"summary_shown_at": "2026-12-01T00:40:00+00:00"})
    leg_write = next(w for w in written if "_leg_groups" in w)
    assert leg_write["_leg_groups"]["out"] == {"adults": 3, "children": 1, "infants": 0}
    assert leg_write["_leg_groups"]["back"] == {"adults": 1, "children": 1, "infants": 0}
    assert leg_write["passengers"] == 4


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_the_summary_shows_both_legs():
    resp, _, _ = await _turn(_split(), "thanks", {})
    assert "✈ MEL → MAA · 2026-12-20 · 2 adults, 1 child\n✈ MAA → MEL · 2027-01-17 · 1 adult, 1 child" in resp.message


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_count_said_two_ways_is_asked_once_before_the_summary():
    lead = _split(out=(3, 1, 0), unclear={"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                          "asked": False})
    resp, _, held = await _turn(lead, "ok", {})
    assert resp.message == "One check before I confirm: how many adults and children fly MEL → MAA on 2026-12-20?"
    assert held["trip_notes"]["leg_groups"]["unclear"][0]["asked"] is True
    assert held["notes"].endswith("(Skye asked once)")
    # Asked: the summary comes next time, with what the leg held and the agent's line to check.
    resp, _, _ = await _turn(held, "ok", {})
    assert "Is everything correct?" in resp.message


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_control_the_trip_s_own_count():
    _, written, _ = await _turn(_LEAD, "fly on 20 Dec, return on 17 Jan, 2 adults", {})
    assert all("_leg_groups" not in w for w in written)
    assert any(w.get("passengers") == 2 for w in written)


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_reading_that_fails_never_costs_the_turn():
    """Rule 2: the money path counts it, and the message is read as one count for the trip, as before."""
    from app.services import lead_service

    before = lead_service.LEAD_WRITE_HEALTH["leg_read_errors"]
    with patch("app.pipeline.leg_groups.read", side_effect=RuntimeError("boom")):
        resp, written, _ = await _turn(_LEAD, "retunr 2 passengers", {})
    assert resp.message
    assert lead_service.LEAD_WRITE_HEALTH["leg_read_errors"] == before + 1
    assert all("_leg_groups" not in w for w in written)
    assert any(w.get("passengers") == 2 for w in written)       # the extractor's count, as before


# ── CodeRabbit #305, round 2: each finding with the message that does not take its branch (rule 5) ────────────────

@freeze_time("2026-12-01")
class TestReadingRoundTwo:
    def test_a_child_said_with_a(self):
        lead = _split(out=(2, 1, 0), back=(2, 0, 0))
        _, out = _legs(lead, "Return 1 adult and a child")
        assert _groups(out)["back"] == lg.Group(1, 1)

    @pytest.mark.parametrize("message", ["we need a child seat on the return", "return: no kids' meals please"])
    def test_control_a_child_s_seat_or_meal_is_no_traveller(self, message):
        reading = lg.read(message, _split())
        assert reading is None or all(s.children is None for s in reading.said.values())

    def test_and_between_two_legs_counts(self):
        _, out = _legs({**_LEAD, "passengers": 2, "children_count": 0}, "Outbound 3 adults and 2 adults returning")
        assert _groups(out) == {"out": lg.Group(3), "back": lg.Group(2)} and "unclear" not in out.groups

    def test_control_and_inside_one_leg_s_count(self):
        _, out = _legs(_LEAD, "2 adults and 1 child for onward, return just 1 adult and 1 kid")
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(1, 1)}

    def test_and_between_two_legs_counts_of_different_units(self):
        # CodeRabbit #305, round 3: a total for the way out and adults for the way back stayed one list.
        lead = {**_LEAD, "passengers": 2, "children_count": 0}
        _, out = _legs(lead, "Outbound 3 passengers and 2 adults returning")
        assert _groups(out) == {"out": lg.Group(3), "back": lg.Group(2)}

    def test_control_both_ways_after_the_way_out_s_word_is_both_legs(self):
        _, out = _legs(_split(), "Outbound 3 adults and 1 child both ways")
        assert out.groups == {} and out.lead_group == lg.Group(3, 1)

    def test_the_way_back_s_count_after_its_date_with_the_way_out_labelled(self):
        _, out = _legs(_split(), "Outbound: 4 passengers. 17 Jan: 3 passengers")
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(2, 1)}

    def test_control_a_count_after_the_way_back_s_date_alone_is_the_trip_s(self):
        assert lg.read("17 Jan: 3 passengers", _LEAD) is None

    def test_no_children_is_none(self):
        _, out = _legs(_split(out=(3, 1, 0)), "Outbound 3 adults and no children")
        assert _groups(out)["out"] == lg.Group(3) and "unclear" not in out.groups

    def test_control_adults_alone_for_a_leg_with_a_child_is_still_asked(self):
        _, out = _legs(_split(out=(3, 1, 0)), "Outbound 3 adults")
        assert out.groups["unclear"][0]["leg"] == "out"

    def test_an_iso_date_keeps_its_year(self):
        lead = {**_LEAD, "departure_date": "2028-02-10", "return_date": "2028-03-01", "passengers": 2,
                "children_count": 0}
        reading = lg.read("2028-02-10 - 3 adults, 2028-03-01 - 2 adults", lead)
        assert reading.dates == {"out": "2028-02-10", "back": "2028-03-01"}
        assert lg.merge(lead, reading).groups["out"]["adults"] == 3


@freeze_time("2026-12-01")
class TestStateRoundTwo:
    def test_the_column_s_default_round_trip_is_no_way_back(self):
        lead = {**_LEAD, "return_date": None, "passengers": 2, "children_count": 0}   # trip_type: the default
        _, out = _legs(lead, "Outbound 3 adults")
        assert "out" not in out.groups and out.lead_group == lg.Group(3)

    def test_control_a_round_trip_the_client_said_has_one(self):
        lead = {**_LEAD, "return_date": None, "passengers": 2, "children_count": 0,
                "trip_notes": {"trip_type_source": "client"}}
        _, out = _legs(lead, "Outbound 3 adults")
        assert _groups(out) == {"out": lg.Group(3), "back": lg.Group(2)}

    def test_both_legs_read_two_ways_are_both_kept_and_asked_in_one_question(self):
        lead = {**_LEAD, "passengers": 4}                    # 3 adults and a child, both ways
        _, out = _legs(lead, "Outbound: 3 adults. Return: 2 adults")
        assert [u["leg"] for u in out.groups["unclear"]] == ["out", "back"]
        asking = {**lead, "trip_notes": {"leg_groups": out.groups}}
        assert lg.question(asking) == ("One check before I confirm: how many adults and children fly MEL → MAA on "
                                       "2026-12-20, and how many fly MAA → MEL on 2027-01-17?")
        marked = {**lead, "trip_notes": lg.asked(asking["trip_notes"])}
        assert lg.question(marked) is None and lg.pending_leg(marked) is None
        # The way out answered: the way back's count to check stays, for the agent.
        _, after = _legs(marked, "outbound 3 adults and 1 child")
        assert [u["leg"] for u in after.groups["unclear"]] == ["back"]
        line = lg.agent_lines({**lead, "trip_notes": {"leg_groups": after.groups}})[-1]
        assert line.startswith("Travellers to check: MAA → MEL, 17 Jan 2027: the client said 2 adults")

    def test_the_answer_to_the_question_about_both_legs(self):
        """CodeRabbit #305, round 3: one count answers both legs, two answer them in the question's order; never the
        way out's alone."""
        both = [{"leg": "out", "said": "3 adults", "had": "3 adults, 1 child", "asked": True},
                {"leg": "back", "said": "2 adults", "had": "1 adult, 1 child", "asked": True}]
        lead = _split(out=(3, 1, 0), back=(1, 1, 0), unclear=both)
        _, out = _legs(lead, "2 adults and 1 child")
        assert out.groups.get("unclear") is None
        assert out.groups.get("out") is None and out.lead_group == lg.Group(2, 1)       # the same both ways
        _, out = _legs(lead, "3 adults and 1 child, 1 adult and 1 child")
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(1, 1)} and "unclear" not in out.groups

    def test_an_answer_with_more_groups_than_legs_is_no_leg_s(self):
        """CodeRabbit #305, round 4: three groups went to the way out, which cleared its check and kept the way
        back's."""
        both = [{"leg": "out", "said": "3 adults", "had": "3 adults, 1 child", "asked": True},
                {"leg": "back", "said": "2 adults", "had": "1 adult, 1 child", "asked": True}]
        lead = _split(out=(3, 1, 0), back=(1, 1, 0), unclear=both)
        message = "2 adults and 1 child, 2 adults and 1 child, 2 adults and 1 child"
        reading, out = _legs(lead, message)
        said = "2 adults, 1 child, 2 adults, 1 child, 2 adults, 1 child"
        assert out.groups["unclear"] == [
            {"leg": "out", "said": said, "had": "3 adults, 1 child", "asked": True},
            {"leg": "back", "said": said, "had": "1 adult, 1 child", "asked": True}]     # both, still asked
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(1, 1)}         # neither leg changed
        assert out.lead_group == lg.Group(3, 1)
        probe = lg.on(extract_entities(message), reading)
        assert (probe.passengers, probe.children_count) == (None, None)               # nor the trip's count
        held = {**lead, "trip_notes": {"leg_groups": out.groups}}
        assert lg.question(held) is None and lg.agent_lines(held)[-1].endswith("(Skye asked once)")

    def test_control_the_answer_when_one_leg_was_asked_about(self):
        lead = _split(out=(3, 1, 0), unclear={"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                              "asked": True})
        _, out = _legs(lead, "2 adults and 1 child", pending="out")
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(1, 1)}

    def test_control_one_leg_read_two_ways_is_one_entry(self):
        _, out = _legs({**_LEAD, "passengers": 4}, "Outbound: 3 adults")
        assert [u["leg"] for u in out.groups["unclear"]] == ["out"]

    def test_a_leg_asked_about_stays_asked(self):
        lead = _split(out=(3, 1, 0), unclear={"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                              "asked": True})
        _, out = _legs(lead, "one more adult for onward")
        assert out.groups["unclear"][0]["asked"] is True
        assert lg.question({**lead, "trip_notes": {"leg_groups": out.groups}}) is None

    def test_control_a_new_count_to_check_is_asked(self):
        _, out = _legs(_split(out=(3, 1, 0)), "Outbound 3 adults")
        assert out.groups["unclear"][0]["asked"] is False

    def test_the_way_back_with_no_date_says_it_is_pending(self):
        lead = {**_split(), "return_date": None, "trip_notes": {**_split()["trip_notes"], "trip_type_source": "client"}}
        assert lg.summary_lines(lead)[1] == "✈ MAA → MEL · return date pending · 1 adult, 1 child"
        assert lg.summary_lines(lead, "es")[1].startswith("✈ MAA → MEL · falta la fecha de regreso · ")
        assert lg.summary_lines(_split())[1] == "✈ MAA → MEL · 2027-01-17 · 1 adult, 1 child"   # control

    def test_landed(self):
        reading = lg.read("return just 1 adult and 1 kid", _LEAD)
        outcome = lg.merge(_LEAD, reading)
        assert not lg.landed(_LEAD, outcome)                 # the write did not reach the lead
        saved = {**_LEAD, "trip_notes": lg.synced(_LEAD["trip_notes"], _LEAD, outcome.groups)}
        assert lg.landed(saved, outcome)
        assert lg.landed({k: v for k, v in _LEAD.items() if k != "trip_notes"}, outcome)   # no column: not read back


def test_a_custom_summary_template_with_no_route_line_keeps_the_rows():
    from app.ai.templates import build_summary
    from config.settings import settings

    with patch.object(settings, "summary_template", "Your request:\n👥 {passengers} people, {cabin_class}\nOK?"):
        text = build_summary(_split())
    assert text.splitlines()[:3] == ["Your request:", "✈ MEL → MAA · 2026-12-20 · 2 adults, 1 child",
                                     "✈ MAA → MEL · 2027-01-17 · 1 adult, 1 child"]
    # The cabin said on the count's line stays, the count each leg's (CodeRabbit #305, round 5).
    assert text.splitlines()[3:] == ["👥 3 out, 2 back people, business", "OK?"]
    with patch.object(settings, "summary_template", "Your request, {passengers} people.\nOK?"):
        text = build_summary(_split())
        alone = build_summary(_LEAD)
    assert "✈ MAA → MEL · 2027-01-17 · 1 adult, 1 child" in text          # no trip line at all: after the opening
    # The one count said outside the rows is each leg's (CodeRabbit #305, round 5), and stays one without a split.
    assert text.splitlines()[0] == "Your request, 3 out, 2 back people." and text.endswith("OK?")
    assert alone == "Your request, 3 people.\nOK?"


def test_a_template_s_number_spec_formats_the_trip_s_count():
    """CodeRabbit #305, round 6: "{passengers:d}" on a split trip raised ValueError, and no caller catches it."""
    from app.ai.templates import build_summary
    from config.settings import settings

    with patch.object(settings, "summary_template", "Your request, {passengers:d} people.\nOK?"):
        assert build_summary(_split()).splitlines()[0] == "Your request, 3 people."
        assert build_summary(_LEAD) == "Your request, 3 people.\nOK?"                     # control: one group
    with patch.object(settings, "summary_template", "Your request, {passengers:>14} people.\nOK?"):
        assert build_summary(_split()).splitlines()[0] == "Your request,  3 out, 2 back people."   # a spec for words


def test_the_count_inside_another_field_s_spec_is_the_trip_s_number():
    """CodeRabbit #305, round 7: "{cabin_class:>{passengers}}" put "3 out, 2 back" in the cabin's width spec."""
    from app.ai.templates import build_summary
    from config.settings import settings

    with patch.object(settings, "summary_template",
                      "Your {{request}}, {passengers} people:\n💺 {cabin_class:.{passengers}}\nOK?"):
        text = build_summary(_split())
    assert text.splitlines()[0] == "Your {request}, 3 out, 2 back people:"  # on its own: each leg's, braces kept
    assert "💺 bus" in text.splitlines()                                  # inside the spec: the trip's number, 3
    assert "✈ MAA → MEL · 2027-01-17 · 1 adult, 1 child" in text
    with patch.object(settings, "summary_template", "Your request, {passengers} people.\n💺 {cabin_class:>9}\nOK?"):
        text = build_summary(_split())
    assert text.splitlines()[0] == "Your request, 3 out, 2 back people."     # control: no count inside a spec


def test_a_cabin_field_with_a_conversion_keeps_its_line():
    """CodeRabbit #305, round 6: "{cabin_class!s}" was not "{cabin_class}" to the check, and the cabin went."""
    from app.ai.templates import build_summary
    from config.settings import settings

    for line in ("👥 {passengers} people, {cabin_class!s}", "👥 {passengers} people, {cabin_class:>8}"):
        with patch.object(settings, "summary_template", f"Your request:\n{line}\nOK?"):
            text = build_summary(_split())
        assert text.splitlines()[3].startswith("👥 3 out, 2 back people,") and "business" in text.splitlines()[3]
    with patch.object(settings, "summary_template", "Your request:\n👥 {passengers} people\n💺 {cabin_class}\nOK?"):
        text = build_summary(_split())
    assert text.splitlines()[3:] == ["💺 business", "OK?"]       # control: a count line without the cabin goes


def test_the_crm_note_keeps_room_for_the_legs():
    from app.services.crm_leads_api import NOTE_MAX, build_payload

    conv = {"id": "c-1", "metadata": {}, "lead": _split(), "messages": []}
    note = build_payload(conv, agent_email="agent@example.com", note="x" * NOTE_MAX)["note"]
    assert len(note) <= NOTE_MAX and note.endswith(lg.agent_lines(_split())[-1])
    alone = build_payload({**conv, "lead": _LEAD}, agent_email="agent@example.com", note="x" * NOTE_MAX)["note"]
    assert alone == "x" * NOTE_MAX                           # control: no legs, the whole note


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_a_split_made_one_way_keeps_the_way_out_s_count():
    lead = _split(out=(1, 0, 0), back=(2, 0, 0))
    written = await _write(lead, {"trip_type": "one_way", "_clear_return_date": True})
    payload = next(p for p in written if "trip_notes" in p)
    assert (payload["passengers"], payload["children_count"], payload["infant_count"]) == (1, 0, 0)


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_control_a_count_said_with_the_one_way_stays():
    lead = _split(out=(1, 0, 0), back=(2, 0, 0))
    written = await _write(lead, {"trip_type": "one_way", "_clear_return_date": True, "passengers": 3})
    assert any(p.get("passengers") == 3 for p in written) and all(p.get("passengers") != 1 for p in written)


@pytest.mark.asyncio
async def test_the_question_is_marked_under_the_lead_s_lock():
    """CodeRabbit #305: read and written under the lock the other lead writers take, read again there."""
    from app.services import lead_service

    order = []
    lead = _split(out=(3, 1, 0), unclear={"leg": "out", "said": "3 adults", "had": "3 adults, 1 child",
                                          "asked": False})
    leads = _chain([lead])
    leads.execute.side_effect = lambda: (order.append("db"), MagicMock(data=[lead]))[1]
    client = MagicMock()
    client.table.return_value = leads
    lock = MagicMock()
    lock.acquire = AsyncMock(side_effect=lambda: order.append("acquire"))
    lock.release = MagicMock(side_effect=lambda: order.append("release"))
    with patch("app.db.supabase.get_client", return_value=client), \
            patch("app.db.supabase._run_sync", side_effect=_run_now), \
            patch("app.services.lead_service.lead_lock", return_value=lock):
        assert await lead_service.mark_leg_question_asked("c-1") is True
    assert order == ["acquire", "db", "db", "release"]
    payload = leads.update.call_args.args[0]
    assert payload["trip_notes"]["leg_groups"]["unclear"][0]["asked"] is True
    assert payload["notes"].endswith("(Skye asked once)")


@pytest.mark.asyncio
async def test_control_a_failed_read_releases_the_lock_and_is_counted():
    from app.services import lead_service

    lock = MagicMock()
    lock.acquire = AsyncMock()
    before = lead_service.LEAD_WRITE_HEALTH["errors_since_boot"]
    with patch("app.db.supabase.get_client", side_effect=RuntimeError("down")), \
            patch("app.services.lead_service.lead_lock", return_value=lock):
        assert await lead_service.mark_leg_question_asked("c-1") is False
    lock.release.assert_called_once()
    assert lead_service.LEAD_WRITE_HEALTH["errors_since_boot"] == before + 1


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_one_more_adult_with_no_count_is_asked_for_the_leg():
    """CodeRabbit #305: the trip's count missing, the leg's question asks it, and the answer goes to the leg."""
    lead = {**_LEAD, "passengers": None, "children_count": None,
            "trip_notes": {"leg_groups": {"unclear": [{"leg": "out", "said": "1 more adult", "had": "",
                                                       "asked": False}]}}}
    resp, _, held = await _turn(lead, "ok", {})
    assert resp.message == "One check before I confirm: how many adults and children fly MEL → MAA on 2026-12-20?"
    assert lg.pending_leg(held) == "out"


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_control_no_count_and_nothing_to_check():
    resp, _, _ = await _turn({**_LEAD, "passengers": None, "children_count": None}, "ok", {})
    assert "One check before I confirm" not in resp.message


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_legs_change_that_did_not_save_is_never_put_to_confirm():
    from app.services import lead_service

    before = lead_service.LEAD_WRITE_HEALTH["legs_not_saved"]
    resp, _, _ = await _turn(_LEAD, "return from chennai to melbourne its just 1 adult and 1 kid.",
                             {"summary_shown_at": "2026-12-01T00:40:00+00:00"}, saves=False)
    assert resp.message == lg.not_saved("en") and "Is everything correct?" not in resp.message
    assert lead_service.LEAD_WRITE_HEALTH["legs_not_saved"] == before + 1


# ── CodeRabbit #305, round 5 ───────────────────────────────────────────────────────────────────────────────────

_BOTH_ASKED = [{"leg": "out", "said": "3 adults", "had": "3 adults, 1 child", "asked": True},
               {"leg": "back", "said": "2 adults", "had": "1 adult, 1 child", "asked": True}]


@freeze_time("2026-12-01")
class TestReadingRoundFive:
    def test_one_leg_s_count_said_two_ways_stays_together(self):
        # "and" before a unit said again parted them, and the second count went nowhere: 3 adults looked settled.
        _, out = _legs(_split(), "Outbound 3 adults and 2 adults")
        assert out.groups["unclear"] == [{"leg": "out", "said": "3 adults, 2 adults", "had": "2 adults, 1 child",
                                          "asked": False}]
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(1, 1)}           # neither leg changed

    def test_control_a_unit_said_again_for_the_other_leg_is_its_own(self):
        reading, _ = _legs(_split(), "Outbound 3 adults and 2 adults returning")
        assert {leg: s.words for leg, s in reading.said.items()} == {"out": "3 adults", "back": "2 adults"}

    def test_the_way_out_s_breakdown_parts_at_the_clause_s_and(self):
        # It parted at the first "and": the way out lost its child, and the way back got one.
        _, out = _legs(_split(), "Outbound 3 adults and 1 child, and 2 passengers returning")
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(1, 1)} and "unclear" not in out.groups

    def test_more_than_one_place_to_part_is_both_legs_to_check(self):
        lead = _split()
        _, out = _legs(lead, "Outbound 3 passengers and 2 adults and 1 child returning")
        assert [u["leg"] for u in out.groups["unclear"]] == ["out", "back"]
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(1, 1)}           # the old groups stay
        assert lg.question({**lead, "trip_notes": {"leg_groups": out.groups}}).count("how many fly") == 1

    def test_control_one_and_between_the_legs_still_parts_them(self):
        reading, _ = _legs(_split(), "Outbound 3 passengers and 2 adults returning")
        assert {leg: s.words for leg, s in reading.said.items()} == {"out": "3 travellers", "back": "2 adults"}

    def test_a_clause_s_end_parts_the_answer_about_both_legs(self):
        # "3 passengers; 2 adults" read as one group, both legs', and both checks went.
        _, out = _legs(_split(out=(3, 1, 0), back=(1, 1, 0), unclear=_BOTH_ASKED), "3 passengers; 2 adults")
        assert _groups(out) == {"out": lg.Group(2, 1), "back": lg.Group(2)} and "unclear" not in out.groups

    def test_control_one_phrase_still_answers_both_legs(self):
        _, out = _legs(_split(out=(3, 1, 0), back=(1, 1, 0), unclear=_BOTH_ASKED), "2 adults and 1 child")
        assert out.groups.get("out") is None and out.lead_group == lg.Group(2, 1) and "unclear" not in out.groups

    def test_an_infant_the_leg_held_is_asked_about_and_kept(self):
        lead = _split(out=(3, 0, 1), back=(1, 0, 0))
        _, out = _legs(lead, "Outbound 3 adults")
        held = {**lead, "trip_notes": {"leg_groups": out.groups}}
        assert lg.question(held) == ("One check before I confirm: how many adults, children and infants fly MEL → MAA "
                                     "on 2026-12-20?")
        assert lg.question(held, "es").startswith("Una comprobación antes de confirmar: ¿cuántos adultos, niños y bebés")
        marked = {**lead, "trip_notes": lg.asked(held["trip_notes"])}
        _, after = _legs(marked, "3 adults and no children", pending=lg.pending_leg(marked))
        assert _groups(after)["out"] == lg.Group(3, 0, 1)                                  # the infant stays
        assert after.groups["unclear"] == [{"leg": "out", "said": "3 adults, 0 children", "had": "3 adults, 1 infant",
                                            "asked": True}]                                # to check, never asked again
        _, settled = _legs(marked, "3 adults, no children and no infants", pending=lg.pending_leg(marked))
        assert _groups(settled)["out"] == lg.Group(3) and "unclear" not in settled.groups

    def test_control_no_infant_no_infants_in_the_question(self):
        lead = _split(out=(3, 1, 0))
        _, out = _legs(lead, "Outbound 3 adults")
        assert lg.question({**lead, "trip_notes": {"leg_groups": out.groups}}) == (
            "One check before I confirm: how many adults and children fly MEL → MAA on 2026-12-20?")

    def test_what_the_client_said_is_bounded(self):
        lead = _split(out=(3, 1, 0), back=(1, 1, 0), unclear=_BOTH_ASKED)
        _, out = _legs(lead, ", ".join(["2 adults and 1 child"] * 60))
        said = out.groups["unclear"][0]["said"]
        assert said == "2 adults, 1 child, 2 adults, 1 child, 2 adults, 1 child, 2 adults, 1 child, …"
        line = lg.agent_lines({**lead, "trip_notes": {"leg_groups": out.groups}})[-1]
        assert lg._generated(line) and line.count("the client said") == 2 and line.endswith("(Skye asked once)")

    def test_the_crm_note_keeps_the_agent_s_note_and_both_checks(self):
        from app.services.crm_leads_api import build_payload

        lead = _split(out=(3, 1, 0), back=(1, 1, 0), unclear=_BOTH_ASKED)
        _, out = _legs(lead, ", ".join(["2 adults and 1 child"] * 60))
        held = {**lead, "trip_notes": {"leg_groups": out.groups}}
        note = build_payload({"id": "c-1", "metadata": {}, "lead": held, "messages": []},
                             agent_email="agent@example.com", note="Call after 6pm")["note"]
        assert note.startswith("Call after 6pm\n") and note.endswith(lg.agent_lines(held)[-1])


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_legs_change_not_saved_is_said_with_details_still_missing():
    """CodeRabbit #305, round 5: with no contact yet, the reply asking for it went out over the change that failed."""
    from app.models.chat import VisitorInfo

    message = "return from chennai to melbourne its 2 adults and 1 kid"
    resp, _, _ = await _turn(_split(), message, {}, saves=False, visitor=VisitorInfo(name="Ana"))
    assert resp.message == lg.not_saved("en")
    control, _, _ = await _turn(_split(), message, {}, visitor=VisitorInfo(name="Ana"))
    assert control.message != lg.not_saved("en")                      # saved: the missing details are asked as before


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_no_question_from_the_lead_before_a_change_that_did_not_save():
    """CodeRabbit #305, round 5: an older check on the way out was asked and marked over the way back's failed write."""
    lead = _split(out=(3, 1, 0), back=(1, 1, 0),
                  unclear={"leg": "out", "said": "3 adults", "had": "3 adults, 1 child", "asked": False})
    message = "return from chennai to melbourne its 2 adults and 1 kid"
    resp, _, held = await _turn(lead, message, {}, saves=False)
    assert resp.message == lg.not_saved("en")
    assert lg.unclears(held)[0]["asked"] is False                     # still to be asked once the change saves
    control, _, held = await _turn(lead, message, {})
    assert control.message.startswith("One check before I confirm") and lg.unclears(held)[0]["asked"] is True


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_date_choice_keeps_the_legs_said_with_it():
    """CodeRabbit #305, round 5: the date question went out and the way out's new count was dropped."""
    message = "4 passengers for onward, back on January 17 or January 24"
    meta = {"summary_shown_at": "2026-12-01T00:40:00+00:00"}
    resp, written, held = await _turn(_LEAD, message, meta)
    assert "17" in resp.message and "24" in resp.message                # the date question, as before
    assert next(w for w in written if "_leg_groups" in w)["_leg_groups"]["out"] == {"adults": 3, "children": 1,
                                                                                    "infants": 0}
    assert lg.stored(held)["out"] == lg.Group(3, 1)
    lost, _, _ = await _turn(_LEAD, message, meta, saves=False)
    assert lost.message == lg.not_saved("en")                          # not saved: said, never dropped


@pytest.mark.asyncio
async def test_only_the_legs_the_question_named_are_marked():
    """CodeRabbit #305, round 5: a leg another turn added between the question and the mark was marked asked."""
    from app.services import lead_service

    both = [{"leg": "out", "said": "3 adults", "had": "3 adults, 1 child", "asked": False},
            {"leg": "back", "said": "2 adults", "had": "1 adult, 1 child", "asked": False}]
    lead = _split(out=(3, 1, 0), unclear=both)
    leads = _chain([lead])
    client = MagicMock()
    client.table.return_value = leads
    lock = MagicMock()
    lock.acquire = AsyncMock()
    pushed = AsyncMock()
    with patch("app.db.supabase.get_client", return_value=client), \
            patch("app.db.supabase._run_sync", side_effect=_run_now), \
            patch("app.services.lead_service.lead_lock", return_value=lock), \
            patch("app.realtime.manager.manager.push", new=pushed):
        assert await lead_service.mark_leg_question_asked("c-1", legs=["out"]) is True
        leads.update.assert_not_called()                                    # the question named the way out only
        pushed.assert_not_awaited()
        assert await lead_service.mark_leg_question_asked("c-1", legs=["out", "back"]) is True
    payload = leads.update.call_args.args[0]
    assert [u["asked"] for u in payload["trip_notes"]["leg_groups"]["unclear"]] == [True, True]
    # The open Trip card is told, by the columns' names only.
    pushed.assert_awaited_once_with("op:c-1", {"event": "lead", "fields": ["notes", "trip_notes"]})
    lock.release.assert_called()


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_a_split_made_one_way_with_a_new_way_out_count_takes_it():
    """CodeRabbit #305, round 5: "Make it one-way. Outbound: 2 adults" kept the four the old way back held."""
    lead = _split(out=(1, 0, 0), back=(4, 0, 0))
    reading = lg.read("Make it one-way. Outbound: 2 adults", lead)
    outcome = lg.merge(lead, reading)
    assert outcome.lead_group == lg.Group(4)                                # the legs' larger group, before the write
    entities = {"trip_type": "one_way", "_clear_return_date": True, "_leg_groups": outcome.groups,
                "passengers": outcome.lead_group.total, "_children_count": 0, "_infant_count": 0}
    written = await _write(lead, entities)
    payload = next(p for p in written if "trip_notes" in p)
    assert "leg_groups" not in payload["trip_notes"]
    assert (payload["passengers"], payload["children_count"], payload["infant_count"]) == (2, 0, 0)
    # Read back, the one-way lead is what the write meant: no change is said to have failed.
    after = {**lead, **payload, "trip_type": "one_way", "return_date": None}
    assert lg.landed(after, outcome)
    assert not lg.landed(lead, outcome)                                     # control: the write that never landed


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_legs_change_that_cannot_be_read_back_is_counted_never_said_lost():
    """CodeRabbit #305, round 5: landed(None) read as saved. Unverified now: counted, and the client is never asked
    to send again a change that may have saved ("one more adult" twice)."""
    from app.services import lead_service

    assert lg.landed(None, lg.merge(_LEAD, lg.read("4 passengers for onward", _LEAD))) is None
    before = dict(lead_service.LEAD_WRITE_HEALTH)
    message = "4 passengers for onward, back on January 17 or January 24"
    resp, _, _ = await _turn(_LEAD, message, {"summary_shown_at": "2026-12-01T00:40:00+00:00"}, reads_back=False)
    assert "17" in resp.message and "24" in resp.message and resp.message != lg.not_saved("en")
    assert lead_service.LEAD_WRITE_HEALTH["legs_unverified"] == before["legs_unverified"] + 1
    assert lead_service.LEAD_WRITE_HEALTH["legs_not_saved"] == before["legs_not_saved"]
    # Step 7.5 the same: not read back, counted, never said lost.
    resp, _, _ = await _turn(_split(), "return from chennai to melbourne its 2 adults and 1 kid", {}, reads_back=False)
    assert resp.message != lg.not_saved("en")
    assert lead_service.LEAD_WRITE_HEALTH["legs_unverified"] == before["legs_unverified"] + 2


# ── CodeRabbit #305, round 6 ───────────────────────────────────────────────────────────────────────────────────

@freeze_time("2026-12-01")
class TestRoundSix:
    def test_a_clause_s_and_parts_the_legs_before_a_unit_said_again(self):
        """The child said again parted the counts before the way back's 2 travellers, and the way back kept its two
        adults and took one child more."""
        lead = _split(out=(3, 1, 0), back=(2, 0, 0))
        _, out = _legs(lead, "Outbound 3 adults and 1 child, and 2 passengers and 1 child returning")
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(1, 1)} and "unclear" not in out.groups

    def test_control_a_unit_said_again_with_no_clause_still_parts_them(self):
        lead = _split(out=(3, 1, 0), back=(2, 0, 0))
        reading, _ = _legs(lead, "Outbound 3 adults and 2 adults returning")
        assert {leg: s.words for leg, s in reading.said.items()} == {"out": "3 adults", "back": "2 adults"}

    def test_an_infant_said_two_ways_is_asked_about_and_never_settled_without_one(self):
        """The question asked about adults and children only, and "2 adults and no children" settled it."""
        lead = _split(out=(2, 0, 0), back=(1, 0, 0))
        _, out = _legs(lead, "Outbound 2 adults and 1 infant and 2 infants")
        held = {**lead, "trip_notes": {"leg_groups": out.groups}}
        assert lg.question(held) == ("One check before I confirm: how many adults, children and infants fly "
                                     "MEL → MAA on 2026-12-20?")
        marked = {**lead, "trip_notes": lg.asked(held["trip_notes"])}
        _, after = _legs(marked, "2 adults and no children", pending=lg.pending_leg(marked))
        assert after.groups["unclear"] == [{"leg": "out", "said": "2 adults, 1 infant, 2 infants", "had": "2 adults",
                                            "asked": True}]                     # still to check, never asked again
        _, settled = _legs(marked, "2 adults and 1 infant", pending=lg.pending_leg(marked))
        assert _groups(settled)["out"] == lg.Group(2, 0, 1) and "unclear" not in settled.groups

    def test_a_total_that_names_no_infant_never_settles_nor_drops_one(self):
        """CodeRabbit #305, round 6's thread: "2 passengers and no children" settled the infant said two ways, and
        "4 passengers and no children" dropped the infant the leg held."""
        lead = _split(out=(2, 0, 0), back=(1, 0, 0))
        _, out = _legs(lead, "Outbound 2 adults and 1 infant and 2 infants")
        marked = {**lead, "trip_notes": lg.asked({"leg_groups": out.groups})}
        for answer in ("2 passengers and no children", "2 passengers", "one more adult"):
            _, after = _legs(marked, answer, pending=lg.pending_leg(marked))
            assert after.groups["unclear"][0]["said"] == "2 adults, 1 infant, 2 infants", answer
        held = _split(out=(3, 0, 1), back=(1, 0, 0))
        _, dropped = _legs(held, "Outbound 4 passengers and no children")
        assert _groups(dropped)["out"] == lg.Group(3, 0, 1) and dropped.groups["unclear"][0]["leg"] == "out"

    def test_control_a_total_that_keeps_the_infant_or_names_infants_is_read(self):
        held = _split(out=(3, 0, 1), back=(1, 0, 0))
        _, kept = _legs(held, "Outbound 4 passengers")
        assert _groups(kept)["out"] == lg.Group(3, 0, 1) and "unclear" not in kept.groups
        _, named = _legs(held, "Outbound 3 adults, no children and no infants")
        assert _groups(named)["out"] == lg.Group(3) and "unclear" not in named.groups

    def test_control_children_said_two_ways_ask_about_adults_and_children(self):
        lead = _split(out=(2, 0, 0), back=(1, 0, 0))
        _, out = _legs(lead, "Outbound 2 adults and 1 child and 2 children")
        assert lg.question({**lead, "trip_notes": {"leg_groups": out.groups}}) == (
            "One check before I confirm: how many adults and children fly MEL → MAA on 2026-12-20?")

    def test_a_way_back_said_to_a_one_way_lead_still_one_way_did_not_save(self):
        """landed() made the outcome one-way because the lead read back one-way, and found it saved."""
        one_way = {**_LEAD, "trip_type": "one_way", "return_date": None, "passengers": 2, "children_count": 0}
        outcome = lg.merge(one_way, lg.read("Return: 4 adults", one_way))
        assert outcome.way_back and lg.Group.of(outcome.groups["back"]) == lg.Group(4)
        assert lg.landed(one_way, outcome) is False                          # the write never reached it
        round_trip = {**one_way, "trip_type": "round_trip", "passengers": 4}
        # As lead_service saves it: the round trip the client said, and the legs (CodeRabbit #305, round 8).
        saved = {**round_trip, "trip_notes": lg.synced({"trip_type_source": "client"}, round_trip, outcome.groups)}
        assert lg.landed(saved, outcome) is True

    def test_a_leg_another_turn_changed_since_is_not_this_turn_s_to_check(self):
        """A way back another turn changed between this turn's write and its read-back made the way out's saved
        change read as lost, and the client was asked to send it again."""
        snapshot = _split(out=(1, 0, 0), back=(3, 0, 0))
        a = lg.merge(snapshot, lg.read("Outbound 2 adults", snapshot))
        assert a.legs == ("out",)
        saved = {**snapshot, "trip_notes": lg.synced(snapshot["trip_notes"], snapshot, a.groups)}
        assert lg.landed(saved, a) is True
        later = {**saved, "passengers": 4,
                 "trip_notes": lg.synced(saved["trip_notes"], saved, {"out": {"adults": 2, "children": 0, "infants": 0},
                                                                     "back": {"adults": 4, "children": 0, "infants": 0}})}
        assert lg.landed(later, a) is True
        assert lg.landed(snapshot, a) is False                               # control: this turn's own leg not saved

    def test_a_leg_another_turn_wrote_after_this_one_is_unverified_never_lost(self):
        """CodeRabbit #305, round 6's thread: "one more adult" saved, then another turn changed the same leg before
        this turn read it back: read as not saved, the client would send it again and the adult would count twice."""
        snapshot = _split(out=(1, 0, 0), back=(3, 0, 0))
        more = lg.merge(snapshot, lg.read("one more adult for onward", snapshot))
        assert _groups(more)["out"] == lg.Group(2)
        later = {**snapshot, "passengers": 4, "trip_notes": lg.synced(snapshot["trip_notes"], snapshot, {
            "out": {"adults": 4, "children": 0, "infants": 0}, "back": {"adults": 3, "children": 0, "infants": 0}})}
        assert lg.landed(later, more) is None              # neither this turn's 2 nor the 1 it read: unverified
        assert lg.landed(snapshot, more) is False          # control: the leg as this turn read it: not saved
        saved = {**snapshot, "trip_notes": lg.synced(snapshot["trip_notes"], snapshot, more.groups)}
        assert lg.landed(saved, more) is True

    def test_this_turn_s_legs_go_onto_the_lead_as_it_is(self):
        snapshot = _split(out=(1, 0, 0), back=(3, 0, 0))
        a = lg.merge(snapshot, lg.read("Outbound 2 adults", snapshot))
        b = lg.merge(snapshot, lg.read("Return 4 adults", snapshot))
        assert (a.legs, b.legs) == (("out",), ("back",))
        after_b = {**snapshot, "passengers": 4, "trip_notes": lg.synced(snapshot["trip_notes"], snapshot, b.groups)}
        both = lg.onto(after_b, a)
        assert _groups(both) == {"out": lg.Group(2), "back": lg.Group(4)} and both.lead_group == lg.Group(4)
        # Control: on the lead it was merged from, the outcome is what it was; on the lead it was written to already
        # (the model's tool writes the same message again), "one more adult" is not added twice.
        assert lg.onto(snapshot, a).groups == a.groups
        wide = _split(out=(1, 0, 0), back=(4, 0, 0))
        more = lg.merge(wide, lg.read("one more adult for onward", wide))
        assert _groups(more)["out"] == lg.Group(2)
        written = {**wide, "trip_notes": lg.synced(wide["trip_notes"], wide, more.groups)}
        assert lg.onto(written, more).groups == more.groups


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_two_turns_on_two_legs_keep_both():
    """CodeRabbit #305, round 6: two turns read the same lead, and the one that wrote last put the other's leg back
    as it was."""
    snapshot = _split(out=(1, 0, 0), back=(3, 0, 0))
    a = lg.merge(snapshot, lg.read("Outbound 2 adults", snapshot))
    b = lg.merge(snapshot, lg.read("Return 4 adults", snapshot))
    after_b = {**snapshot, "passengers": 4, "trip_notes": lg.synced(snapshot["trip_notes"], snapshot, b.groups)}
    entities = {"_leg_groups": a.groups, "_leg_outcome": a, "passengers": a.lead_group.total,
                "_children_count": 0, "_infant_count": 0}
    payload = next(p for p in await _write(after_b, entities) if "trip_notes" in p)
    held = payload["trip_notes"]["leg_groups"]
    assert (lg.Group.of(held["out"]), lg.Group.of(held["back"])) == (lg.Group(2), lg.Group(4))
    assert payload["passengers"] == 4                                        # the larger group of the two
    # Control: on the lead the turn read, the write is the turn's own.
    payload = next(p for p in await _write(snapshot, entities) if "trip_notes" in p)
    held = payload["trip_notes"]["leg_groups"]
    assert (lg.Group.of(held["out"]), lg.Group.of(held["back"])) == (lg.Group(2), lg.Group(3))
    assert payload["passengers"] == 3


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_field_named_without_a_value_keeps_the_legs_said_with_it():
    """CodeRabbit #305, round 6: "Change the dates." asked for the dates and the way out's new count was dropped."""
    message = "4 passengers for onward. Change the dates."
    meta = {"summary_shown_at": "2026-12-01T00:40:00+00:00"}
    resp, written, held = await _turn(_LEAD, message, meta)
    assert resp.message != lg.not_saved("en") and "?" in resp.message       # the question about the dates
    assert next(w for w in written if "_leg_groups" in w)["_leg_groups"]["out"] == {"adults": 3, "children": 1,
                                                                                    "infants": 0}
    assert lg.stored(held)["out"] == lg.Group(3, 1)
    lost, _, _ = await _turn(_LEAD, message, meta, saves=False)
    assert lost.message == lg.not_saved("en")                              # not saved: said, never dropped
    control, written, _ = await _turn(_LEAD, "Change the dates.", meta)
    assert all("_leg_groups" not in w for w in written) and control.message == resp.message


# ── CodeRabbit #305, round 7 ───────────────────────────────────────────────────────────────────────────────────

@freeze_time("2026-12-01")
class TestRoundSeven:
    def test_two_clause_ands_that_could_part_the_legs_leave_both_to_check(self):
        """"Outbound 3 adults, and 1 child, and 2 adults returning" took the earlier ", and" and gave the child to the
        way back."""
        lead = _split(out=(3, 1, 0), back=(2, 0, 0))
        _, out = _legs(lead, "Outbound 3 adults, and 1 child, and 2 adults returning")
        assert [u["leg"] for u in out.groups["unclear"]] == ["out", "back"]
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(2)}       # as they were, to check

    def test_control_one_clause_and_still_parts_the_legs(self):
        lead = _split(out=(3, 1, 0), back=(2, 0, 0))
        _, out = _legs(lead, "Outbound 3 adults and 1 child, and 2 passengers and 1 child returning")
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(1, 1)} and "unclear" not in out.groups

    def test_an_infant_after_the_eighth_count_stays_in_what_is_to_check(self):
        """The words kept eight counts, and an infant said after them was not asked about."""
        lead = _split(out=(2, 0, 0), back=(1, 0, 0))
        counts = ", ".join(f"{n} adult{'s' if n > 1 else ''}" for n in range(1, 10))   # nine counts, two ways
        reading, out = _legs(lead, f"Outbound {counts} and 1 infant")
        assert reading.said["out"].two_ways and reading.said["out"].words.endswith("7 adults, 1 infant, …")
        assert [u["leg"] for u in lg.unclears({"trip_notes": {"leg_groups": out.groups}})] == ["out"]
        assert "infants" in lg.question({**lead, "trip_notes": {"leg_groups": out.groups}})

    def test_a_way_back_with_the_same_travellers_is_a_change_read_back(self):
        """"Return: 2 adults" on a one-way trip for two was no change, and a write that failed was never said."""
        one_way = {**_LEAD, "trip_type": "one_way", "return_date": None, "passengers": 2, "children_count": 0}
        outcome = lg.merge(one_way, lg.read("Return: 2 adults", one_way))
        assert outcome.changed and outcome.way_back and "out" not in outcome.groups
        assert lg.landed(one_way, outcome) is False                          # still one-way: not saved
        saved = {**one_way, "trip_type": "round_trip", "trip_notes": {"trip_type_source": "client"}}
        assert lg.landed(saved, outcome) is True                             # a round trip, the same both ways

    def test_the_same_check_asked_since_stays_asked(self):
        """The model's tool wrote the turn's outcome again after another turn asked the question, and put back
        asked=False: the question could be asked twice."""
        lead = _split(out=(3, 1, 0), back=(1, 1, 0))
        _, out = _legs(lead, "Outbound 3 adults")
        saved = {**lead, "trip_notes": lg.synced(lead["trip_notes"], lead, out.groups)}
        asked = {**saved, "trip_notes": lg.asked(saved["trip_notes"])}
        assert [u["asked"] for u in lg.onto(asked, out).groups["unclear"]] == [True]
        _, other = _legs(lead, "Outbound 3 adults and 4 adults")
        assert [u["asked"] for u in lg.onto(asked, other).groups["unclear"]] == [False]   # control: a new check

    def test_the_same_checks_on_both_legs_asked_since_stay_asked(self):
        """CodeRabbit #305, round 7 (in the thread): an outcome of both legs went back as it was, asked=False."""
        lead = _split(out=(3, 1, 0), back=(2, 0, 0))
        _, out = _legs(lead, "Outbound 3 adults, and 1 child, and 2 adults returning")
        assert out.legs == ("out", "back") and [u["asked"] for u in out.groups["unclear"]] == [False, False]
        saved = {**lead, "trip_notes": lg.synced(lead["trip_notes"], lead, out.groups)}
        asked = {**saved, "trip_notes": lg.asked(saved["trip_notes"])}
        again = lg.onto(asked, out)
        assert [(u["leg"], u["asked"]) for u in again.groups["unclear"]] == [("out", True), ("back", True)]
        assert {k: v for k, v in again.groups.items() if k != "unclear"} == \
            {k: v for k, v in out.groups.items() if k != "unclear"}                   # the legs as the message left them
        assert lg.synced(asked["trip_notes"], asked, again.groups) is None          # written again: nothing changes
        assert lg.landed(asked, out) is True
        _, other = _legs(lead, "Outbound 3 adults, and 2 children, and 2 adults returning")
        assert [u["asked"] for u in lg.onto(asked, other).groups["unclear"]] == [False, False]   # control: new checks
        assert lg.onto(saved, out) is out                                             # control: nothing asked since

    def test_a_check_another_turn_added_since_is_unverified_never_lost(self):
        """"One more adult" saved, then another turn kept the count and added a check: read as not saved."""
        snapshot = _split(out=(1, 0, 0), back=(3, 0, 0))
        more = lg.merge(snapshot, lg.read("one more adult for onward", snapshot))
        mine = {**snapshot, "trip_notes": lg.synced(snapshot["trip_notes"], snapshot, more.groups)}
        _, theirs = _legs(mine, "Outbound 2 adults and 3 adults")
        later = {**mine, "trip_notes": lg.synced(mine["trip_notes"], mine, theirs.groups)}
        assert lg.landed(later, more) is None
        assert lg.landed(snapshot, more) is False and lg.landed(mine, more) is True     # controls

    def test_an_addition_saved_then_its_check_settled_by_another_turn_is_unverified(self):
        """CodeRabbit #305, round 7 (in the thread): "one more adult" saved with a count to check on the way back,
        then another turn settled the check before the read-back: the counts to check were as the turn read them, and
        the addition was said lost."""
        snapshot = _split(out=(1, 0, 0), back=(3, 0, 0))
        mine_turn = lg.merge(snapshot, lg.read("one more adult for onward. Return: 3 adults and 4 adults", snapshot))
        assert _groups(mine_turn) == {"out": lg.Group(2), "back": lg.Group(3)}
        assert [u["leg"] for u in mine_turn.groups["unclear"]] == ["back"]
        mine = {**snapshot, "trip_notes": lg.synced(snapshot["trip_notes"], snapshot, mine_turn.groups)}
        _, theirs = _legs(mine, "Return: 3 adults")
        later = {**mine, "trip_notes": lg.synced(mine["trip_notes"], mine, theirs.groups)}
        assert lg.unclears(later) == [] and lg.stored(later)["out"] == lg.Group(2)
        assert lg.landed(later, mine_turn) is None                         # the addition is on the lead: unverified
        assert lg.landed(snapshot, mine_turn) is False and lg.landed(mine, mine_turn) is True     # controls
        # Control: a turn with no travellers of its own, its check settled since: nothing of it shows, not saved.
        check_turn = lg.merge(snapshot, lg.read("Return: 3 adults and 4 adults", snapshot))
        checked = {**snapshot, "trip_notes": lg.synced(snapshot["trip_notes"], snapshot, check_turn.groups)}
        _, settled = _legs(checked, "Return: 3 adults")
        assert lg.landed({**checked, "trip_notes": lg.synced(checked["trip_notes"], checked, settled.groups)},
                         check_turn) is False


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_way_back_said_with_a_question_makes_the_trip_a_round_trip():
    """CodeRabbit #305, round 7: "4 passengers for return. Change the dates." on a one-way lead saved the count with
    the trip still one-way."""
    one_way = {**_LEAD, "trip_type": "one_way", "return_date": None, "passengers": 2, "children_count": 0}
    meta = {"summary_shown_at": "2026-12-01T00:40:00+00:00"}
    _, written, held = await _turn(one_way, "4 passengers for return. Change the dates.", meta)
    leg_write = next(w for w in written if "_leg_groups" in w)
    assert leg_write["trip_type"] == "round_trip"
    # What saved: a round trip, the way back's four, the way out's two, and the agent's lines for both.
    assert held["trip_type"] == "round_trip" and held["passengers"] == 4
    assert (held["trip_notes"]["leg_groups"]["out"]["adults"], held["trip_notes"]["leg_groups"]["back"]["adults"]) \
        == (2, 4)
    assert "Travellers back: MAA → MEL: 4 adults" in held["notes"].splitlines()
    _, written, _ = await _turn(one_way, "4 passengers for return. Change the dates.",
                                {**meta, "multi_city_declared": True})
    assert "trip_type" not in next(w for w in written if "_leg_groups" in w)      # control: a multi-city trip


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_time_preference_keeps_the_legs_lines_written_with_it():
    """CodeRabbit #305, round 7: the time line went onto the notes read before the legs' write, and put the old lines
    back."""
    update_lead = AsyncMock(return_value={"id": _LEAD["id"]})
    meta = {"summary_shown_at": "2026-12-01T00:40:00+00:00"}
    _, _, held = await _turn(_LEAD, "4 passengers for onward. Change the dates. Morning flights please", meta,
                             update_lead=update_lead)
    # The time line goes through the lead's own writer (round 9), never db.update_lead with a copy of the notes.
    assert not [c for c in update_lead.await_args_list if "notes" in c.args[1]]
    # What saved: the legs' lines as the legs' write left them, and the time line after them.
    assert held["notes"].splitlines()[0] == "Travellers out: MEL → MAA, 20 Dec 2026: 3 adults, 1 child"
    assert held["notes"].endswith("Time preference: morning")


class TestRoundEight:
    def test_the_same_count_said_again_on_the_far_side_leaves_both_legs_to_check(self):
        """CodeRabbit #305, round 8: "1 child" read once (_said) left the earlier ", and" a place to part the legs, and
        the child went to one leg's group unasked."""
        lead = _split(out=(3, 1, 0), back=(2, 0, 0))
        _, out = _legs(lead, "Outbound 3 adults, and 1 child, and 2 adults and 1 child returning")
        assert [u["leg"] for u in out.groups["unclear"]] == ["out", "back"]
        assert _groups(out) == {"out": lg.Group(3, 1), "back": lg.Group(2)}       # as they were, to check
        # Control: a different count on the far side settles the boundary, as before.
        _, other = _legs(lead, "Outbound 3 adults, and 1 child, and 2 adults and 2 children returning")
        assert _groups(other) == {"out": lg.Group(3, 1), "back": lg.Group(2, 2)} and "unclear" not in other.groups

    def test_a_way_back_on_the_default_round_trip_needs_the_lead_to_show_it(self):
        """CodeRabbit #305, round 8: the column's default round trip kept after a failed write read as saved."""
        lead = {**_LEAD, "return_date": None, "passengers": 2, "children_count": 0}     # round_trip, nobody said it
        outcome = lg.merge(lead, lg.read("Return: 2 adults", lead))
        assert outcome.way_back and outcome.changed
        assert lg.landed(lead, outcome) is False                             # the default round trip: not saved
        said = {**lead, "trip_notes": {"trip_type_source": "client"}}
        assert lg.landed(said, outcome) is True                              # a round trip the client said
        assert lg.landed({**lead, "return_date": _BACK}, outcome) is True    # a way back with its date
        # Control: a multi-city trip takes no round trip from the write, and is not asked for one.
        assert lg.landed({**lead, "trip_type": "multi_city"}, outcome) is True
        assert lg.landed(lead, outcome, multi_city=True) is True


@freeze_time("2026-12-01")
@pytest.mark.asyncio
async def test_pipeline_a_time_preference_is_not_written_from_the_copy_read_before_the_write():
    """CodeRabbit #305, round 8: with the lead not read back, the time line went onto the notes read before the legs'
    write, and put the old lines back. Since round 9 the line's own writer reads the lead under its lock: the turn's
    read-back failing changes nothing."""
    update_lead = AsyncMock(return_value={"id": _LEAD["id"]})
    meta = {"summary_shown_at": "2026-12-01T00:40:00+00:00"}
    _, _, held = await _turn(_LEAD, "4 passengers for onward. Change the dates. Morning flights please", meta,
                             update_lead=update_lead, reads_back=False)
    assert not [c for c in update_lead.await_args_list if "notes" in c.args[1]]
    assert held["notes"].splitlines()[0] == "Travellers out: MEL → MAA, 20 Dec 2026: 3 adults, 1 child"
    assert held["notes"].endswith("Time preference: morning")


class TestRoundNine:
    @pytest.mark.asyncio
    async def test_the_time_line_waits_for_the_lead_s_lock_and_keeps_what_was_written_under_it(self):
        """CodeRabbit #305, round 9: the time line was read and written outside the lead's lock, and a write of the
        legs' lines between the two was put back."""
        import asyncio

        from app.services import lead_service

        held = {**_LEAD, "notes": "Chat: Type=x"}
        lock = lead_service.lead_lock("c-1")
        await lock.acquire()
        try:
            task = asyncio.ensure_future(_on_the_row(held, lead_service.note_time_preference, "c-1", "morning"))
            for _ in range(5):
                await asyncio.sleep(0)
            assert not task.done() and held["notes"] == "Chat: Type=x"            # waiting for the lock
            held["notes"] = "Travellers out: MEL → MAA: 2 adults\nChat: Type=x"   # another write, under the lock
        finally:
            lock.release()
        assert await task is True
        assert held["notes"] == "Travellers out: MEL → MAA: 2 adults\nChat: Type=x\nTime preference: morning"
        # Control: the line said already is not written twice.
        assert await _on_the_row(held, lead_service.note_time_preference, "c-1", "morning") is True
        assert held["notes"].count("Time preference: morning") == 1

    @pytest.mark.asyncio
    async def test_a_lead_not_read_under_the_lock_gets_no_line_and_is_counted(self):
        from app.services import lead_service

        failing = MagicMock()
        failing.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.side_effect = \
            RuntimeError("read failed")
        skipped = lead_service.LEAD_WRITE_HEALTH["time_preference_skipped"]
        with patch("app.db.supabase.get_client", return_value=failing), \
                patch("app.db.supabase._run_sync", side_effect=_run_now):
            assert await lead_service.note_time_preference("c-1", "morning") is False
        assert lead_service.LEAD_WRITE_HEALTH["time_preference_skipped"] == skipped + 1
        failing.table.return_value.update.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_time_line_the_database_took_no_row_for_is_counted_and_never_shown(self):
        """The update answered with no row: False, counted twice in /health (the skipped line and the lead write
        errors), and the open Trip card is not told of a line the lead does not hold."""
        from app.services import lead_service

        client = MagicMock()
        leads = client.table.return_value
        leads.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
            data=[{"id": "lead-1", "notes": "Chat: Type=x"}])
        leads.update.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
        skipped = lead_service.LEAD_WRITE_HEALTH["time_preference_skipped"]
        errors = lead_service.LEAD_WRITE_HEALTH["errors_since_boot"]
        with patch("app.db.supabase.get_client", return_value=client), \
                patch("app.db.supabase._run_sync", side_effect=_run_now), \
                patch("app.services.lead_service._tell_the_panel_lead", new=AsyncMock()) as told:
            assert await lead_service.note_time_preference("c-1", "morning") is False
        leads.update.assert_called_once_with({"notes": "Chat: Type=x\nTime preference: morning"})
        assert lead_service.LEAD_WRITE_HEALTH["time_preference_skipped"] == skipped + 1
        assert lead_service.LEAD_WRITE_HEALTH["errors_since_boot"] == errors + 1
        told.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_lead_row_under_the_lock_gets_no_line_and_is_counted(self):
        """The row the turn started with is gone by the time the lock is ours: nothing is written, and the line is
        counted as skipped, never as written."""
        from app.services import lead_service

        client = MagicMock()
        leads = client.table.return_value
        leads.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(data=[])
        skipped = lead_service.LEAD_WRITE_HEALTH["time_preference_skipped"]
        with patch("app.db.supabase.get_client", return_value=client), \
                patch("app.db.supabase._run_sync", side_effect=_run_now):
            assert await lead_service.note_time_preference("c-1", "morning") is False
        assert lead_service.LEAD_WRITE_HEALTH["time_preference_skipped"] == skipped + 1
        leads.update.assert_not_called()
