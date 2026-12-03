"""The trip type a lead holds stays until the client speaks of the trip's type.

#4113 (2 Dec 2026): a one-way Sydney → Osaka searched on Kayak. The opening said "one-way", the search's type was
written on the lead (#305), and on the client's "yes" to nearby dates the AI's extraction answered `round_trip`. The
merge took it, `update_lead_from_entities` marked it as the client's own word, and the lead went to the CRM as a
round trip with no return date. #3449 (21 Nov) the same on a one-way to Milan. Dates were already kept from the
tool on a message that speaks of no date (test_client_dates_kept.py); the trip type was not.
(Routes, dates and phrasings below are invented.)
"""

import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app import flags
from app.models.chat import VisitorInfo
from app.pipeline.entity_extractor import mentions_trip_type
from app.pipeline.generator import GeneratedResponse
from app.pipeline.orchestrator import _pipeline
from app.pipeline.slots import trip_type_held
from app.services import lead_service

_CID = "aaaaaaaa-bbbb-cccc-dddd-000000004113"
_CONV = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": {}}
_PAGE = {"source": "kayak", "trip_type": "one_way", "origin_code": "SYD", "destination_code": "OSA",
         "depart_date": "2027-03-17", "confirmed": False,
         "landed": ["origin_code", "destination_code", "departure_date", "passengers", "cabin_class", "trip_type"]}
# The lead as the search left it: one way, written with the route (proactive._seeds_trip_type).
_SEARCHED = {"id": "lead-ow", "conversation_id": _CID, "origin_code": "SYD", "destination_code": "KIX",
             "trip_type": "one_way", "departure_date": "2027-03-17", "return_date": None, "passengers": 2,
             "notes": "", "trip_notes": {"page_trip": dict(_PAGE)}}
# One the client said in their own words.
_SAID = {**_SEARCHED, "id": "lead-said", "trip_notes": {"trip_type_source": "client"}}
# One nobody gave a type: the column's default.
_DEFAULT = {**_SEARCHED, "id": "lead-default", "trip_type": "round_trip", "trip_notes": {}}
# The search's type did not land (a lead from before #305, or a page the trip is only about).
_NOT_LANDED = {**_SEARCHED, "id": "lead-old", "trip_type": "round_trip",
               "trip_notes": {"page_trip": {**_PAGE, "landed": ["origin_code", "destination_code"]}}}


@pytest.fixture(autouse=True)
def _clean():
    flags._reset_for_tests()
    before = lead_service.LEAD_WRITE_HEALTH["trip_type_kept"]
    yield
    lead_service.LEAD_WRITE_HEALTH["trip_type_kept"] = before
    flags._reset_for_tests()


class _StopAfterMerge(Exception):
    """Raised by the patched validate_response: the pipeline reached STEP 7."""


async def _merged(message: str, tool_entities: dict, lead: dict) -> dict:
    """Run the pipeline up to STEP 6.1 and return what the merge hands the lead ({} when nothing)."""
    from contextlib import ExitStack

    update = AsyncMock()
    with ExitStack() as stack:
        for target, value in (
            ("app.services.conversation_service.get_or_create_conversation", AsyncMock(return_value=dict(_CONV))),
            ("app.services.conversation_service.add_message", AsyncMock(return_value={"id": "m1"})),
            ("app.pipeline.orchestrator.db.get_recent_messages", AsyncMock(return_value=[])),
            ("app.services.moderation.moderate_message", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_conversation", AsyncMock()),
            ("app.pipeline.orchestrator.db.update_lead", AsyncMock()),
            ("app.pipeline.orchestrator.lead_service.get_or_create_lead", AsyncMock(return_value=dict(lead))),
            ("app.pipeline.orchestrator.lead_service.update_lead_from_entities", update),
        ):
            stack.enter_context(patch(target, new=value))
        stack.enter_context(patch("app.pipeline.intent.claude_classify", return_value=(None, 0.0)))
        stack.enter_context(patch("app.pipeline.orchestrator.validate_response",
                                  side_effect=_StopAfterMerge("stop after the merge")))
        stack.enter_context(patch(
            "app.pipeline.orchestrator.generate_response",
            return_value=GeneratedResponse(text="Speak soon!", model_used="sonnet", tool_entities=tool_entities),
        ))
        with pytest.raises(_StopAfterMerge):
            await _pipeline(_CID, message, "sales", VisitorInfo(name="Client"), None,
                            _persist_state={"ai_persisted": False})
    calls = [c.args[1] for c in update.await_args_list]
    return calls[-1] if calls else {}


def _kept() -> int:
    return lead_service.LEAD_WRITE_HEALTH["trip_type_kept"]


# #4113's own turns after the email, and others as bare: none speaks of the trip's type.
_SILENT = ["yes", "Check nearby dates", "a day or two either side works", "email", "sounds good",
           "2 adults, business please"]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", _SILENT)
async def test_a_message_that_does_not_speak_of_the_trip_type_keeps_the_one_way_the_search_gave(message):
    before = _kept()
    ents = await _merged(message, {"trip_type": "round_trip", "origin": "SYD", "destination": "KIX"}, _SEARCHED)
    assert ents.get("trip_type") is None, ents
    # Counted, and the rest of what the tool read still goes in.
    assert _kept() == before + 1
    assert ents.get("origin") in (None, "SYD") and ents.get("destination") in (None, "KIX")


@pytest.mark.asyncio
@pytest.mark.parametrize("message", _SILENT[:3])
async def test_it_keeps_the_type_the_client_said_too_and_a_round_trip_as_much_as_a_one_way(message):
    assert (await _merged(message, {"trip_type": "round_trip"}, _SAID)).get("trip_type") is None
    round_trip = {**_SAID, "trip_type": "round_trip", "return_date": "2027-03-30"}
    assert (await _merged(message, {"trip_type": "one_way"}, round_trip)).get("trip_type") is None
    # The same type read again is not the client saying it: nothing is written, so nothing is marked as their word.
    # Nor is it counted: the count is of the types the tool would have changed.
    before = _kept()
    assert (await _merged(message, {"trip_type": "one_way"}, _SEARCHED)).get("trip_type") is None
    assert (await _merged(message, {"trip_type": "One-Way"}, _SEARCHED)).get("trip_type") is None
    assert _kept() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("message,said", [
    ("actually make it a round trip", "round_trip"),
    ("we are returning on March 30", "round_trip"),
    ("we fly back on the 30th of March", "round_trip"),
    ("round trip please, back March 30", "round_trip"),
])
async def test_a_message_that_speaks_of_the_trip_type_changes_it(message, said):
    before = _kept()
    ents = await _merged(message, {"trip_type": said}, _SEARCHED)
    assert ents.get("trip_type") == said, ents
    assert _kept() == before


@pytest.mark.asyncio
async def test_a_one_way_said_over_a_round_trip_the_search_gave():
    searched_rt = {**_SEARCHED, "trip_type": "round_trip", "return_date": "2027-03-30",
                   "trip_notes": {"page_trip": {**_PAGE, "trip_type": "round_trip"}}}
    ents = await _merged("just one way, no return", {"trip_type": "one_way"}, searched_rt)
    assert ents.get("trip_type") == "one_way"


@pytest.mark.asyncio
@pytest.mark.parametrize("lead", [_DEFAULT, _NOT_LANDED])
async def test_the_branch_not_taken_a_type_nobody_gave_is_still_the_tools_to_fill(lead):
    """The column's default is nobody's word: the tool's reading fills it as it always did."""
    before = _kept()
    ents = await _merged("just me, in May", {"trip_type": "one_way"}, lead)
    assert ents.get("trip_type") == "one_way", ents
    assert _kept() == before


@pytest.mark.asyncio
async def test_the_tool_giving_no_trip_type_counts_nothing():
    before = _kept()
    ents = await _merged("yes", {"origin": "SYD", "destination": "KIX"}, _SEARCHED)
    assert ents.get("trip_type") is None
    assert _kept() == before


def test_what_speaks_of_the_trip_type():
    for text in ("one way", "one-way please", "round trip", "roundtrip", "return flight on the 30th",
                 "a return ticket please", "returning March 30", "we return in May", "coming back on the 4th",
                 "we fly back in June", "the way back is flexible", "there and back", "both ways in business",
                 "back on March 30", "back by the 5th", "back home on Friday", "going back on the 12th",
                 "going back home after that", "no return needed", "not coming back"):
        assert mentions_trip_type(text), text
    for text in ("yes", "Check nearby dates", "a day or two either side works", "either side is fine", "email",
                 "March 17 is fixed", "2 adults", "sounds good", "call me back", "I'll get back to you",
                 "back to the question, how much is it?", "", None):
        assert not mentions_trip_type(text), text


def test_a_return_or_a_back_that_is_no_way_back_does_not_speak_of_it():
    """CodeRabbit #312: an address the client typed, and words that only look like a way back."""
    for text in ("Email: return@example.com", "ow@example.com", "write to single.rt@example.com",
                 "see https://example.com/return-flights", "we are back on track", "back on the phone with them",
                 "going back to the price question", "let's go back to what you said", "what is your return policy?",
                 "I am a returning customer", "can you return my call", "point of no return",
                 "what do I get in return"):
        assert not mentions_trip_type(text), text
    # The client's own words beside an address still count.
    assert mentions_trip_type("round trip please, write to return@example.com")
    assert mentions_trip_type("what is your return policy? and make it one way")


def test_the_other_languages_speak_of_it_too():
    """CodeRabbit #312: the extractor reads only English, so the AI's reading is all such a message gets."""
    for text in ("ida y vuelta, por favor", "solo ida", "sólo de ida", "solamente ida", "volvemos el 30 de marzo",
                 "el regreso es flexible", "aller-retour s'il vous plaît", "aller simple", "le retour le 30 mars",
                 "ida e volta", "só ida", "somente ida", "a volta é dia 30", "andata e ritorno", "solo andata",
                 "hin und zurück", "nur Hinflug", "Rückflug am 30. März",
                 # The two halves joined by a word or a sign (CodeRabbit #313, round 2).
                 "aller et retour", "aller retour", "aller/retour", "ida/vuelta", "ida + vuelta", "andata/ritorno",
                 "hin/zurück"):
        assert mentions_trip_type(text), text
    for text in ("sí", "correo", "oui", "merci", "sim", "obrigado", "ja", "danke", "2 adultos", "marzo 17"):
        assert not mentions_trip_type(text), text


# CodeRabbit #313: in the other languages a word for coming back counts with the trip around it, as "back" does in
# English. These have it: the leg itself, a day beside the word, or home.
_BACK_WITH_THE_TRIP = [
    "on revient le 30 mars", "nous rentrons en mai", "volvemos a casa el 20", "regreso en julio",
    "volvemos a Buenos Aires el 20 de marzo", "necesito también la vuelta", "sin regreso", "sans retour",
    "avec retour le 5", "vuelo de vuelta", "date de retour", "billet retour", "voltamos dia 20", "com volta dia 20",
    "data de retorno", "ritorno il 5 maggio", "al ritorno in business", "zurück am 5. Mai", "viaje redondo",
    "redondo", "ida solamente", "un aller pour Paris", "seulement l'aller", "pas de retour", "Retour: 30 mars",
    "vuelta - 30 de marzo", "el 30 regresamos", "le 30 on revient", "dia 20 voltamos", "volvemos el lunes",
    "on revient dimanche", "volvemos a casa", "on rentre à la maison", "voltamos para casa", "torniamo a casa",
    # A place that only begins like a verb, and being back in a city on a day.
    "volver a Veracruz el 20", "voltar a Verona dia 5", "je serai de retour à Paris le 5",
    # A day beside a word that only begins like a unit of time ("segunda", "según").
    "voltamos dia 5 segunda-feira", "volvemos el 5 según el plan",
]
# These do not: the verb alone, a thing done again, a reply, "around", a count of minutes, "once".
_BACK_WITHOUT_THE_TRIP = [
    "Je voudrais revenir sur le prix", "Je voudrais revenir sur le prix du 5 mars", "¿Puede volver a llamar mañana?",
    "¿Puede volver a llamar el 5?", "volver a hablar el lunes", "vuelva a intentarlo por favor",
    "le regreso la llamada el 5", "je reviens vers vous le 5", "de retour au bureau lundi", "merci en retour",
    "j'attends votre retour", "merci pour votre retour rapide", "retour d'information",
    "pode voltar a ligar amanhã?", "pode voltar a ligar dia 5?", "aguardo retorno até dia 20",
    "obrigado pelo retorno", "en torno al 20 de marzo", "quero viajar por volta do dia 20 de março",
    "vuelvo en 5 minutos", "dame 5 minutos y vuelvo", "je reviens dans 5 minutes", "torno tra 5 minuti",
    "torno subito", "una volta sola", "questa volta il 5 maggio", "volver", "revenir", "voltar", "retour",
    "Volvo 2020", "flight to Redondo Beach", "je veux juste aller à Paris le 5",
    "vuelvo en 5 min", "vuelvo en 2 horas", "je reviens dans 2 heures", "torno tra 2 ore", "in 5 Minuten zurück",
]


def test_a_way_back_in_another_language_counts_with_the_trip_around_it():
    for text in _BACK_WITH_THE_TRIP:
        assert mentions_trip_type(text), text
    for text in _BACK_WITHOUT_THE_TRIP:
        assert not mentions_trip_type(text), text


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["Je voudrais revenir sur le prix", "¿Puede volver a llamar mañana?",
                                     "j'attends votre retour", "vuelvo en 5 minutos"])
async def test_a_coming_back_that_is_no_way_back_keeps_the_one_way_the_search_gave(message):
    """The finding itself: the AI reads a round trip into such a message, and the lead keeps its one way."""
    before = _kept()
    ents = await _merged(message, {"trip_type": "round_trip"}, _SEARCHED)
    assert ents.get("trip_type") is None, ents
    assert _kept() == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["on revient le 30 mars", "volvemos a casa el 20", "necesito también la vuelta"])
async def test_a_way_back_with_the_trip_around_it_changes_the_one_way_the_search_gave(message):
    """The message that does speak of it: the AI's round trip goes in, and nothing is counted as kept."""
    before = _kept()
    ents = await _merged(message, {"trip_type": "round_trip"}, _SEARCHED)
    assert ents.get("trip_type") == "round_trip", ents
    assert _kept() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("message,said", [
    ("ida y vuelta, por favor", "round_trip"),
    ("aller-retour s'il vous plaît", "round_trip"),
    ("ida e volta", "round_trip"),
    ("finalement ce sera un aller et retour", "round_trip"),
    ("mejor ida/vuelta", "round_trip"),
])
async def test_a_round_trip_said_in_another_language_changes_the_one_way_the_search_gave(message, said):
    before = _kept()
    ents = await _merged(message, {"trip_type": said}, _SEARCHED)
    assert ents.get("trip_type") == said, ents
    assert _kept() == before


@pytest.mark.asyncio
async def test_a_one_way_said_in_spanish_over_a_round_trip():
    held = {**_SAID, "trip_type": "round_trip", "return_date": "2027-03-30"}
    assert (await _merged("solo ida", {"trip_type": "one_way"}, held)).get("trip_type") == "one_way"


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["Email: return@example.com", "we are back on track"])
async def test_an_address_or_a_figure_of_speech_keeps_the_trip_type(message):
    ents = await _merged(message, {"trip_type": "round_trip"}, _SEARCHED)
    assert ents.get("trip_type") is None, ents


def test_which_leads_hold_a_trip_type_somebody_gave():
    assert trip_type_held(_SEARCHED) is True
    assert trip_type_held(_SAID) is True
    assert trip_type_held(_DEFAULT) is False
    assert trip_type_held(_NOT_LANDED) is False
    # A lead without the notes column, or with notes of another shape: nobody's word.
    assert trip_type_held({"trip_type": "round_trip"}) is False
    assert trip_type_held({"trip_type": "one_way", "trip_notes": None}) is False
    assert trip_type_held({"trip_type": "one_way", "trip_notes": {"page_trip": {"landed": "trip_type"}}}) is False
    assert trip_type_held(None) is False


def test_the_kept_types_are_counted_where_health_reads_them():
    assert "trip_type_kept" in lead_service.LEAD_WRITE_HEALTH
