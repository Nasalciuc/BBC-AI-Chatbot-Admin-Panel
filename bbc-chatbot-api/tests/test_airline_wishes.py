"""The airline a client asks for is kept (0.1 of the tracking list, 8 Dec 2026).

Of the 70 chats of 9 Nov - 8 Dec 2026 whose client named an airline, 62 kept none on the lead: the reader took an
airline only beside "prefer", "love" or "never". Clients name it alone, as the answer to "any airline in mind?"
("Delta"), with "only" ("Turkish airlines only"), as the way to fly ("tickets on Turkish Airlines", "via Cathay
Pacific or American Airlines"), by its cabin's name ("United Polaris", "Delta One"), or by a name the list did not
have ("Korean air", "malaysia airlines", "Copa"). One refused an airline it was asked for ("no more than 20 hours -
United, first"). The phrasings below are shaped like the month's; none is copied from a chat.
"""

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.pipeline.entity_extractor import area_named, extract_entities, places_named
from app.pipeline.entity_extractor import settle_airlines
from app.services.lead_service import build_chat_context_line, signals_from_entities


def _wish(text: str):
    e = extract_entities(text)
    return e.airline_preference, e.airline_avoid


class _Res:
    def __init__(self, data):
        self.data = data


class _Table:
    """One table as the Supabase client is called: select or update, then execute. An update is recorded when it is
    executed, never when it is only built, so a write the code builds and never sends is no write (CodeRabbit #321)."""

    def __init__(self, rows):
        self.rows, self.updates, self._op, self._payload = rows, [], None, None
        # the filters each executed update was sent with, in the order of `updates`, so a test can check which row it
        # targets: an update sent to another lead's id would else record the same payload (CodeRabbit #321)
        self.targets, self._where = [], []

    def select(self, *_a, **_k):
        self._op, self._where = "select", []
        return self

    def update(self, payload):
        self._op, self._payload, self._where = "update", payload, []
        return self

    def eq(self, column, value):
        self._where.append((column, value))
        return self

    def limit(self, *_a, **_k):
        return self

    def execute(self):
        if self._op == "update":
            self.updates.append(self._payload)
            self.targets.append(list(self._where))
            return _Res([])
        # a select gives the rows its filters name, as the table would: a lookup of another conversation's lead finds
        # that lead, and the update targets then show it (CodeRabbit #321)
        return _Res([dict(r) for r in self.rows if all(r.get(column) == value for column, value in self._where)])


async def _signals_after(stored: dict, text: str) -> dict:
    """The lead's intent_signals once the airlines `text` says are written over `stored`, as a chat turn writes them
    (lead_service.update_lead_from_entities), which must report the write saved."""
    e = extract_entities(text)
    entities = {k: v for k, v in (("airline_preference", e.airline_preference), ("airline_avoid", e.airline_avoid))
                if v}
    return (await _lead_after(stored, entities))["intent_signals"]


async def _lead_after(stored: dict, entities: dict, notes=None, keep_written: bool = False,
                      fields: dict | None = None, sent: list | None = None) -> dict:
    """The lead's intent_signals and notes once a chat turn's `entities` are written over `stored` (and `notes`)
    (lead_service.update_lead_from_entities), which must report the write saved. Another conversation's lead comes
    first in the table, so a lookup that is not of this conversation finds that one (CodeRabbit #321). The line the
    service last wrote, which the signals keep for the notes (chat_line_written, CodeRabbit #321, round 50), is left
    out of the signals given back unless `keep_written`: what the airlines read gave them is what these tests check.
    `fields`, the lead's other stored columns; the updates sent to the lead are added to `sent`."""
    from app.db import supabase as db
    from app.services import lead_service

    lead = {"id": "L1", "conversation_id": "c1", "score": 10, "intent_signals": dict(stored), "notes": notes,
            **(fields or {})}
    other = {"id": "L2", "conversation_id": "c2", "score": 10, "intent_signals": {}, "notes": None}
    tables = {"leads": _Table([other, lead]), "conversations": _Table([{"id": "c1"}])}
    client = MagicMock()
    client.table.side_effect = lambda name: tables[name]

    async def _sync(fn, *_a, **_k):
        return fn()

    with patch.object(db, "get_client", return_value=client), patch.object(db, "_run_sync", _sync):
        saved = await lead_service.update_lead_from_entities("c1", entities)
    assert saved is True
    # every write to the leads went to this conversation's lead, by its id (CodeRabbit #321)
    assert tables["leads"].targets and all(t == [("id", "L1")] for t in tables["leads"].targets)
    written = [u["intent_signals"] for u in tables["leads"].updates if "intent_signals" in u]
    noted = [u["notes"] for u in tables["leads"].updates if "notes" in u]
    signals = written[-1] if written else stored
    if not keep_written:
        signals = {k: v for k, v in signals.items() if k != "chat_line_written"}
    if sent is not None:
        sent.extend(tables["leads"].updates)
    return {"intent_signals": signals, "notes": noted[-1] if noted else notes}


class TestTheAirlineAskedFor:
    @pytest.mark.parametrize("text, preferred", [
        # Alone: the answer to "any airline in mind?", or a choice said on its own.
        ("Delta", "Delta"),
        ("Delta.", "Delta"),
        ("emirates", "Emirates"),
        ("British airways", "British Airways"),
        ("United airline", "United"),
        ("Emirates or Qatar airways", "Emirates or Qatar Airways"),
        ("Qatar or Turkish", "Qatar or Turkish"),
        ("Delta or United?", "Delta or United"),
        ("KLM, Turkish, Air Canada, or British Airways. And a lie-flat seat is a must.",
         "KLM or Turkish or Air Canada or British Airways"),
        ("Direct, Air France, business class", "Air France"),
        ("Delta or United but open to the best quote", "Delta or United"),
        ("United airlines, flexible dates next spring", "United"),
        # With "only".
        ("Turkish airlines only", "Turkish Airlines"),
        ("UNITED ONLY", "United"),
        ("I need united only", "United"),
        ("Air Canada only. Direct flights only", "Air Canada"),
        # As the way to fly.
        ("Fly Emirates", "Emirates"),
        ("Can I fly Alaska Airlines", "Alaska Airlines"),
        ("Looking for 2 business class tickets on Turkish Airlines from Miami to Istanbul", "Turkish Airlines"),
        ("The business class cabin with Cathay Pacific is the one we want", "Cathay Pacific"),
        ("Back in late February via Cathay Pacific or American Airlines with one stop",
         "Cathay Pacific or American Airlines"),
        ("I usually fly through Copa", "Copa"),
        ("I need pricing on Qatar Airlines from Houston", "Qatar"),
        ("Please check options for United Airlines", "United"),
        # By the cabin's name, or with words after it.
        ("Interested in your advertised United Polaris fare", "United"),
        ("Yes; interested in the Delta One quote on your website", "Delta"),
        ("Air France direct", "Air France"),
        ("Air Canada is one option but open to others", "Air Canada"),
        ("Turkish will be good, if possible", "Turkish"),
        ("At the moment, TAP seems to be the frontrunner", "TAP"),
        ("non stop or 1 stop, no more than 20 hours - United, first then open to other airlines", "United"),
        # Names the list did not have, and the spellings typed.
        ("Korean air", "Korean Air"),
        ("malaysia airlines", "Malaysia Airlines"),
        ("Qatar airways or ethihad", "Qatar Airways or Etihad"),
        ("ANA", "ANA"),
        # CodeRabbit #321: "was", "were" and "had" as the help of a wish tell of no flight had.
        ("I was wondering about flights on Delta", "Delta"),
        ("We were hoping to fly Emirates", "Emirates"),
        ("I had been looking at options for Qatar", "Qatar"),
        # CodeRabbit #321: "going" is the help of a wish only before "to".
        ("We were going to fly Emirates", "Emirates"),
        # A clause hung on the names that tells of no past, nor of a flight: a "was" there tells of the airline.
        ("Delta One, which is what we want", "Delta"),
        ("Delta One, which was advertised on your site, is what I want", "Delta"),
        # CodeRabbit #321: a request put as a question stays one; so does a choice asked about, its names alone in
        # their clause.
        ("Can I fly Alaska Airlines?", "Alaska Airlines"),
        ("What's the price on Qatar?", "Qatar"),
        ("How much is business class on Qatar?", "Qatar"),
        # ... and so do the flights a "what" or "which" asks for, a ticket, what is left, a price asked after the
        # names.
        ("What flights do you have on Emirates?", "Emirates"),
        ("Which business class flights on Qatar are cheapest?", "Qatar"),
        ("Which flights on Emirates have lie-flat seats?", "Emirates"),
        ("What tickets do you have on Emirates?", "Emirates"),
        ("What seats are left on Emirates?", "Emirates"),
        ("What does a flight on Emirates cost?", "Emirates"),
        ("Which is better, Emirates or Qatar?", "Emirates or Qatar"),
        ("What baggage allowance comes with Emirates? I want to fly Emirates", "Emirates"),
        # CodeRabbit #321: without its "?" a request put as a question stays one; a question word before its subject,
        # or before "a", starts a clause, not a question; and "!" ends no question.
        ("What does a flight on Emirates cost", "Emirates"),
        ("What flights do you have on Emirates", "Emirates"),
        ("How do I book Emirates", "Emirates"),
        ("When we travel we always go with Emirates", "Emirates"),
        ("Where we go doesn't matter, as long as it's on Emirates", "Emirates"),
        ("What a flight with Emirates.", "Emirates"),
        ("How lovely the lounges are with Emirates!", "Emirates"),
        # Control: a negation that does not head the request refuses nothing, nor one a comma ends.
        ("I don't mind flying Emirates", "Emirates"),
        ("I don't care which airline, maybe Emirates", "Emirates"),
        ("I don't mind flying business class on Emirates", "Emirates"),
        ("I don't want to fly economy, Emirates is fine", "Emirates"),
        # CodeRabbit #321: "do not" reads as "don't" does, and a negation ends at an "and".
        ("I do not mind flying Emirates", "Emirates"),
        ("I do not care which airline, maybe Emirates", "Emirates"),
        ("I can't fly tomorrow and want tickets on Emirates", "Emirates"),
        ("I can't fly tomorrow and would rather fly Qatar", "Qatar"),
        ("I don't want to fly economy and want business on Emirates", "Emirates"),
        # CodeRabbit #321: "interested in" after the "and" is a new request, with its subject or not; so is a flight
        # verb said with its own subject or modal.
        ("I can't fly tomorrow and I am interested in Emirates", "Emirates"),
        ("I can't fly tomorrow and I'm interested in Emirates", "Emirates"),
        ("We can't fly Monday and we are interested in Qatar", "Qatar"),
        ("I can't fly tomorrow and am interested in Emirates", "Emirates"),
        ("I can't fly tomorrow and I'd rather fly Qatar", "Qatar"),
        ("I can't fly tomorrow and will fly Emirates", "Emirates"),
        # CodeRabbit #321: ... and a flight planned with its subject or modal, "be able to" as well.
        ("I can't fly tomorrow and will be flying with Emirates", "Emirates"),
        ("I can't fly tomorrow and I'll be flying Emirates", "Emirates"),
        ("I can't fly tomorrow and would be flying Qatar", "Qatar"),
        ("I can't fly tomorrow and will be able to fly Emirates on Friday", "Emirates"),
        # CodeRabbit #321: ... and "wanna", as "want".
        ("I can't fly tomorrow and I wanna fly Emirates", "Emirates"),
        ("I can't fly tomorrow and wanna fly Qatar", "Qatar"),
        # CodeRabbit #321: ... and a booking said with its subject or modal, as a flight is.
        ("I can't fly tomorrow and I'll be booking Emirates", "Emirates"),
        ("I can't fly tomorrow and will be booking Qatar", "Qatar"),
        # ... and the same words without the negation still ask for the airline.
        ("I wanna fly Emirates", "Emirates"),
        ("We will be flying with Spirit", "Spirit"),
        ("We will be able to fly Emirates", "Emirates"),
        # CodeRabbit #321: a request made of the agent after the "and" is a new one, and a booking verb asks for the
        # airline it names, as "fly" does.
        ("I can't fly to Dubai and please book Emirates to London instead", "Emirates"),
        ("I can't fly to Dubai and kindly book Emirates", "Emirates"),
        ("I can't fly to Dubai and could you book Emirates instead", "Emirates"),
        ("I don't want to fly to Dubai and let's book Emirates to London", "Emirates"),
        ("Please book Emirates", "Emirates"),
        ("Can you book Emirates for us?", "Emirates"),
        # CodeRabbit #321: "can" or "could" with its own subject after the "and" starts a new request.
        ("I can't fly tomorrow and I can book Emirates", "Emirates"),
        ("I can't fly tomorrow and we could book Emirates", "Emirates"),
        # Control (CodeRabbit #321): a question that starts with its verb and names no service asks for the airline.
        ("Do you have flights on Emirates?", "Emirates"),
        ("Can we get lounge access and book Emirates?", "Emirates"),
        # Control (CodeRabbit #321): a flight had is read in the names' clause, so a wish in a long clause, or after a
        # comma, still asks.
        ("We flew from New York to London in business class and want to fly with Delta", "Delta"),
        ("Our family of four would like to fly from New York to Paris in business class with Delta", "Delta"),
        ("We booked the hotel already, now looking for business class seats with Emirates", "Emirates"),
        # CodeRabbit #321: a flight had told before a request made now says why it is made, so the request still asks.
        ("My flight was cancelled so please book a new business class ticket on Emirates", "Emirates"),
        ("Our flight was cancelled so please book Emirates", "Emirates"),
        ("We flew Delta last time so please book Emirates", "Emirates"),
        ("My flight was cancelled so I need a new ticket on Emirates", "Emirates"),
        # Control (CodeRabbit #321): "do not" before a verb that is no wish, flight or choice refuses nothing, as
        # "don't" there does, and "need" before "to" says what is not required.
        ("It does not matter, Emirates or Qatar", "Emirates or Qatar"),
        ("I do not have a preference, maybe Emirates", "Emirates"),
        ("I don't need to fly Emirates", "Emirates"),
        # Control (CodeRabbit #321): an "and" before other words than a cabin's name still ends a flight had, so a
        # request after it asks, and a wish for two cabins asks.
        ("We flew economy and now want business on Delta", "Delta"),
        ("We flew business and want first class with Delta", "Delta"),
        ("We want business and first class with Delta", "Delta"),
        ("Fly Delta", "Delta"),
        # Control (CodeRabbit #321): availability, a price or the options asked of a flight, a ticket or a cabin, or
        # named before a service, ask for the airline.
        ("Is business class available on Emirates?", "Emirates"),
        ("Are flights available on Emirates?", "Emirates"),
        ("Is there availability on Emirates?", "Emirates"),
        ("Is business class with Wi-Fi available on Emirates?", "Emirates"),
        ("How much is a business class ticket with lounge access on Qatar?", "Qatar"),
        ("What are my options on Emirates?", "Emirates"),
        # Control (CodeRabbit #321): a request after the "and" is no second place of the trip, so it asks, and so does a
        # clause that goes on with words not of the trip, or an "and" after words that are no place of it.
        ("We flew to Dubai and want to fly with Emirates", "Emirates"),
        ("We flew to Dubai and now want to fly with Emirates", "Emirates"),
        ("We flew to London and need seats on Delta", "Delta"),
        ("We flew to Dubai and are looking for seats on Emirates", "Emirates"),
        ("Our flight was cancelled and new seats on Emirates", "Emirates"),
        # Control (CodeRabbit #321): a flight asked of the agent after a flight had still asks.
        ("We flew with Delta, so could you find us seats on Emirates", "Emirates"),
        # Control (CodeRabbit #321): a service named after the names, beside flights or a booking asked for, asks.
        ("Do you have flights on Emirates with Wi-Fi?", "Emirates"),
        ("Can you get me on Emirates in business with Wi-Fi?", "Emirates"),
        # ... also with the request the client's own, no flight asked of the agent (_AIRLINE_PUT_ON_RE): the cabin
        # between the names and the service still says the question is about the flight (CodeRabbit #321)
        ("Can I go with Emirates in business with Wi-Fi?", "Emirates"),
        ("Could we go on Emirates in business with Wi-Fi?", "Emirates"),
        ("Can I book Emirates and get Wi-Fi?", "Emirates"),
        # CodeRabbit #321: an adverb or a verb after the "and" starts a clause of its own, no place of the trip.
        ("We flew to Dubai and now fly on Emirates", "Emirates"),
        ("We flew to London and also fly with Delta", "Delta"),
        # ... "now" being no place word at all, since "I can't fly to Dubai now with Emirates": the adverbs the place
        # words take are caught by the "and" alone (CodeRabbit #321).
        ("We flew to Dubai and also fly on Emirates", "Emirates"),
        ("We flew to Dubai and still fly on Emirates", "Emirates"),
        # ... nor are words a joining word does not follow, nor a request made of the agent (CodeRabbit #321).
        ("We flew to Dubai and found great seats on Emirates", "Emirates"),
        ("We flew to Dubai and please with Emirates this time", "Emirates"),
        ("We flew to Dubai and kindly with Emirates this time", "Emirates"),
        # CodeRabbit #321: after a request made now, a clause hung on the names tells which flight is asked for.
        ("Please book Delta One, which we flew last time", "Delta"),
        ("Could you book Emirates, which we flew last year?", "Emirates"),
        # Control (CodeRabbit #321): tickets asked for, not what a ticket includes.
        ("Do you have tickets on Emirates with Wi-Fi?", "Emirates"),
        # Controls (CodeRabbit #321): a request now beside a habit past; a ticket asked for that holds the service.
        ("Please book Emirates", "Emirates"),
        ("I used to fly Delta, please book Emirates this time", "Emirates"),
        ("We always fly with Delta", "Delta"),
        ("Can I book a ticket on Emirates that includes Wi-Fi?", "Emirates"),
        # CodeRabbit #321: a request after "and then" is a request of its own, the negation before ends at the "and".
        ("We won't book and then please fly Emirates", "Emirates"),
        ("I can't fly tomorrow and then want tickets on Emirates", "Emirates"),
        # Controls (CodeRabbit #321): a habit said now, with adverbs in a row; a wish now after a habit past; spaces in
        # a row before a request of its own; a flight asked for in the clause that names the service.
        ("We almost always fly with Delta", "Delta"),
        ("I used to have miles with Delta but now prefer Emirates", "Emirates"),
        ("We won't book and  then please fly Emirates", "Emirates"),
        ("Can I fly on Emirates and get Wi-Fi?", "Emirates"),
        ("When flying, we always go with Emirates", "Emirates"),
        # CodeRabbit #321: a ticket or seat asked for before the names, whatever it includes after them.
        ("Can I get a ticket on Emirates including Wi-Fi?", "Emirates"),
        ("Could you get me a ticket on Emirates including Wi-Fi?", "Emirates"),
        # ... with the other verbs of getting, or a "still", which a request made now does not take (_AIRLINE_GET_RE)
        # (CodeRabbit #321)
        ("Can I have a ticket on Emirates including Wi-Fi?", "Emirates"),
        ("Could we buy a seat on Emirates including lounge access?", "Emirates"),
        ("Can I still get a ticket on Emirates including Wi-Fi?", "Emirates"),
        ("Can we book a seat on Qatar including lounge access?", "Qatar"),
        # CodeRabbit #321: a request made now, its words after the names telling which flight is asked for.
        ("Please book Emirates for the same route we flew last time", "Emirates"),
        ("Could you book Emirates for the route we flew last year?", "Emirates"),
        # Control (CodeRabbit #321): a habit said now, with a cabin between the word of a wish and the names.
        ("We almost always fly business class with Delta", "Delta"),
        # CodeRabbit #321: the preposition said again after "or" keeps the second airline in the request.
        ("I'd like to fly with Emirates or with Qatar", "Emirates or Qatar"),
        # ... and so does another carrier's preposition (CodeRabbit #321).
        ("I'd like to fly with Emirates or on Qatar", "Emirates or Qatar"),
        ("I'd like to fly with Emirates or maybe on Qatar", "Emirates or Qatar"),
        # Controls (CodeRabbit #321): a wish said now after a habit past; a request governs the names after a flight
        # had; a statement of a wish, about a service or not; a ticket asked for with an adverb before "including".
        ("We prefer to fly with Delta", "Delta"),
        ("We used to fly United but now we prefer to fly with Delta", "Delta"),
        ("Our flight was cancelled so please book Delta", "Delta"),
        ("I like Qatar", "Qatar"),
        ("I like the food on Qatar", "Qatar"),
        ("Can I get a ticket on Emirates also including Wi-Fi?", "Emirates"),
        # CodeRabbit #321: a "so" before a new request ends the negation before it.
        ("I can't fly tomorrow so please book Emirates for Friday", "Emirates"),
        # Controls (CodeRabbit #321): flights asked for; a flight booked beside a service asked for apart.
        ("Are seats available on Emirates?", "Emirates"),
        ("Please check flights on Delta One", "Delta"),
        ("Can I book Emirates and get Wi-Fi?", "Emirates"),
        ("Can I book Emirates with lounge access?", "Emirates"),
        # Controls (CodeRabbit #321): a booking asked for, not one asked about; a ticket asked to get, and flights
        # asked to check.
        ("How do I book Emirates?", "Emirates"),
        # Control (CodeRabbit #321): a "did" with its object, then a wish joined by "and", wishes.
        ("I did my research and prefer Emirates", "Emirates"),
        ("Could you get me a ticket on Emirates including Wi-Fi?", "Emirates"),
        ("Could you check flights on Emirates?", "Emirates"),
        # Controls (CodeRabbit #321): a flight asked for with a service, in a question that starts with "how"; a wish
        # said now, with no "used to".
        ("How do I book Emirates with lounge access?", "Emirates"),
        ("We want to fly with Delta", "Delta"),
        # CodeRabbit #321: a fare's terms tell of no flight had: refundable, cancellable, free cancellation.
        ("Please book a refundable round-trip business class ticket from New York to London on Emirates", "Emirates"),
        ("Please book a non-refundable business class ticket on Emirates", "Emirates"),
        ("Please book a cancellable business class fare on Emirates", "Emirates"),
        ("Please book a cancelable business class fare on Emirates", "Emirates"),
        ("I want a ticket with free cancellation on Emirates", "Emirates"),
        ("Please book a fare with flexible cancellation on Emirates", "Emirates"),
        ("Book me on Emirates with cancellation cover", "Emirates"),
        ("Book Emirates business class with refund terms", "Emirates"),
        # Controls (CodeRabbit #321): a flight asked for beside a service, in a question that books both or the flight.
        ("Can I book lounge access and a flight on Emirates?", "Emirates"),
        ("Can I book a flight on Emirates with lounge access?", "Emirates"),
        # CodeRabbit #321: a "now" before a wish after the "and" starts a new request, as a "then" does.
        ("I can't fly tomorrow and now prefer Emirates", "Emirates"),
        ("I can't fly tomorrow and now I prefer Emirates", "Emirates"),
        ("I can't fly tomorrow and I now prefer Emirates", "Emirates"),
        # Controls (CodeRabbit #321): a flight asked for with "can", "reserve" asked as "book" is, a lounge before the
        # airline asked for, and "through" said again in a list asked for.
        ("Can we fly with Emirates?", "Emirates"),
        ("Please reserve seats on Emirates", "Emirates"),
        ("Can I get lounge access and book Emirates?", "Emirates"),
        ("Please book through Emirates or through Qatar", "Emirates or Qatar"),
        # ... with two spaces after the first "through" too (CodeRabbit #321)
        ("Please book through  Emirates or through Qatar", "Emirates or Qatar"),
        # Controls (CodeRabbit #321): checked baggage booked with a flight; the words of a name the names do not take
        # ("Air Lines") join the list as the name does.
        ("Can I book checked baggage and a flight on Emirates?", "Emirates"),
        ("Fly Delta Air Lines or Qatar", "Delta or Qatar"),
        # CodeRabbit #321: a service word said of the seats after the name is the seats', a flight asked for; the
        # service alone after the name is still asked about ("Can I book Emirates lounge access?", below).
        ("Can I book Emirates lie-flat seats?", "Emirates"),
        ("How do I book Qatar lie-flat seats?", "Qatar"),
        # ... also joined to the seats by a hyphen, a non-breaking one too (\u2011)
        ("Can I book Emirates lie-flat-seats?", "Emirates"),
        ("Can I book Emirates lie\u2011flat\u2011seats?", "Emirates"),
        # CodeRabbit #321: "reserve" right before the names asks for the airline, as "book" does.
        ("Please reserve Emirates", "Emirates"),
        ("We are reserving Emirates", "Emirates"),
        # CodeRabbit #321: "reserve" after a negated flight starts a new request, as "book" does there.
        ("I can't fly tomorrow so I'll reserve seats on Emirates", "Emirates"),
        ("I can't fly tomorrow so I'm reserving seats on Emirates", "Emirates"),
        # Controls (CodeRabbit #321): a service that can be what the seats or the flight are keeps the flight asked for
        # (the lounge's seats do not, below).
        ("Can I book Emirates Wi-Fi flights?", "Emirates"),
        ("Can I book Emirates legroom seats?", "Emirates"),
        # CodeRabbit #321: "reserve" in a question asks for the airline, as "book" does.
        ("How do I reserve Emirates?", "Emirates"),
        ("Can I reserve Emirates for March?", "Emirates"),
        # Controls (CodeRabbit #321): a booking command with the service after "with", or a service the seats are,
        # still asks for the airline (a service of the names alone does not, below); adverbs after "can we" keep the
        # wish (after "did you" they tell of a flight had, below).
        ("Please book Emirates with lounge access", "Emirates"),
        ("Please book Emirates lie-flat seats", "Emirates"),
        ("Can we really fly with Emirates?", "Emirates"),
        # Control (CodeRabbit #321): the same question with the service after "with" keeps the wish for the airline.
        ("Why do I prefer Emirates with lounge access?", "Emirates"),
        # Control (CodeRabbit #321): a carrier's words said on one line are its name.
        ("I'd like to fly with China Southern", "China Southern"),
        # Control (CodeRabbit #321): a tab between the words of a name is a space, as before; only line breaks end it.
        ("I'd like to fly with China\tSouthern", "China Southern"),
        # CodeRabbit #321: a booking of a flight on the airline, an article before the names.
        ("Please book an Emirates flight", "Emirates"),
        # ... a cabin between the names and the flight (CodeRabbit #321, round 38: on 770e43f no airline was kept)
        ("Please book an Emirates business class ticket", "Emirates"),
        ("Please book an Emirates business-class ticket", "Emirates"),
        ("Book a Delta premium economy seat", "Delta"),
        ("Please reserve a Qatar first class fare", "Qatar"),
        # Controls (CodeRabbit #321): a booking of a service and of a flight, or a second booking of the airline itself,
        # asks for the airline, as a wish to book a flight on it does; the same preference of a service outside a
        # question wishes, as "I like Qatar" does.
        ("Please book lounge access and a flight on Emirates", "Emirates"),
        ("Please book lounge access and book Emirates", "Emirates"),
        # Controls (CodeRabbit #321, round 41): a booking of a hotel leaves a flight or the airline booked beside it
        # asked for, and a third booking of the airline itself, or a request to fly it, asks for it.
        ("Please book a hotel and a flight on Emirates", "Emirates"),
        ("Please book a hotel and book Emirates", "Emirates"),
        ("Please book a hotel and book lounge access and book Emirates", "Emirates"),
        ("Please book a hotel and fly Emirates", "Emirates"),
        # CodeRabbit #321 (round 42): "one" before "reserved" is a number of seats asked for, as "two" is; and a "for"
        # that a verb of a search governs is that verb's, not a service's: the flight looked for is asked for.
        ("Can I get one reserved seat on Emirates?", "Emirates"),
        ("Can I book lounge access and look for a flight on Emirates?", "Emirates"),
        ("We're looking for a flight on Emirates", "Emirates"),
        # ... each verb of a search, in each form the pattern names: one left out reads its "for a flight" as the
        # lounge's again ("looking for" asks for a flight on its own as well)
        ("Book lounge access and look for a flight on Emirates", "Emirates"),
        ("Book lounge access and he looks for a flight on Emirates", "Emirates"),
        ("Book lounge access and keep looking for a flight on Emirates", "Emirates"),
        ("Book lounge access and search for a flight on Emirates", "Emirates"),
        ("Book lounge access and keep searching for a flight on Emirates", "Emirates"),
        ("Book lounge access and shop for a flight on Emirates", "Emirates"),
        ("Book lounge access and keep shopping for a flight on Emirates", "Emirates"),
        ("Book lounge access and hunt for a flight on Emirates", "Emirates"),
        ("Book lounge access and keep hunting for a flight on Emirates", "Emirates"),
        # CodeRabbit #321 (round 44): so is a "for" that "ask" governs, in each form the pattern names; on 53719ef
        # its "for a flight" was read as the lounge's, and Emirates was asked for nothing
        ("Please book lounge access and ask for a flight on Emirates", "Emirates"),
        ("Book lounge access and she asks for a flight on Emirates", "Emirates"),
        ("Book lounge access and keep asking for a flight on Emirates", "Emirates"),
        # ... and the cabin alone, with no service after it, is the flight's (control, round 43)
        ("Please reserve business class on Emirates", "Emirates"),
        ("I'd like to book a flight on Emirates", "Emirates"),
        ("I prefer the food on Qatar", "Qatar"),
        # CodeRabbit #321: the words after a name the names do not take are read alike past them, "Air Lines" as
        # "Airlines": a flight, a ticket or "only" after them asks for the airline (a service after them does not,
        # below).
        ("Please book a Delta Air Lines ticket", "Delta"),
        ("Please book a Delta Air Lines flight", "Delta"),
        ("Delta Air Lines only", "Delta"),
        # Controls (CodeRabbit #321): "reserved" after "a" or "the" is the seat's, and the seat is asked for; a wish to
        # book the airline asks for it, with the service after "with" or a service the seats are, as the command does.
        ("Can I get a reserved seat on Emirates?", "Emirates"),
        ("Please book a reserved seat on Emirates", "Emirates"),
        # ... and after a number, in words or figures (CodeRabbit #321, round 40: on 6db7112 "two reserved" told of a
        # booking held, and nothing was asked for)
        ("Can I get two reserved seats on Emirates?", "Emirates"),
        ("Can I get 2 reserved seats on Emirates?", "Emirates"),
        ("Please book three reserved seats on Emirates", "Emirates"),
        ("I'd like to book Emirates with lounge access", "Emirates"),
        ("I'd like to book Emirates", "Emirates"),
        ("I'd like to book Emirates lie-flat seats", "Emirates"),
        # Controls (CodeRabbit #321): "prefer to" books the service with the booking, and a flight booked beside it
        # still asks for the airline; a wish asked now ("do") asks, and a request after a past question asks for its
        # own airline.
        ("I'd prefer to book lounge access and a flight on Emirates", "Emirates"),
        ("Do you prefer to fly with Delta?", "Delta"),
        ("Did you book Delta and would you prefer to fly with Emirates?", "Emirates"),
        # CodeRabbit #321: "by" of the flight's carrier after "fly" asks, as "with" does.
        ("Please fly by Emirates", "Emirates"),
        ("Can we fly by Qatar?", "Qatar"),
        # Controls (CodeRabbit #321): a request after a comma and "but" is a request of its own; a cabin after the
        # names and a service the flight takes "with" ask for the flight, and so does a cabin with the seat it books.
        ("We won't book, but please fly Emirates", "Emirates"),
        ("Please book Emirates business class with lounge access", "Emirates"),
        ("Can I book Emirates with airport lounge access?", "Emirates"),
        ("Please book Emirates business class", "Emirates"),
        ("Can I book Emirates business class lie-flat seats?", "Emirates"),
        # Control (CodeRabbit #321): a request after the places joined by "and" still asks.
        ("We flew to Paris and want to fly with Delta", "Delta"),
        # CodeRabbit #321: a question in the first person with "can" or "could" asks as "please" does; the route flown
        # before, after the names, tells which flight is asked for.
        ("Can I book Emirates for the same route we flew last time?", "Emirates"),
        ("Could we fly Emirates again like we did last time?", "Emirates"),
        ("Could we please book Emirates for the same route we flew last time?", "Emirates"),
        ("May I book Emirates for the route we flew last time?", "Emirates"),
        # CodeRabbit #321, round 46: ... and so does a question of how to, with "do" or "should" (on cad3e16 the route
        # flown before refused the request, and Emirates was lost)
        ("How do I book Emirates for the same route we flew last time?", "Emirates"),
        ("How should we book Qatar for the route we flew before?", "Qatar"),
        ("how do i book emirates", "Emirates"),
        # CodeRabbit #321 (round 36): a flight asked for right after a service of the names, joined to it, asks for the
        # flight on them, as one asked for before the service does; the service alone stays asked about (below)
        ("Can I book Emirates lounge access and a flight?", "Emirates"),
        ("Please book Emirates lounge access and a flight", "Emirates"),
        ("Can I book Emirates lounge access and business class?", "Emirates"),
        ("Can I book Emirates baggage allowance and a flight?", "Emirates"),
        ("Can I book Emirates lounge access, and the flights?", "Emirates"),
        # ... and with another service joined to it before the flight
        ("Can I book Emirates lounge access and Wi-Fi and a flight?", "Emirates"),
        # CodeRabbit #321 (round 39): a flight joined so and said on a carrier is that carrier's, the names keeping the
        # service alone (on 79e910e Emirates was asked for, and its wish stood); on the same carrier it is theirs
        ("Can I book Emirates lounge access and a flight on Qatar?", "Qatar"),
        ("Please book Emirates lounge access and a flight with Qatar", "Qatar"),
        ("Can I book Emirates lounge access and a flight on Emirates?", "Emirates"),
        # ... and a word after "on" or "with" that names no carrier leaves the flight the names' (CodeRabbit #321,
        # round 39)
        ("Can I book Emirates lounge access and a flight on Friday?", "Emirates"),
        ("Please book Emirates lounge access and a flight with my wife", "Emirates"),
        # Controls (CodeRabbit #321, round 39): a flight joined to a booking after "for my wife" is asked for, as one
        # joined to the service is; a flight after "for" is what the booking is for (below), but not one joined after
        # "for us and": "and" joins another thing booked
        ("Can I book lounge access for my wife and a flight on Emirates?", "Emirates"),
        ("Can I book lounge access for us and flights on Emirates?", "Emirates"),
        ("Can I book lounge access for me and flights on Emirates?", "Emirates"),
        # CodeRabbit #321 (round 37): a flight asked of the agent for the client beside a booking of a service asks for
        # the airline, in a command and in a question (on 89099c1 it asked for nothing)
        ("Please book lounge access and put me on Emirates", "Emirates"),
        ("Please book lounge access and get us on Emirates", "Emirates"),
        ("Can you book lounge access and get me on Emirates?", "Emirates"),
    ])
    def test_kept(self, text, preferred):
        assert _wish(text) == (preferred, None)

    @pytest.mark.parametrize("text, avoided", [
        ("No air Canada. I prefer one stop of course.", "Air Canada"),
        ("I want to avoid Aer Lingus", "Aer Lingus"),
        # CodeRabbit #321: a refusal that heads the list after a colon.
        ("Airlines to avoid: Spirit", "Spirit"),
        ("Never: Spirit, Frontier", "Spirit, Frontier"),
        # CodeRabbit #321: a request said negated is a refusal, never the wish its cue alone would say.
        ("I don't want to fly Emirates", "Emirates"),
        ("I dont want to fly Emirates", "Emirates"),
        ("I don\u2019t want to fly Emirates", "Emirates"),
        ("We won't fly with Spirit again", "Spirit"),
        ("I don't like Delta", "Delta"),
        ("I can't fly United", "United"),
        # ... and with words of the trip between the verb and the names.
        ("I don't want to fly business class on Emirates", "Emirates"),
        ("We won't fly first class with Spirit again", "Spirit"),
        ("I don't want to fly to Dubai with Emirates", "Emirates"),
        # CodeRabbit #321: two parts of the same trip joined by "and" or "or" are one.
        ("I don't want to fly business and first class on Emirates", "Emirates"),
        ("I don't want to fly to Dubai and Abu Dhabi with Emirates", "Emirates"),
        ("I don't want to fly to Dubai and to Abu Dhabi with Emirates", "Emirates"),
        # ... and so are three or four of them (CodeRabbit #321).
        ("We won't fly economy or premium or business class on Emirates", "Emirates"),
        ("I don't want to fly to Dubai and Abu Dhabi or Doha with Emirates", "Emirates"),
        ("I don't want to fly economy or premium on Emirates", "Emirates"),
        ("We won't fly business or first class with Spirit", "Spirit"),
        ("I don't want to fly to New York in business class with Delta", "Delta"),
        # CodeRabbit #321: a place whose name starts like a time word is still a place.
        ("I can't fly to London with Delta", "Delta"),
        ("I don't want to fly to Monaco with Delta", "Delta"),
        ("I don't want to fly to Sun Valley with Delta", "Delta"),
        ("I can't fly from Paris to London with Delta", "Delta"),
        ("We won't take the red-eye on United again", "United"),
        ("I don't want a flight with Spirit", "Spirit"),
        # ... and a wish said negated, "do not" as "don't".
        ("I don't love United", "United"),
        ("I can't stand Spirit", "Spirit"),
        ("I didn't like Delta", "Delta"),
        # CodeRabbit #321: an adverb that keeps the negation whole.
        ("I do not really want to fly Emirates", "Emirates"),
        ("I won't ever fly Spirit", "Spirit"),
        ("I didn't really like Delta", "Delta"),
        ("I do not want to fly Delta", "Delta"),
        ("Do not book Spirit", "Spirit"),
        # ... any number of them in a row (CodeRabbit #321).
        ("I don't really ever want to fly Emirates", "Emirates"),
        ("I didn't really ever like Delta", "Delta"),
        ("We won't book or really ever fly with Spirit", "Spirit"),
        # CodeRabbit #321: two flight verbs joined by "and" or "or" are one; a bare verb after the "and" starts no
        # new request.
        ("We won't book and fly Emirates", "Emirates"),
        ("I don't want to book and fly with Spirit", "Spirit"),
        # ... and so are three (CodeRabbit #321, round 40: on 6db7112 the third left Emirates neither refused nor asked
        # for, or asked for), the middle one after a comma alone too
        ("We won't book or reserve or fly Emirates", "Emirates"),
        ("We won't book, reserve or fly Emirates", "Emirates"),
        ("We won't book, reserve, or fly Emirates", "Emirates"),
        ("I don't want to book and reserve and fly with Spirit", "Spirit"),
        # Control (CodeRabbit #321): a booking verb said negated refuses, as a flight verb does.
        ("I don't want to book Emirates", "Emirates"),
        ("We will not fly or book Qatar", "Qatar"),
        # ... with an adverb that keeps the negation whole before the second verb.
        ("We won't book or ever fly with Spirit", "Spirit"),
        # CodeRabbit #321: "wanna" is "want to", and "be" before the verb is the same refusal said as a plan.
        ("I don't wanna fly Emirates", "Emirates"),
        ("We won't be flying with Spirit", "Spirit"),
        ("We won't be booking Delta", "Delta"),
        ("I don't wanna be flying Emirates", "Emirates"),
        # CodeRabbit #321: "be able to" before the verb refuses as "can" does.
        ("We won't be able to fly Emirates", "Emirates"),
        ("We won't be able to book Delta", "Delta"),
        ("I won't be able to take United", "United"),
        ("We won't be able to fly business class with Spirit", "Spirit"),
        # Control (CodeRabbit #321): "can't" after the "and" is no new request, but a refusal of its own.
        ("I can't fly tomorrow and I can't book Emirates", "Emirates"),
        # CodeRabbit #321: a choice said negated refuses, "do not" as "don't", with a flight verb after it or not.
        ("I would not consider Spirit", "Spirit"),
        ("I wouldn't consider Spirit", "Spirit"),
        ("Please do not include Spirit", "Spirit"),
        ("Please don't include Spirit", "Spirit"),
        ("We will not accept Frontier", "Frontier"),
        ("We won't accept Frontier", "Frontier"),
        ("I do not need Delta", "Delta"),
        ("I don't need Delta", "Delta"),
        ("I do not trust Spirit", "Spirit"),
        ("I wouldn't recommend flying Spirit", "Spirit"),
        ("I would not consider flying with Spirit", "Spirit"),
        ("We will not go with Spirit", "Spirit"),
        ("We won't be going with Spirit", "Spirit"),
        ("I won't pick United", "United"),
        # CodeRabbit #321: a bare flight verb after "and then" stays under the negation before it.
        ("We won't book and then fly Emirates", "Emirates"),
        ("I don't want to book and then fly with Spirit", "Spirit"),
        # CodeRabbit #321: ... and after "or then", as after "or" alone.
        ("We won't book or then fly Emirates", "Emirates"),
        ("I don't want to book or then fly with Spirit", "Spirit"),
        ("We won't book or fly Emirates", "Emirates"),
        # CodeRabbit #321: ... with any spaces or tabs between "and" and "then".
        ("We won't book and  then fly Emirates", "Emirates"),
        ("We won't book and\tthen fly Emirates", "Emirates"),
        ("I don't want to book and \t then fly with Spirit", "Spirit"),
        # CodeRabbit #321: a wish and a refusal of one airline in one message: the refusal stands, said last or first,
        # by any of the airline's names; every airline refused is kept.
        ("Please book Delta. Actually, no Delta.", "Delta"),
        ("No Delta. Please book Delta.", "Delta"),
        ("Please book Qatar Airways. Actually no Qatar.", "Qatar"),
        ("No Spirit. No Delta either.", "Spirit, Delta"),
        # CodeRabbit #321: the preposition said again after "or" keeps the second airline under the negation.
        ("I don't want to fly on Emirates or on Qatar", "Emirates, Qatar"),
        ("I won't fly with Spirit or with Frontier", "Spirit, Frontier"),
        ("I don't want to fly on Emirates or with Qatar", "Emirates, Qatar"),
        # CodeRabbit #321: one airline's two names in one refusal, by the first; two airlines stay two.
        ("No Qatar Airways or Qatar", "Qatar Airways"),
        ("No Qatar or Emirates", "Qatar, Emirates"),
        ("No Qatar or Qatar Airways", "Qatar"),
        # CodeRabbit #321: "reserve" negated refuses, as "book" negated does.
        ("I will not reserve seats on Emirates", "Emirates"),
        ("We will not reserve a flight with Qatar", "Qatar"),
        # CodeRabbit #321: "through" said again after "or" keeps the second airline under the negation.
        ("I don't want to book through Emirates or through Qatar", "Emirates, Qatar"),
        ("I don't want to book through  Emirates or through Qatar", "Emirates, Qatar"),
        # Control (CodeRabbit #321): two airlines refused together, with no verb of their own after the second.
        ("I won't fly Spirit and Delta", "Spirit, Delta"),
        # CodeRabbit #321: the preposition said again after the words of a name the names do not take ("Air Lines").
        ("I don't want to fly on Delta Air Lines or on Qatar", "Delta, Qatar"),
        # CodeRabbit #321: "by" before the names refuses as "with" does, also said again after "or".
        ("I don't want to fly by Emirates", "Emirates"),
        ("I don't want to fly by Emirates or by Qatar", "Emirates, Qatar"),
        # CodeRabbit #321: a preposition said after "or" joins a list the verb's object starts, under its negation.
        ("I don't want to fly Emirates or with Qatar", "Emirates, Qatar"),
        # CodeRabbit #321: a comma before the "or" or "and" and a bare flight verb keeps the negation, as without one.
        ("We won't book, or fly Emirates", "Emirates"),
        ("We won't book, and then fly Emirates", "Emirates"),
        ("I don't want to book,or fly with Spirit", "Spirit"),
        ("We won't book, or really fly with Spirit", "Spirit"),
        # Controls (CodeRabbit #321): a refusal of the airline whose service the flight takes "with", or of the airline
        # alone, refuses it.
        ("I don't want to book Emirates with lounge access", "Emirates"),
        ("I don't want to book Emirates with airport lounge access", "Emirates"),
        ("I don't want to book Emirates", "Emirates"),
        # Controls (CodeRabbit #321, round 35): with no time after the names, or words after them that tell no date,
        # the negated request refuses; a refusal in words stays one with a time after it; a time after the second of
        # two lists joined by a verb leaves the first refused
        ("I can't fly with Delta", "Delta"),
        ("I can't fly with Delta next time", "Delta"),
        ("I can't fly with Delta in business class", "Delta"),
        ("I can't fly with Delta anymore", "Delta"),
        ("No Delta on Friday", "Delta"),
        ("I really hate it and don't want to fly Delta on Friday", "Delta"),
        ("I won't fly Spirit or book Delta on Friday", "Spirit"),
        # CodeRabbit #321 (round 36): a refusal of the flight with a service of the names refuses the airline; a refusal
        # in words stays one with "later" after it
        ("I don't want to book Emirates lounge access and a flight", "Emirates"),
        ("I don't want to book Emirates lounge access and a flight on Friday", "Emirates"),
        ("No Delta later", "Delta"),
        ("No Delta now", "Delta"),
        # CodeRabbit #321 (round 39): with an article before the names, the booking's object is the word after them,
        # as the request reads it: a flight there refuses the airline ("Palace suite" below refuses nothing)
        ("I don't want to book an Emirates flight", "Emirates"),
        ("I don't want to book an Emirates business class seat", "Emirates"),
        ("I don't want to book an Emirates", "Emirates"),
        ("I don't want to book an Emirates again", "Emirates"),
        # CodeRabbit #321 (round 44): the word after the names is read on their line: "My" on the next one is no
        # booking's object (on 53719ef it was, and the refusal was lost)
        ("I don't want to book an Emirates\nMy dates are flexible", "Emirates"),
        ("I don't want to book an Emirates\r\nMy dates are flexible", "Emirates"),
        # CodeRabbit #321 (round 37): "from" and "to" before a place say no date
        ("I can't fly with Delta to Paris", "Delta"),
        ("I can't fly with Delta from London", "Delta"),
    ])
    def test_refused(self, text, avoided):
        assert _wish(text) == (None, avoided)

    @pytest.mark.parametrize("text", [
        # CodeRabbit #321: with a word between the verb and the names that is not the trip's, the airline is neither
        # refused nor asked for. "Without" asks for it ...
        "I don't want to fly without Emirates",
        "I can't fly to London without Emirates",
        # ... the words that tell when refuse the time ...
        "I can't fly next week on Emirates",
        "I can't fly on Friday with Delta",
        "I can't fly to Dubai tomorrow with Emirates",
        # ... and the rest say no wish.
        "I don't want to take a risk with Spirit",
        "I don't want a long layover with Delta",
        # Control: an "and" before the names joins no trip word to them.
        "I don't want to fly economy and Emirates is fine",
        "I don't want to fly to Dubai and Emirates is fine",
        "I do not want a long layover with Delta",
        # ... whatever cue or word of a wish follows.
        "I don't like flying with kids on Delta",
        "I don't want to fly with kids on Delta",
        # ... and one that softens it, also after one that keeps it (CodeRabbit #321).
        "I don't necessarily want to fly Emirates",
        "I don't always fly Delta",
        "I don't really necessarily want to fly Emirates",
        "I don't really always fly Delta",
        # CodeRabbit #321: a bare flight verb after the "and" stays negated, a bare "be flying" too; the time between
        # refuses nothing, after "be able to" as after "can't".
        "I can't fly tomorrow and fly Emirates",
        "I can't fly tomorrow and be flying with Emirates",
        "I won't be able to fly next week on Emirates",
        # CodeRabbit #321: an adverb that softens the negation before the second verb refuses nothing, and a second
        # place with its own "to" still ends at a word that is not the trip's.
        "We won't book or necessarily fly with Spirit",
        "I can't fly to Dubai and to London without Emirates",
        "I can't fly to Dubai and to London tomorrow with Emirates",
        "I can't fly to Dubai and to London and to Rome tomorrow with Emirates",
        # CodeRabbit #321: a weekday, a month, a part of the day or a date after the place limits the trip's time.
        "I can't fly to London Friday with Delta",
        "I won't fly to Rome Monday with United",
        "I can't fly to London december with Delta",
        "I can't fly to London Dec 14 with Delta",
        "I can't fly to London 14th with Delta",
        "I can't fly to Paris weekend with Air France",
        "I can't fly from Monday to Friday with Delta",
        # CodeRabbit #321: a bare "booking" after the "and" is no new request, as a bare "fly" is not.
        "I can't fly tomorrow and booking Emirates",
        # CodeRabbit #321: "go" is read as "fly" is: the day between refuses the day, not the airline.
        "I can't go on Friday with Delta",
        "I can't go to London Friday with Delta",
        # CodeRabbit #321: noon and midnight are times, not places of the trip.
        "I can't fly from noon to midnight with Delta",
        "I can't fly from midnight to noon with Delta",
        # CodeRabbit #321: dawn and dusk are times too.
        "I can't fly from dawn to dusk with Delta",
        "I can't fly from daybreak to nightfall with Delta",
        # CodeRabbit #321 (round 35): a time after the names limits the trip's date as one before them does.
        "I can't fly with Delta on Friday",
        "I can't fly Delta this Friday",
        "I can't fly with Delta in December",
        "I can't fly with Delta on the 5th",
        "I can't fly with Delta tomorrow",
        "I can't take Delta flights on Friday",
        "I can't fly with Delta Air Lines next week",
        "I don't want to fly Delta on Friday",
        # ... and so do "early" and "later" after the names, as before them (below), and a time of several words
        # (CodeRabbit #321, round 36)
        "I can't fly with Delta early",
        "I can't fly with Delta later",
        "I can't fly with Delta earlier",
        "I can't fly with Delta late",
        "I can't fly with Delta later this week",
        "I can't fly with Delta on Friday morning",
        # ... and "soon" and "sooner", as before the names (CodeRabbit #321, round 47: Delta was refused)
        "I can't fly with Delta soon",
        "I can't fly with Delta sooner",
        # ... and a range of dates after the names, as before them (CodeRabbit #321, round 37)
        "I can't fly with Delta from Monday to Friday",
        "I can't fly with Delta from the 5th to the 10th",
        "I can't fly with Delta through Friday",
        # ... and a day with its month (CodeRabbit #321, round 38)
        "I can't fly with Delta on December 20",
        "I can't fly with Delta on the 20th of December",
        # CodeRabbit #321: a "now" before a bare flight verb after the "and" starts no request either.
        "We won't book and now fly Emirates",
        # Controls (CodeRabbit #321): "by" before a day is the day's, not the airline's; a bare "reserve" after the "and"
        # starts no new request, as a bare "fly" does not.
        "I can't fly by Friday with Delta",
        "I can't fly tomorrow and reserve seats on Emirates",
        # CodeRabbit #321: a time said in relative words ("early", "later") after the place limits the time, not the
        # airline.
        "I can't fly to London early with Delta",
        "I can't fly to London later with Delta",
        "I can't fly to Dubai now with Emirates",
        # CodeRabbit #321: a refusal of a service the names have declines the service, and says nothing of the airline.
        "I don't want to book Emirates lounge access",
        "I don't want to book Emirates business class lounge access",
        # ... and so with "airport" before it (CodeRabbit #321, round 45: on d184f62 Emirates was refused)
        "I don't want to book Emirates airport lounge access",
        "No Emirates lounge access please",
        "We won't book Emirates Wi-Fi",
        # CodeRabbit #321: an adverb that softens the negation, after a comma and "or", refuses nothing, as without the
        # comma.
        "We won't book, or really ever necessarily fly with Spirit",
        "We won't book, or necessarily fly with Spirit",
    ])
    def test_a_word_not_of_the_trip_neither_refuses_nor_asks(self, text):
        assert _wish(text) == (None, None)

    def test_a_refusal_and_a_wish_an_and_parts(self):
        # CodeRabbit #321: the negation holds to the "and"; the wish after it stands.
        assert _wish("I don't want to fly Spirit and prefer Delta") == ("Delta", "Spirit")
        # ... after any number of the trip's parts too: the wish after the "and" is a new request.
        assert _wish("I don't want to fly economy or premium or business and prefer Delta") == ("Delta", None)
        assert _wish("I don't want to fly economy or premium or business and I'd rather fly Emirates") == ("Emirates", None)
        # CodeRabbit #321: ... and so is a request made of the agent after it.
        assert _wish("I won't fly Spirit and please book Delta") == ("Delta", "Spirit")

    def test_a_refusal_beside_a_wish(self):
        assert _wish("Delta is preferred, no British airways") == ("Delta", "British Airways")
        assert _wish("Not United but Delta") == ("Delta", "United")

    def test_a_list_ends_at_a_line_break(self):
        # CodeRabbit #321, round 46: an "or" or a comma on the next line joins no list, in either join form, a
        # preposition said again or not, whatever the break: the refusal stays on its own line (on cad3e16 both
        # airlines were refused). Controls: the same words on one line are one list, refused or asked for
        assert _wish("I won't fly with Spirit\n\nOr on Delta instead.") == ("Delta", "Spirit")
        assert _wish("I won't fly with Spirit\nor with Delta") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit\r\nor Delta") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit or on Delta") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit,\nDelta") == ("Delta", "Spirit")
        assert _wish("I won't fly with Spirit or on Delta") == (None, "Spirit, Delta")
        assert _wish("I won't fly with Spirit or with Delta") == (None, "Spirit, Delta")
        assert _wish("I won't fly Spirit, Delta") == (None, "Spirit, Delta")
        assert _wish("Emirates, Qatar\nor Etihad") == ("Emirates or Qatar", None)
        assert _wish("Emirates, Qatar or Etihad") == ("Emirates or Qatar or Etihad", None)
        # ... and a break before the words of the name the names do not take ("Airlines"), which the join took with
        # them before the gap was looked at (CodeRabbit #321, round 47: Delta was refused); the line after it asks for
        # nothing either, "Airlines" no cue of a wish. Control: on one line
        assert _wish("I won't fly Spirit\nAirlines or Delta instead.") == (None, "Spirit")
        assert _wish("I won't fly Spirit Airlines or Delta") == (None, "Spirit, Delta")

    def test_round_48_dates_and_dislikes(self):
        # CodeRabbit #321, round 48: a month written short with its period before its day is part of the sentence and
        # of the flight a service is for: "Please book lounge access for my Dec. 20 flight on Emirates" books the
        # lounge, where the period ended the sentence and Emirates was asked for. Controls: without the period, and a
        # real sentence's end before a new request
        assert _wish("Please book lounge access for my Dec. 20 flight on Emirates") == (None, None)
        assert _wish("Please book lounge access for my Sept. 5 flight on Emirates") == (None, None)
        assert _wish("Please book lounge access for my Dec 20 flight on Emirates") == (None, None)
        assert _wish("Please book lounge access for Dec. Please book Emirates") == ("Emirates", None)
        # ... a month's name alone, before a day: another word's period before a number still ends the sentence, and
        # a month's period before a word does
        assert _wish("Please book lounge access. 2 adults on Emirates") == ("Emirates", None)
        assert _wish("Please book lounge access for Dec. On Emirates") == ("Emirates", None)
        # ... a day said before its month is read with it, the negation going on past it, as on 510d736 (the time
        # after the names reads "on 20" and "December" both); the sentence's end after it still ends it
        assert _wish("I can't fly with Delta on 20 December or book United") == (None, "United")
        assert _wish("I can't fly with Delta on 20 December 2027 or book United") == (None, "United")
        assert _wish("I can't fly with Delta on 20 December. Book United") == ("United", None)
        # ... and a past dislike refuses its names alone: a flight verb joined after them tells of the past, and
        # neither refuses nor asks for its names ("I didn't like Delta or book United" refused United). Controls: a
        # negated flight, and "didn't want to fly", refuse both; a new request after it asks
        assert _wish("I didn't like Delta or book United") == (None, "Delta")
        assert _wish("I didn't like Delta, or fly United") == (None, "Delta")
        assert _wish("I wouldn't fly Delta or book United") == (None, "Delta, United")
        assert _wish("I didn't want to fly Delta or book United") == (None, "Delta, United")
        assert _wish("I didn't like Delta and United") == (None, "Delta, United")
        assert _wish("I didn't like Delta, but please book United") == ("United", "Delta")
        # ... a time after the disliked names too: the verb after it neither refuses nor asks for United
        assert _wish("I didn't like Delta on Friday or book United") == (None, None)

    def test_round_49_dates_plans_lines_and_cabins(self):
        # CodeRabbit #321, round 49: times joined after the names are read with them, the negation going on past them:
        # "on Friday or Saturday or book United" read the time to "Friday", and "or Saturday or book" was taken for the
        # words before the verb, so United was asked for. Controls: one time, a sentence's end after the joined times,
        # and a request that is no joined verb
        assert _wish("I can't fly with Delta on Friday or Saturday or book United") == (None, "United")
        assert _wish("I can't fly with Delta on Friday and Saturday or book United") == (None, "United")
        assert _wish("I can't fly with Delta on Friday, Saturday or book United") == (None, "United")
        assert _wish("I can't fly with Delta today or tomorrow or book United") == (None, "United")
        assert _wish("I can't fly with Delta on Friday or book United") == (None, "United")
        assert _wish("I can't fly with Delta on Friday or Saturday. Book United") == ("United", None)
        assert _wish("I can't fly with Delta on Friday. Book United") == ("United", None)
        assert _wish("I can't fly with Delta on Friday or Saturday and please book United") == ("United", None)
        # ... a plan said with "used to" is past, as a wish is: "We used to plan to fly with Delta" asked for Delta.
        # Controls: a plan now, and the habit past
        assert _wish("We used to plan to fly with Delta") == (None, None)
        assert _wish("We used to intend to fly with Delta") == (None, None)
        assert _wish("We plan to fly with Delta") == ("Delta", None)
        assert _wish("We used to fly with Delta") == (None, None)
        # ... the words after the names that ask for them are read on their line: "Only" on the next line asked for
        # Delta. Controls: on the same line, and a carrier asked for on the next line
        assert _wish("I saw Delta\nOnly direct flights on Emirates") == ("Emirates", None)
        assert _wish("I saw Delta\nPlease call me") == (None, None)
        assert _wish("I saw Delta only") == ("Delta", None)
        assert _wish("I saw Delta please") == ("Delta", None)
        assert _wish("I saw Delta\nEmirates please") == ("Emirates", None)
        # ... and so is the flight booked with an article after the names, as _books_other reads it: "flight" on the
        # next line asked for Emirates there, while the booking's own reading found no flight on its line. Control: the
        # same words on one line
        assert _wish("Please book an Emirates\nflight to Paris") == (None, None)
        assert _wish("Please book an Emirates flight to Paris") == ("Emirates", None)
        # ... a month written short before its day is part of the question about a service, and of the words before
        # the names: "Does the ticket for Dec. 20 on Emirates include Wi-Fi?" asked for Emirates, its question read
        # from "20", and "I flew on Dec. 20 with Emirates" asked for it, its "flew" left behind. Controls: without the
        # period, and a period after the whole date that ends the sentence
        assert _wish("Does the ticket for Dec. 20 on Emirates include Wi-Fi?") == (None, None)
        assert _wish("Does the ticket for Dec 20 on Emirates include Wi-Fi?") == (None, None)
        assert _wish("Is Wi-Fi on Emirates free on Dec. 20?") == (None, None)
        assert _wish("I flew on Dec. 20 with Emirates") == (None, None)
        assert _wish("I flew on Dec 20 with Emirates") == (None, None)
        assert _wish("Does the ticket for Dec. 20. On Emirates please") == ("Emirates", None)
        assert _wish("We flew on Dec. 20. Please book Emirates") == ("Emirates", None)
        # ... the question's end after the names too, in the question about the names and in that about their service:
        # the service said after the date is the question's, where its end was read at "Dec." and the airline asked for
        assert _wish("Does everyone on Emirates on Dec. 20 get Wi-Fi?") == (None, None)
        assert _wish("Does everyone on Emirates on Dec 20 get Wi-Fi?") == (None, None)
        assert _wish("Which airline, Emirates, on Dec. 20 has Wi-Fi?") == (None, None)
        assert _wish("Which airline, Emirates, on Dec 20 has Wi-Fi?") == (None, None)
        assert _wish("Which airline, Emirates, on Dec. 20. Book it") == ("Emirates", None)
        # ... and its start before the names, in the question about their service: the service said before the date
        # is the question's, where its start was read from "20" and the airline asked for. Controls: without the
        # period, and a period after the whole date that ends the question
        assert _wish("What is the baggage allowance for my Dec. 20 flight: Emirates?") == (None, None)
        assert _wish("What is the Wi-Fi like on Dec. 20 on Emirates?") == (None, None)
        assert _wish("What is the baggage allowance for my Dec 20 flight: Emirates?") == (None, None)
        assert _wish("What is the baggage allowance for my flight on Dec. 20. Book Emirates") == ("Emirates", None)
        # ... a cabin of two words before a service booked is read whole: "Can I book premium economy lounge access on
        # Emirates?" asked for Emirates. Controls: one word, and a flight booked beside the service
        assert _wish("Can I book premium economy lounge access on Emirates?") == (None, None)
        assert _wish("Please book premium-economy lounge access on Emirates") == (None, None)
        assert _wish("Can I book business lounge access on Emirates?") == (None, None)
        assert _wish("Can I book premium economy lounge access and a flight on Emirates?") == ("Emirates", None)

    def test_round_50_lounges_flights_times_and_dates(self):
        # CodeRabbit #321, round 50: "airport" and "in-flight" before a service booked are the service's, as after the
        # names: "Can I book airport lounge access on Emirates?" asked for Emirates. Controls: the names before it, and
        # a flight booked beside the service
        assert _wish("Can I book airport lounge access on Emirates?") == (None, None)
        assert _wish("Can I book in-flight Wi-Fi on Emirates?") == (None, None)
        assert _wish("Can I book Emirates airport lounge access?") == (None, None)
        assert _wish("Can I book airport lounge access and a flight on Emirates?") == ("Emirates", None)
        # ... a service of the flight between the names and the flight, booked with an article: "Can I book an Emirates
        # Wi-Fi flight?" asked for nothing, and the refusal of one was lost. Controls: the flight alone, and a pass
        assert _wish("Can I book an Emirates Wi-Fi flight?") == ("Emirates", None)
        assert _wish("I don't want to book an Emirates Wi-Fi flight.") == (None, "Emirates")
        assert _wish("Can I book an Emirates flight?") == ("Emirates", None)
        assert _wish("Can I book an Emirates lounge pass?") == (None, None)
        # ... a time's periods end no sentence: "We flew at 5 p.m. with Delta" asked for Delta. Controls: "pm", and a
        # new sentence in capitals after the time
        assert _wish("We flew at 5 p.m. with Delta") == (None, None)
        assert _wish("We flew at 5p.m. with Delta") == (None, None)
        assert _wish("We flew at 5 pm with Delta") == (None, None)
        assert _wish("We flew at 5 p.m. Please book Delta.") == ("Delta", None)
        # ... and a period after the time ends the sentence when a capital follows it, a request without a verb
        # too: "We flew at 5 p.m. Delta only, please." asks for Delta. Control: the same words in lower case go on
        # with the past
        assert _wish("We flew at 5 p.m. Delta only, please.") == ("Delta", None)
        assert _wish("We flew at 5 p.m. delta only, please.") == (None, None)
        # ... the same in the words after the names: "Does everyone on Emirates at 5 p.m. get Wi-Fi?" asks about the
        # Wi-Fi, where the sentence ended at "p." and Emirates was asked for. Control: "5 pm"
        assert _wish("Does everyone on Emirates at 5 p.m. get Wi-Fi?") == (None, None)
        assert _wish("Does everyone on Emirates at 5p.m. get Wi-Fi?") == (None, None)
        assert _wish("Does everyone on Emirates at 5 pm get Wi-Fi?") == (None, None)
        # ... and after a time refused with the names, the next names joined to them are the same refusal's: "I can't
        # fly with Delta on Friday or with United on Saturday" asked for United. Controls: names with a verb of their
        # own, and a new request
        assert _wish("I can't fly with Delta on Friday or with United on Saturday") == (None, None)
        assert _wish("I can't fly with Delta on Friday or with United") == (None, "United")
        assert _wish("I can't fly with Delta on Friday, United") == (None, "United")
        assert _wish("I can't fly with Delta on Friday and United is fine") == ("United", None)
        assert _wish("I can't fly with Delta on Friday and please book United") == ("United", None)
        # ... and the names joined after those go on as the same list: "I can't fly with Delta on Friday, United or
        # with KLM" refuses KLM too, where the time joined the next names alone. Controls: a new sentence, and names
        # with a verb of their own, after them
        assert _wish("I can't fly with Delta on Friday, United or with KLM") == (None, "United, KLM")
        assert _wish("I can't fly with Delta on Friday or with United or with KLM") == (None, "United, KLM")
        assert _wish("I can't fly with Delta on Friday or with United. Book KLM") == ("KLM", "United")
        assert _wish("I can't fly with Delta on Friday or with United and KLM is fine") == ("KLM", "United")

    def test_round_51_sun_dates_and_flights_asked_with_a_service(self):
        # CodeRabbit #321, round 51: "Sun", short for Sunday, after "on" limits the date, as "on Sunday" does: "I can't
        # fly with Delta on Sun" refused Delta. Controls: Sunday whole, a place named Sun before the names and after
        # them, and a refusal without the date
        assert _wish("I can't fly with Delta on Sun") == (None, None)
        assert _wish("I can't fly with Delta on sun") == (None, None)
        assert _wish("I can't fly with Delta on Sunday") == (None, None)
        assert _wish("I can't fly to Sun Valley with Delta") == (None, "Delta")
        assert _wish("I can't fly with Delta to Sun Valley") == (None, "Delta")
        assert _wish("I can't fly with Delta on Sun Country") == (None, "Delta")
        assert _wish("I can't fly with Delta until Sun") == (None, None)
        assert _wish("I can't fly with Delta to sun valley") == (None, "Delta")
        assert _wish("I can't fly with Delta to Sun") == (None, "Delta")
        assert _wish("I can't fly with Delta") == (None, "Delta")
        # ... a month written short before its day ends no clause of a flight had: "We flew on Dec. 20 from New York
        # to London in business class with Delta" asked for Delta, its "flew" left behind. Controls: without the
        # period, a period after the whole date that ends the sentence, and the clause hung on the names
        assert _wish("We flew on Dec. 20 from New York to London in business class with Delta") == (None, None)
        assert _wish("We flew on Dec 20 from New York to London in business class with Delta") == (None, None)
        assert _wish("We flew on Dec. 20. Please book Delta.") == ("Delta", None)
        assert _wish("We flew on Dec. 20 from New York to London. Please book Delta") == ("Delta", None)
        assert _wish("Delta One, which we flew on Dec. 20, was great") == (None, None)
        # ... the short window of the words before the names read past the month's period too, its refusal with it:
        # read from "20", "Avoid flights on Dec. 20 with Delta" asked for Delta (round 49's A12, which the clause scan
        # above made unread by its own test). Controls: without the period
        assert _wish("Avoid flights on Dec. 20 with Delta") == (None, "Delta")
        assert _wish("I'd rather not fly Dec. 20 with Delta") == (None, "Delta")
        assert _wish("Avoid flights on Dec 20 with Delta") == (None, "Delta")
        assert _wish("We flew at 5 p.m. from Boston to London with Delta") == (None, None)
        # ... and a time's periods before the names, in a question about a service and in a booking of one: the
        # question's start read from "p." asked for Emirates, and so did the lounge booked for a "5 p.m." flight.
        # Controls: "5 pm", and the lounge for a flight with no time
        assert _wish("Does the ticket at 5 p.m. on Emirates include Wi-Fi?") == (None, None)
        assert _wish("What is the baggage allowance for my 5 p.m. flight: Emirates?") == (None, None)
        assert _wish("Please book lounge access for my 5 p.m. flight on Emirates") == (None, None)
        assert _wish("Please book lounge access for my 5:30 p.m. flight on Emirates") == (None, None)
        assert _wish("Please book lounge access for my 5 pm flight on Emirates") == (None, None)
        assert _wish("Please book lounge access and a 5 p.m. flight on Emirates") == ("Emirates", None)
        # ... a question whether there are flights asks for them, the service said before the names: "Do you have
        # flights with Wi-Fi on Emirates?" asked for nothing. Controls: the service after the names, and questions
        # about what the ticket or the flights hold
        assert _wish("Do you have flights with Wi-Fi on Emirates?") == ("Emirates", None)
        assert _wish("Do you have any flights with Wi-Fi on Emirates?") == ("Emirates", None)
        assert _wish("Are there flights with Wi-Fi on Emirates?") == ("Emirates", None)
        assert _wish("Is there a direct flight with Wi-Fi on Emirates?") == ("Emirates", None)
        assert _wish("Do you have flights on Emirates with Wi-Fi?") == ("Emirates", None)
        assert _wish("Does the ticket include Wi-Fi on Emirates?") == (None, None)
        assert _wish("Do the flights have Wi-Fi on Emirates?") == (None, None)
        assert _wish("Has the flight got Wi-Fi on Emirates?") == (None, None)
        assert _wish("Do you have Wi-Fi on Emirates?") == (None, None)
        assert _wish("Is there Wi-Fi on Emirates?") == (None, None)

    def test_round_52_relative_dates_objects_joined_flight_kinds_and_past_nouns(self):
        # CodeRabbit #321, round 52: a date said with "next" or "this" after the word that heads it limits the date, as
        # "until Friday" does: "I can't fly with Delta until next Friday or book United" refused Delta and asked for
        # United. Controls: the date without "next", a sentence's end after it, "next Friday" alone, and no date
        assert _wish("I can't fly with Delta until next Friday or book United") == (None, "United")
        assert _wish("I can't fly with Delta until Friday or book United") == (None, "United")
        assert _wish("I can't fly with Delta before next week or book United") == (None, "United")
        assert _wish("I can't fly with Delta by this weekend or book United") == (None, "United")
        assert _wish("I can't fly with Delta until next Friday. Book United.") == ("United", None)
        assert _wish("I can't fly with Delta next Friday or book United") == (None, "United")
        assert _wish("I can't fly with Delta until next Friday") == (None, None)
        assert _wish("I can't fly with Delta") == (None, "Delta")
        # ... an "and" that joins a second thing booked keeps the request over it: "Please book lounge access and a
        # flight on Emirates for the same route we flew last time" asked for nothing, its "flew" read. Controls: a
        # clause hung on the names, a new clause after the "and", the booking alone, and a booking held
        assert _wish("Please book lounge access and a flight on Emirates for the same route we flew last time") == (
            "Emirates", None)
        assert _wish("Please book a hotel and two business class seats on Emirates for the route we flew last "
                     "time") == ("Emirates", None)
        assert _wish("Please book a hotel, Delta One, which we flew last time, was great.") == (None, None)
        assert _wish("Please book a hotel and we flew Delta last time") == (None, None)
        assert _wish("Please book lounge access and a flight on Emirates") == ("Emirates", None)
        assert _wish("We booked lounge access and a flight on Emirates") == (None, None)
        # ... the kind of flight said before "flight": "I don't want to book an Emirates direct flight" refused nothing.
        # Controls: the flight alone, a suite named after the airline, and the request
        assert _wish("I don't want to book an Emirates direct flight") == (None, "Emirates")
        assert _wish("I don't want to book an Emirates nonstop flight") == (None, "Emirates")
        assert _wish("I don't want to book an Emirates non-stop flight") == (None, "Emirates")
        assert _wish("I don't want to book an Emirates one-way ticket") == (None, "Emirates")
        assert _wish("I don't want to book an Emirates flight") == (None, "Emirates")
        assert _wish("I don't want to book an Emirates Palace suite") == (None, None)
        assert _wish("I don't want to book an Emirates direct lounge pass") == (None, None)
        assert _wish("Please book an Emirates direct flight") == ("Emirates", None)
        # ... and a wish said as a noun after "used to have": "We used to have a preference for Delta" asked for Delta.
        # Controls: the wish now, with and without its adjective, and the habit said with the verb
        assert _wish("We used to have a preference for Delta") == (None, None)
        assert _wish("We used to have a strong preference for Delta") == (None, None)
        assert _wish("We have a preference for Delta") == ("Delta", None)
        assert _wish("We have a strong preference for Delta") == ("Delta", None)
        assert _wish("We used to prefer Delta") == (None, None)
        assert _wish("We used to have a preference for Delta but now prefer Emirates") == ("Emirates", None)

    def test_an_airline_with_a_verb_of_its_own_is_out_of_the_list_before(self):
        # CodeRabbit #321: after a comma or an "and", an airline with its own verb heads its own clause: no name of the
        # refusal before it, which takes the airlines before it alone.
        assert _wish("I won't fly Spirit, and Delta is fine") == ("Delta", "Spirit")
        # ... read on the name's own line: a question on the line below is no verb of the name's (CodeRabbit #321,
        # round 48: "Is" made Delta's own clause, and Delta was asked for). Control: the verb on its line
        assert _wish("I won't fly Spirit and Delta\nIs there another option?") == (None, "Spirit, Delta")
        assert _wish("I won't fly Spirit and Delta is fine\nIs there another option?") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit, Delta is fine") == ("Delta", "Spirit")
        assert _wish("No Spirit, Frontier and Delta is fine") == ("Delta", "Spirit, Frontier")
        assert _wish("I won't fly Spirit, and Delta Airlines is fine") == ("Delta", "Spirit")
        # CodeRabbit #321: ... also after the words of the refused name the names do not take ("Airlines")
        assert _wish("I won't fly Spirit Airlines, and Delta is fine") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit Airlines and Delta") == (None, "Spirit, Delta")
        assert _wish("I won't fly Spirit and Delta is expensive") == (None, "Spirit")
        # CodeRabbit #321: ... also a verb of having or doing.
        assert _wish("I won't fly Spirit, and Delta has better times") == (None, "Spirit")
        assert _wish("I won't fly Spirit and Delta have better times") == (None, "Spirit")
        assert _wish("I won't fly Spirit, and Delta offers more legroom") == (None, "Spirit")
        # CodeRabbit #321: ... and "are", whose "are fine" asks for the airline (_AIRLINE_ASK_AFTER_RE); without it both
        # names stay in the refusal (the control below).
        assert _wish("I won't fly Spirit, and Emirates are fine") == ("Emirates", "Spirit")
        assert _wish("I won't fly Spirit and Emirates") == (None, "Spirit, Emirates")
        # CodeRabbit #321: ... and a modal before "work", as before "be", also after "Air Lines", which asks for the
        # airline as "would be fine" does (CodeRabbit #321).
        assert _wish("I won't fly Spirit, and Delta would work") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit, and Delta will work") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit Air Lines, and Delta would work") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit, and Delta Air Lines would work") == ("Delta", "Spirit")
        assert _wish("Delta would work") == ("Delta", None)
        # Controls: a question of whether it would, and a "won't", ask for nothing.
        assert _wish("Would Delta work?") == (None, None)
        assert _wish("Delta won't work") == (None, None)
        # Controls: with no verb of its own the airline stays in the list, and after an "or" the verb is the list's.
        assert _wish("I won't fly Spirit and Delta") == (None, "Spirit, Delta")
        assert _wish("No Spirit, Frontier or Delta") == (None, "Spirit, Frontier, Delta")
        assert _wish("Emirates or Qatar is fine") == ("Emirates or Qatar", None)
        assert _wish("I won't fly Spirit and Delta for work") == (None, "Spirit, Delta")

    def test_a_bare_verb_joined_to_a_refused_list_keeps_the_negation(self):
        # CodeRabbit #321: a flight verb after "and" or "or" is the negated request's, also with an airline of its own
        # after it: both are refused, as with the two names in one list.
        assert _wish("I won't fly Spirit or book Delta") == (None, "Spirit, Delta")
        assert _wish("I won't fly Spirit and book Delta") == (None, "Spirit, Delta")
        assert _wish("I won't fly Spirit, or book a flight on Delta") == (None, "Spirit, Delta")
        assert _wish("We won't book Spirit Airlines or ever fly Delta") == (None, "Spirit, Delta")
        assert _wish("I don't want to fly Spirit and then book Delta") == (None, "Spirit, Delta")
        # ... and on, a third verb joined to the second keeping it too
        assert _wish("I won't fly Spirit or book Delta or book United") == (None, "Spirit, Delta, United")
        # ... an adverb that softens the negation there refuses nothing more, nor asks
        assert _wish("I won't fly Spirit or necessarily book Delta") == (None, "Spirit")
        # ... and the negation goes on past the softened verb: a bare verb joined after it is refused too, while a
        # sentence's end before it asks anew (CodeRabbit #321)
        assert _wish("I won't fly Spirit or necessarily book Delta or fly United") == (None, "Spirit, United")
        assert _wish("I won't fly Spirit or necessarily book Delta. Fly United") == ("United", "Spirit")
        # ... and a comma before "or", with or without a space after it, joins the verb as a space does
        # (CodeRabbit #321); a "but" after the comma still asks anew
        assert _wish("I won't fly Spirit,or book Delta") == (None, "Spirit, Delta")
        assert _wish("I won't fly Spirit , or book Delta") == (None, "Spirit, Delta")
        assert _wish("I won't fly Spirit, but book Delta") == ("Delta", "Spirit")
        # ... and an "again" or an "anymore" after the names ends no negation (CodeRabbit #321); a new request after it
        # still asks anew
        assert _wish("I won't fly Spirit again or book Delta") == (None, "Spirit, Delta")
        assert _wish("I won't fly Spirit ever again, or book Delta") == (None, "Spirit, Delta")
        assert _wish("I won't fly Spirit anymore or book Delta") == (None, "Spirit, Delta")
        assert _wish("I won't fly Spirit again and please book Delta") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit again or necessarily book Delta") == (None, "Spirit")
        # ... and the negation goes on past a list a time after it leaves unrefused: a bare verb joined after the time
        # is refused, whatever words the time has, while a new request after it asks anew (CodeRabbit #321, round 36)
        assert _wish("I won't fly Spirit or book Delta on Friday or fly United") == (None, "Spirit, United")
        assert _wish("I won't fly Spirit or book Delta on Friday morning or fly United") == (None, "Spirit, United")
        assert _wish("I won't fly Spirit or book Delta on the 5th or fly United") == (None, "Spirit, United")
        assert _wish("I won't fly Spirit or book Delta on 12/20 or fly United") == (None, "Spirit, United")
        assert _wish("I can't fly with Delta on Friday or book United") == (None, "United")
        assert _wish("I won't fly Spirit or book Delta on Friday and please fly United") == ("United", "Spirit")
        assert _wish("I won't fly Spirit or book Delta on Friday. Fly United") == ("United", "Spirit")
        # ... and so past a softened verb with a time after its names (CodeRabbit #321, round 37: on 89099c1 United was
        # asked for), a new request still asking anew
        assert _wish("I won't fly Spirit or necessarily book Delta on Friday or fly United") == (None, "Spirit, United")
        assert _wish("I won't fly Spirit or necessarily book Delta on Friday and please fly United") == ("United",
                                                                                                         "Spirit")
        # ... a date in figures ends before the sentence's end: the next sentence is no verb joined to the negation
        # (CodeRabbit #321, round 37: on 89099c1 United was refused)
        assert _wish("I can't fly with Delta on 12/20. Or fly United instead.") == ("United", None)
        # ... and a day said with its month is read with it, either way round, the negation going on past it
        # (CodeRabbit #321, round 38: on 770e43f "20" was read as the next words, and United was asked for); the
        # sentence's end still ends it, and a new request asks anew
        assert _wish("I can't fly with Delta on December 20 or book United") == (None, "United")
        assert _wish("I can't fly with Delta on Dec 20th or book United") == (None, "United")
        assert _wish("I can't fly with Delta on the 20th of December or book United") == (None, "United")
        assert _wish("I can't fly on December 20 with Delta or book United") == (None, "United")
        assert _wish("I can't fly with Delta on December 20. Or fly United instead.") == ("United", None)
        assert _wish("I can't fly with Delta on December 20 and please fly United") == ("United", None)
        # ... and so with its year (CodeRabbit #321, round 45: on d184f62 ", 2027" was read as the next words, and
        # United was asked for); the period after the year still ends the sentence, and a new request asks anew
        assert _wish("I can't fly with Delta on December 20, 2027 or book United") == (None, "United")
        assert _wish("I can't fly with Delta on December 20th 2027 or book United") == (None, "United")
        assert _wish("I can't fly with Delta in December 2027 or book United") == (None, "United")
        assert _wish("I can't fly with Delta on the 20th of December, 2027 or book United") == (None, "United")
        assert _wish("I can't fly with Delta on December 20, 2027. Book United") == ("United", None)
        assert _wish("I can't fly with Delta on December 20, 2027 and please fly United") == ("United", None)
        # ... and before the names too: the comma before the year is the date's own, and the negation goes on past
        # it (CodeRabbit #321, round 46: on cad3e16 the comma ended it, "with Delta" asked for Delta and United was
        # not refused). Controls: a comma that ends the date, or one with no year after it, still ends the negation,
        # and the request after it asks
        assert _wish("I can't fly on December 20, 2027 with Delta or book United") == (None, "United")
        assert _wish("I can't fly on Dec 20th, 2027 with Delta or book United") == (None, "United")
        assert _wish("I can't fly in December, 2027 with Delta or book United") == (None, "United")
        assert _wish("I can't fly on 20 December, 2027 with Delta or book United") == (None, "United")
        assert _wish("I can't fly tomorrow, please book Delta.") == ("Delta", None)
        assert _wish("I can't fly on December 20, please book Delta.") == ("Delta", None)
        assert _wish("I can't fly on December 20, 2027, please book Delta.") == ("Delta", None)
        # ... and the period of a month written short before its day, "Dec. 20", on either side of the names (CodeRabbit
        # #321, round 47: before them it ended the negation and Delta was asked for; after them the date was read to
        # "Dec" and United was asked for). Controls: a period after the whole date still ends the sentence
        assert _wish("I can't fly on Dec. 20 with Delta or book United") == (None, "United")
        assert _wish("I can't fly with Delta on Dec. 20 or book United") == (None, "United")
        assert _wish("I can't fly with Delta on Sept. 3rd or book United") == (None, "United")
        assert _wish("I can't fly with Delta on Dec. 20. Book United") == ("United", None)
        assert _wish("I can't fly on Dec. 20. Please book Delta.") == ("Delta", None)
        # ... and a time in figures takes its "am" or "pm" (CodeRabbit #321, round 39: on 79e910e "pm" was read as the
        # next words, and United was asked for); the period of "p.m." still ends the sentence
        assert _wish("I can't fly with Delta at 5 pm or book United") == (None, "United")
        assert _wish("I can't fly with Delta at 5:30 PM or book United") == (None, "United")
        assert _wish("I can't fly with Delta at 5 p.m or book United") == (None, "United")
        assert _wish("I can't fly with Delta at 5 pm. Book United") == ("United", None)
        assert _wish("I can't fly with Delta at 5 p.m. Book United") == ("United", None)
        assert _wish("I can't fly with Delta at 5pm or book United") == (None, "United")
        # ... the period of "p.m." too, when the words go on in lower case (CodeRabbit #321, round 41: on 9798d57 ". or
        # book United" was a new sentence, and United was asked for); a capital after it still starts one
        assert _wish("I can't fly with Delta at 5 p.m. or book United") == (None, "United")
        assert _wish("I can't fly with Delta at 5 p.m. and then book United") == (None, "United")
        assert _wish("I can't fly with Delta at 5 p.m. Book United please") == ("United", None)
        assert _wish("I can't fly with Delta at 5 a.m. And please fly United") == ("United", None)
        assert _wish("I can't fly with Delta at 5 p.m. Or book United") == ("United", None)
        # ... with no space before "p.m." too (CodeRabbit #321, round 43: on c3217d6 "5p.m" was read as one run of
        # figures and letters, the period left, and United was asked for); the capital after it still starts anew
        assert _wish("I can't fly with Delta at 5p.m. or book United") == (None, "United")
        assert _wish("I can't fly with Delta at 5:30p.m. or book United") == (None, "United")
        assert _wish("I can't fly with Delta at 5p.m. Book United please") == ("United", None)
        # ... and a time with seconds, which the clock pattern does not read, still leaves the period of "p.m." to the
        # sentence by the case of the next word: with the clock read first (round 43), the cases above no longer
        # reached the period's rule for other times
        assert _wish("I can't fly with Delta at 5:30:00 p.m. or book United") == (None, "United")
        assert _wish("I can't fly with Delta at 5:30:00 p.m. Or book United") == ("United", None)
        # ... and a time on the line after the names is no time of the refusal: that line starts anew (CodeRabbit
        # #321, round 43: on c3217d6 "Tomorrow" was read as the refusal's time, and Delta was refused at it alone); a
        # time on the names' line still is
        assert _wish("I won't fly Delta\nTomorrow please book United instead") == ("United", "Delta")
        assert _wish("I won't fly Delta\r\nTomorrow please book United instead") == ("United", "Delta")
        assert _wish("I won't fly Delta tomorrow\nplease book United") == ("United", None)
        assert _wish("I won't fly Delta tomorrow") == (None, None)
        # ... and a verb on a line of its own after a refusal is no verb joined to it, plain or softened (CodeRabbit
        # #321, round 42: on cc5db3f Delta was refused); on one line it still is
        assert _wish("I won't fly Spirit\n\nOr book Delta instead.") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit\r\nor book Delta") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit or book Delta") == (None, "Spirit, Delta")
        assert _wish("I won't necessarily fly Delta\nor book United") == ("United", None)
        assert _wish("I won't necessarily fly Delta or book United") == (None, None)
        # ... and a negation with its own subject after "and", "or" or "so" starts a clause of its own, the one before
        # ending there (CodeRabbit #321, round 42: on cc5db3f the "can't fly" went on to "or fly United"); with no
        # subject it is one negated request, and a negated clause of its own still refuses
        assert _wish("I can't fly tomorrow and I won't necessarily book Delta or fly United") == (None, None)
        assert _wish("I can't fly tomorrow and I won't book Delta") == (None, "Delta")
        assert _wish("I won't fly Spirit and I won't book Delta") == (None, "Spirit, Delta")
        assert _wish("We won't book and fly Emirates") == (None, "Emirates")
        # ... and "now" is a time too (CodeRabbit #321, round 40)
        assert _wish("I can't fly with Delta now or book United") == (None, "United")
        # ... and a colon or period that is no time's still ends the negation (controls, round 40): a new sentence or
        # a heading after a time, and a colon after words
        assert _wish("I can't fly at 5:30 PM with Delta. Book United") == ("United", None)
        assert _wish("I can't fly at 5 p.m. Book Delta please") == ("Delta", None)
        assert _wish("I can't fly at 5p.m. Book Delta please") == ("Delta", None)
        assert _wish("I can't fly tomorrow: book Delta") == ("Delta", None)
        assert _wish("Airlines to avoid: Delta") == (None, "Delta")
        # ... and three verbs joined, then a new request, ask anew (control, round 40)
        assert _wish("We won't book or reserve and then please fly Emirates") == ("Emirates", None)
        assert _wish("We won't book, please fly Emirates") == ("Emirates", None)
        # ... and a time before the names keeps the negation for a verb joined after them, as a time after them does
        # (CodeRabbit #321, round 37: on 89099c1 United was asked for); a new request asks anew, and a softened
        # negation refuses nothing
        assert _wish("I can't fly on Friday with Delta or book United") == (None, "United")
        assert _wish("I can't fly on Friday with Delta and please fly United") == ("United", None)
        # ... nor asks for anything, the bare verbs joined after it neutral too (CodeRabbit #321, round 39: on 79e910e
        # "or book" asked for United), past a time after the names as well; a new request still asks, and a whole
        # negation softened only at a later verb still refuses the verb after that one
        assert _wish("I won't necessarily fly Delta or book United") == (None, None)
        assert _wish("I won't necessarily fly Delta or book United or fly Qatar") == (None, None)
        assert _wish("I won't necessarily fly Delta on Friday or book United") == (None, None)
        assert _wish("I won't necessarily fly Delta, but please book United.") == ("United", None)
        assert _wish("I won't necessarily fly Delta. Book United") == ("United", None)
        assert _wish("I won't fly Spirit or necessarily book Delta or fly United") == (None, "Spirit, United")
        # Controls: a new request, a "but", a sentence's end, a refusal said with no negated verb ("avoid", "No") and a
        # service of the names after the verb leave the second airline out of the refusal.
        assert _wish("I won't fly Spirit and please book Delta") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit and I want to book Delta") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit but book Delta") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit. Book Delta") == ("Delta", "Spirit")
        assert _wish("I'd avoid Spirit and book Delta") == ("Delta", "Spirit")
        assert _wish("No Spirit or book Delta") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit or book Emirates lounge access") == (None, "Spirit")
        # ... nor does a verb joined to a list that was not refused, after a refused one
        assert _wish("I won't fly Spirit. Book Delta or book United") == ("Delta", "Spirit")
        assert _wish("I won't fly Spirit but book Delta or book United") == ("Delta", "Spirit")

    def test_a_colon_after_other_words_carries_no_refusal(self):
        # Control (CodeRabbit #321): "no more" before a colon that ends in "hours" refuses no airline.
        assert _wish("no more than 20 hours: United, first") == ("United", None)

    def test_a_wish_in_words_stands_beside_a_flight_had(self):
        # Control (CodeRabbit #321): the flight had keeps Delta out; the wish said for United stands.
        assert _wish("We flew with Delta last time but prefer United") == ("United", None)
        assert _wish("We flew with Delta One last time and want United Polaris now") == ("United", None)
        # CodeRabbit #321: the past told in a clause hung on the names; the request said apart stands.
        assert _wish("Delta One, which we flew last time, was great, but want United Polaris now") == ("United", None)

    def test_the_wishes_said_before_are_read_as_before(self):
        assert _wish("I prefer Emirates and never again Spirit") == ("Emirates", "Spirit")
        assert _wish("I never fly Spirit. Qatar Airways or Singapore Airlines preferred") == (
            "Qatar Airways or Singapore Airlines", "Spirit")
        assert _wish("Japan Airlines please") == ("Japan Airlines", None)

    def test_the_newer_word_on_an_airline_stands_on_the_lead(self):
        # CodeRabbit #321: the lead's signals never hold an airline both preferred and avoided: a refusal in a newer
        # message takes it from the older preference, and a wish takes it from the older refusals.
        def merged(old, new):
            out = {**old, **new}
            settle_airlines(out, new)
            return out

        assert merged({"airline_preference": "Delta or Emirates"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Emirates", "airline_avoid": "Delta"}
        # CodeRabbit #321: a preference stored through the API with an "or" in capitals is two names too.
        assert merged({"airline_preference": "Delta OR Emirates"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Emirates", "airline_avoid": "Delta"}
        assert merged({"airline_preference": "Qatar Airways"}, {"airline_avoid": "Qatar"}) == {"airline_avoid": "Qatar"}
        assert merged({"airline_avoid": "Spirit, Delta"}, {"airline_preference": "Delta"}) == {
            "airline_avoid": "Spirit", "airline_preference": "Delta"}
        assert merged({"airline_avoid": "Delta"}, {"airline_preference": "Delta"}) == {"airline_preference": "Delta"}
        # Controls: other airlines stay; a message that says both is read whole already; one with no airline
        # changes nothing.
        assert merged({"airline_preference": "Delta"}, {"airline_avoid": "Spirit"}) == {
            "airline_preference": "Delta", "airline_avoid": "Spirit"}
        assert merged({"airline_avoid": "Delta"}, {"airline_preference": "Emirates", "airline_avoid": "Spirit"}) == {
            "airline_preference": "Emirates", "airline_avoid": "Spirit"}
        assert merged({"airline_preference": "Delta", "airline_avoid": "Spirit"}, {"budget_hint": "5k"}) == {
            "airline_preference": "Delta", "airline_avoid": "Spirit", "budget_hint": "5k"}
        # CodeRabbit #321: a name stored through the lead's API in another form of the airline's, as the reader shows
        # it ("Cathay" for "Cathay Pacific", "Ethihad" for "Etihad") or with the words after its name ("Swiss
        # International Air Lines", "Cathay Pacific Airways"), is the same airline.
        assert merged({"airline_preference": "Cathay"}, {"airline_avoid": "Cathay Pacific"}) == {
            "airline_avoid": "Cathay Pacific"}
        assert merged({"airline_avoid": "Cathy pacific, Spirit"}, {"airline_preference": "Cathay Pacific"}) == {
            "airline_avoid": "Spirit", "airline_preference": "Cathay Pacific"}
        assert merged({"airline_preference": "Ethihad"}, {"airline_avoid": "Etihad"}) == {"airline_avoid": "Etihad"}
        assert merged({"airline_preference": "Swiss International Air Lines"}, {"airline_avoid": "Swiss"}) == {
            "airline_avoid": "Swiss"}
        assert merged({"airline_preference": "Cathay Pacific Airways"}, {"airline_avoid": "Cathay Pacific"}) == {
            "airline_avoid": "Cathay Pacific"}
        # CodeRabbit #321: ... also a form the reader shows as another said with the words after the airline's name.
        assert merged({"airline_preference": "Ethihad Airways"}, {"airline_avoid": "Etihad"}) == {
            "airline_avoid": "Etihad"}
        assert merged({"airline_preference": "Cathy Pacific Airways"}, {"airline_avoid": "Cathay Pacific"}) == {
            "airline_avoid": "Cathay Pacific"}
        assert merged({"airline_avoid": "Cathay Airways, Spirit"}, {"airline_preference": "Cathay Pacific"}) == {
            "airline_avoid": "Spirit", "airline_preference": "Cathay Pacific"}
        # Controls: two airlines whose names share a word stay two.
        assert merged({"airline_preference": "Air France"}, {"airline_avoid": "Air Canada"}) == {
            "airline_preference": "Air France", "airline_avoid": "Air Canada"}
        assert merged({"airline_preference": "Virgin Atlantic"}, {"airline_avoid": "Virgin Australia"}) == {
            "airline_preference": "Virgin Atlantic", "airline_avoid": "Virgin Australia"}
        assert merged({"airline_preference": "Air France Airlines"}, {"airline_avoid": "Air Canada"}) == {
            "airline_preference": "Air France Airlines", "airline_avoid": "Air Canada"}
        # CodeRabbit #321: a stored value that is no text (a list the lead's API took) names no airline and stays as
        # it is; nothing raises, so the turn's other fields are saved.
        assert merged({"airline_preference": ["Delta"]}, {"airline_avoid": "Delta"}) == {
            "airline_preference": ["Delta"], "airline_avoid": "Delta"}
        assert merged({"airline_avoid": {"name": "Delta"}}, {"airline_preference": "Delta"}) == {
            "airline_avoid": {"name": "Delta"}, "airline_preference": "Delta"}
        # ... nor does one of the turn's that is no text (a list a caller passed, kept as it came): the older text stays.
        assert merged({"airline_preference": "Delta"}, {"airline_avoid": ["Delta"]}) == {
            "airline_preference": "Delta", "airline_avoid": ["Delta"]}
        # CodeRabbit #321: names stored through the lead's API with a "/" between them are names each.
        assert merged({"airline_preference": "Delta / Emirates"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Emirates", "airline_avoid": "Delta"}
        assert merged({"airline_avoid": "Spirit/Delta"}, {"airline_preference": "Delta"}) == {
            "airline_avoid": "Spirit", "airline_preference": "Delta"}
        # CodeRabbit #321: ... and so are names with an "and" or a "&" between them, one of them an airline the reader
        # knows, with or without the words after its name, in the stored list or in the newer word.
        assert merged({"airline_preference": "Delta and Emirates"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Emirates", "airline_avoid": "Delta"}
        assert merged({"airline_preference": "Delta & Emirates"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Emirates", "airline_avoid": "Delta"}
        assert merged({"airline_preference": "Delta Air Lines and Emirates"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Emirates", "airline_avoid": "Delta"}
        assert merged({"airline_preference": "Delta and Acme Air"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Acme Air", "airline_avoid": "Delta"}
        assert merged({"airline_preference": "Delta Air Lines and Acme Air"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Acme Air", "airline_avoid": "Delta"}
        assert merged({"airline_avoid": "Spirit and Delta"}, {"airline_preference": "Delta"}) == {
            "airline_avoid": "Spirit", "airline_preference": "Delta"}
        assert merged({"airline_preference": "Delta or Emirates"}, {"airline_avoid": "Spirit and Delta"}) == {
            "airline_preference": "Emirates", "airline_avoid": "Spirit and Delta"}
        # CodeRabbit #321: a comma and the "and" or "or" after it are one separator, also with no space after the
        # comma; a name that starts with "or" or "and" after a comma stays whole.
        assert merged({"airline_preference": "Delta, and Emirates"}, {"airline_avoid": "Emirates"}) == {
            "airline_preference": "Delta", "airline_avoid": "Emirates"}
        assert merged({"airline_preference": "Delta,or Emirates"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Emirates", "airline_avoid": "Delta"}
        assert merged({"airline_avoid": "Spirit, and Delta"}, {"airline_preference": "Delta"}) == {
            "airline_avoid": "Spirit", "airline_preference": "Delta"}
        assert merged({"airline_preference": "Delta, Oregon Air"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Oregon Air", "airline_avoid": "Delta"}
        # Controls: a name of the API's own with "and" in it, no part of it an airline the reader knows, is one name,
        # left whole by a refusal of another airline and taken whole by a refusal of itself.
        assert merged({"airline_preference": "Trinidad and Tobago Airways"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Trinidad and Tobago Airways", "airline_avoid": "Delta"}
        # ... also in a list beside an airline the reader knows: the refusal of that airline leaves the name whole,
        # where a split at every "and" left "Trinidad or Tobago Airways"; two airlines the reader knows are two names
        # (CodeRabbit #321)
        assert merged({"airline_preference": "Trinidad and Tobago Airways and Delta"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Trinidad and Tobago Airways", "airline_avoid": "Delta"}
        assert merged({"airline_preference": "Delta and Trinidad and Tobago Airways"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Trinidad and Tobago Airways", "airline_avoid": "Delta"}
        assert merged({"airline_preference": "Delta and Emirates"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Emirates", "airline_avoid": "Delta"}
        assert merged({"airline_avoid": "Trinidad and Tobago Airways and Delta"}, {"airline_preference": "Delta"}) == {
            "airline_avoid": "Trinidad and Tobago Airways", "airline_preference": "Delta"}
        assert merged({"airline_preference": "Trinidad and Tobago Airways"},
                      {"airline_avoid": "Trinidad and Tobago Airways"}) == {
            "airline_avoid": "Trinidad and Tobago Airways"}
        # ... and a refusal of a name its words end in takes no part of it: the name is not split, so "Tobago Airways"
        # is not read as one of two names (CodeRabbit #321)
        assert merged({"airline_preference": "Trinidad and Tobago Airways"}, {"airline_avoid": "Tobago Airways"}) == {
            "airline_preference": "Trinidad and Tobago Airways", "airline_avoid": "Tobago Airways"}
        # CodeRabbit #321: a part of a stored list the reader knows by the one name it gives it (Swiss International
        # Air Lines is Swiss) splits the list, so the refusal of Swiss takes that part alone.
        assert merged({"airline_preference": "Swiss International Air Lines and Acme Air"},
                      {"airline_avoid": "Swiss"}) == {"airline_preference": "Acme Air", "airline_avoid": "Swiss"}
        # ... and so does a known name with the words after an airline's name the names do not take, which its one name
        # alone would not give: "ANA" is read in capitals only (CodeRabbit #321)
        assert merged({"airline_preference": "ANA Airlines and Acme Air"}, {"airline_avoid": "ANA"}) == {
            "airline_preference": "Acme Air", "airline_avoid": "ANA"}
        # ... and so in any case in a stored field, where the staff may write "ana airlines": the chat reads "ANA" only
        # in capitals, so "Ana" there stays a person (CodeRabbit #321)
        assert merged({"airline_preference": "ana airlines and Acme Air"}, {"airline_avoid": "ANA"}) == {
            "airline_preference": "Acme Air", "airline_avoid": "ANA"}
        # ... also by the one name the airline's full name gives (_airline_key, in lower case): "ANA International
        # Airlines" is ANA (CodeRabbit #321)
        assert merged({"airline_preference": "ANA International Airlines and Acme Air"}, {"airline_avoid": "ANA"}) == {
            "airline_preference": "Acme Air", "airline_avoid": "ANA"}
        # ... and by the one name an airline the reader knows gives (_KNOWN_AIRLINE_KEYS): "Korean" is Korean Air,
        # which the chat reads in full only (CodeRabbit #321, round 41: on 9798d57 "Korean and Acme Air" stayed one
        # name, which the refusal of Korean Air left whole)
        assert merged({"airline_preference": "Korean and Acme Air"}, {"airline_avoid": "Korean Air"}) == {
            "airline_preference": "Acme Air", "airline_avoid": "Korean Air"}
        assert merged({"airline_preference": "Acme Air and Korean"}, {"airline_avoid": "Korean Air"}) == {
            "airline_preference": "Acme Air", "airline_avoid": "Korean Air"}
        assert merged({"airline_avoid": "Ethiopian and Acme Air"}, {"airline_preference": "Ethiopian Airlines"}) == {
            "airline_avoid": "Acme Air", "airline_preference": "Ethiopian Airlines"}
        # Controls (round 41): a name of the API's own none of whose parts gives the one name of an airline the reader
        # knows stays whole beside it, and a refusal of another airline leaves the list as written
        assert merged({"airline_preference": "Trinidad and Tobago Airways and Korean"},
                      {"airline_avoid": "Korean Air"}) == {
            "airline_preference": "Trinidad and Tobago Airways", "airline_avoid": "Korean Air"}
        assert merged({"airline_preference": "Korean and Acme Air"}, {"airline_avoid": "Delta"}) == {
            "airline_preference": "Korean and Acme Air", "airline_avoid": "Delta"}
        # Controls: a refusal of another airline leaves that list whole, as written, and so it leaves any list it takes
        # nothing from, its "and" kept (CodeRabbit #321).
        assert merged({"airline_preference": "Swiss International Air Lines and Acme Air"},
                      {"airline_avoid": "Delta"}) == {
            "airline_preference": "Swiss International Air Lines and Acme Air", "airline_avoid": "Delta"}
        assert merged({"airline_preference": "Delta and Emirates"}, {"airline_avoid": "Spirit"}) == {
            "airline_preference": "Delta and Emirates", "airline_avoid": "Spirit"}

    @pytest.mark.asyncio
    async def test_a_long_list_of_airlines_reaches_the_lead_whole(self):
        # CodeRabbit #321: a refusal of ten airlines and Emirates runs past 200 characters; the list reaches the lead
        # whole, so Emirates, past the 200th character, still takes the older preference for it. A text of another
        # signal is still cut at 200.
        e = extract_entities("No Singapore Airlines, American Airlines, Philippine Airlines, Malaysia Airlines, Ethiopian "
                             "Airlines, Brussels Airlines, LOT Polish Airlines, Turkish Airlines, Vietnam Airlines, "
                             "Hawaiian Airlines or Emirates")
        assert e.airline_avoid.endswith(", Emirates") and len(e.airline_avoid) > 200
        new = signals_from_entities({"airline_avoid": e.airline_avoid})
        assert new == {"airline_avoid": e.airline_avoid}
        out = {"airline_preference": "Emirates or Qatar", **new}
        settle_airlines(out, new)
        assert out == {"airline_preference": "Qatar", "airline_avoid": e.airline_avoid}
        assert signals_from_entities({"must_haves": "x" * 300}) == {"must_haves": "x" * 200}
        # CodeRabbit #321: ... and the chat turn's own write holds the whole list, the older preference for Emirates
        # gone, as the lead is written (lead_service.update_lead_from_entities), not only as settle_airlines gives it
        written = await _lead_after({"airline_preference": "Emirates or Qatar"}, {"airline_avoid": e.airline_avoid})
        assert written["intent_signals"] == {"airline_preference": "Qatar", "airline_avoid": e.airline_avoid}

    @pytest.mark.asyncio
    async def test_a_chat_turn_keeps_the_newer_word_on_an_airline(self):
        # CodeRabbit #321: the turn's own merge settles the two fields, so the notes, the summary and the card read
        # one word on the airline.
        assert await _signals_after({"airline_preference": "Delta"}, "Actually, no Delta.") == {"airline_avoid": "Delta"}
        assert await _signals_after({"airline_avoid": "Delta"}, "Please book Delta") == {"airline_preference": "Delta"}
        # Control: a refusal of another airline leaves the preference.
        assert await _signals_after({"airline_preference": "Delta"}, "No Spirit") == {
            "airline_preference": "Delta", "airline_avoid": "Spirit"}
        # CodeRabbit #321: a preference stored as a list (the lead's API takes intent_signals as they come) does not
        # stop the turn: the update reports the write saved (_signals_after), and the refusal is written beside it.
        assert await _signals_after({"airline_preference": ["Delta"]}, "Actually, no Delta.") == {
            "airline_preference": ["Delta"], "airline_avoid": "Delta"}

    @pytest.mark.asyncio
    async def test_a_stored_airline_that_is_no_text_leaves_the_turn_saved(self):
        # CodeRabbit #321: with a list stored under airline_preference, a turn that refuses Delta and names a
        # destination saves the destination too; on 5018c03 the merge raised TypeError and the turn saved nothing.
        from app.db import supabase as db
        from app.services import lead_service

        lead = {"id": "L1", "conversation_id": "c1", "score": 10, "intent_signals": {"airline_preference": ["Delta"]}}
        other = {"id": "L2", "conversation_id": "c2", "score": 10, "intent_signals": {}}
        tables = {"leads": _Table([other, lead]), "conversations": _Table([{"id": "c1"}])}
        client = MagicMock()
        client.table.side_effect = lambda name: tables[name]

        async def _sync(fn, *_a, **_k):
            return fn()

        with patch.object(db, "get_client", return_value=client), patch.object(db, "_run_sync", _sync):
            saved = await lead_service.update_lead_from_entities(
                "c1", {"airline_avoid": "Delta", "destination": "Paris"})
        assert saved is True
        # the destination and the refusal both written, the stored list beside the refusal as it was (CodeRabbit #321)
        assert any(u.get("destination_code") == "Paris" for u in tables["leads"].updates)
        assert tables["leads"].targets and all(t == [("id", "L1")] for t in tables["leads"].targets)
        written = [u["intent_signals"] for u in tables["leads"].updates if "intent_signals" in u]
        assert written and written[-1] == {"airline_preference": ["Delta"], "airline_avoid": "Delta",
                                           "chat_line_written": "Chat: Avoid=Delta"}

    def test_a_stored_airline_that_is_no_text_is_no_wish_in_the_notes(self):
        # CodeRabbit #321: a list stored under airline_preference beside a newer refusal of Delta stays stored, but the
        # notes show the refusal alone, never "Prefers=['Delta'] | Avoid=Delta"; a list under airline_avoid is not
        # shown either, while the text beside it is.
        line = build_chat_context_line({"airline_preference": ["Delta"], "airline_avoid": "Delta"})
        assert line == "Chat: Avoid=Delta"
        assert build_chat_context_line({"airline_preference": "Emirates", "airline_avoid": ["Delta"]}) == (
            "Chat: Prefers=Emirates")
        assert build_chat_context_line({"airline_preference": ["Delta"]}) is None
        # Control: two texts are both shown.
        assert build_chat_context_line({"airline_preference": "Emirates", "airline_avoid": "Delta"}) == (
            "Chat: Prefers=Emirates | Avoid=Delta")

    @pytest.mark.asyncio
    async def test_the_notes_line_goes_when_no_airline_is_left_to_show(self):
        # CodeRabbit #321: a preference passed as a list replaces "Delta" on the lead but is never shown, so our own
        # "Chat:" line goes with the airline it named; on 20bf490 the notes still said "Prefers=Delta". The notes
        # written by people stay.
        notes = "Called twice, no answer.\nChat: Prefers=Delta"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_preference": ["Emirates"]}, notes)
        assert after == {"intent_signals": {"airline_preference": ["Emirates"]}, "notes": "Called twice, no answer."}
        # Control: a preference said as text writes its own line in the old one's place.
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_preference": "Emirates"}, notes)
        assert after == {"intent_signals": {"airline_preference": "Emirates"},
                         "notes": "Called twice, no answer.\nChat: Prefers=Emirates"}
        # CodeRabbit #321: only the line the stored signals gave goes; a person's own line that starts "Chat: " stays,
        # beside it or alone, and the turn is saved either way.
        staff = "Chat: Client wants a call after 5"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_preference": ["Emirates"]},
                                  f"{staff}\nChat: Prefers=Delta")
        assert after == {"intent_signals": {"airline_preference": ["Emirates"]}, "notes": staff}
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_preference": ["Emirates"]}, staff)
        assert after == {"intent_signals": {"airline_preference": ["Emirates"]}, "notes": staff}
        # Control: a line of ours that no longer reads as the stored signals give it (written for other signals) is no
        # line to take: it stays, as a person's would.
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_preference": ["Emirates"]},
                                  "Chat: Prefers=Qatar")
        assert after["notes"] == "Chat: Prefers=Qatar"
        # CodeRabbit #321: the line written for a stored list before lists were left out of it, "Prefers=['Delta']",
        # goes too, when a turn leaves no line to write; a person's own line stays beside it.
        after = await _lead_after({"airline_preference": ["Delta"]}, {"first_name_asked": True},
                                  f"Called twice, no answer.\nChat: Prefers=['Delta']\n{staff}")
        assert after == {"intent_signals": {"airline_preference": ["Delta"], "first_name_asked": True},
                         "notes": f"Called twice, no answer.\n{staff}"}
        # Controls: such a line written for another list stays, as does the notes' text when no line of ours is there.
        after = await _lead_after({"airline_preference": ["Delta"]}, {"first_name_asked": True},
                                  "Chat: Prefers=['Qatar']")
        assert after["notes"] == "Chat: Prefers=['Qatar']"
        after = await _lead_after({"airline_preference": ["Delta"]}, {"first_name_asked": True}, staff)
        assert after == {"intent_signals": {"airline_preference": ["Delta"], "first_name_asked": True}, "notes": staff}

    @pytest.mark.asyncio
    async def test_a_new_notes_line_keeps_a_person_s_chat_line(self):
        # CodeRabbit #321: with something new to say, the line this service wrote for the stored signals is replaced
        # word for word, and a person's own line that starts "Chat: " stays beside the new one; on c936a83 every line
        # that starts "Chat: " went, the agent's "call after 5" among them.
        staff = "Chat: Client wants a call after 5"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Delta"},
                                  f"{staff}\nChat: Prefers=Delta")
        assert after == {"intent_signals": {"airline_avoid": "Delta"}, "notes": f"{staff}\nChat: Avoid=Delta"}
        # ... and the line written for a stored list before lists were left out of it goes the same way
        after = await _lead_after({"airline_preference": ["Delta"]}, {"airline_avoid": "Qatar"},
                                  f"Chat: Prefers=['Delta']\n{staff}")
        assert after["notes"] == f"{staff}\nChat: Avoid=Qatar"
        # Controls: our line alone is replaced, and a line of ours written for other signals stays, as a person's does.
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Delta"}, "Chat: Prefers=Delta")
        assert after["notes"] == "Chat: Avoid=Delta"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Delta"}, "Chat: Prefers=Qatar")
        assert after["notes"] == "Chat: Prefers=Qatar\nChat: Avoid=Delta"

    @pytest.mark.asyncio
    async def test_our_line_from_before_a_call_back_or_a_card_is_still_ours(self):
        # CodeRabbit #321 (round 34): the call-back branch and the card buttons store contact_channel and price_seen
        # without writing the line again. Our line written before them differs from the stored signals' line in those
        # parts alone, and is replaced; read word for word, it stayed beside the new line, with the old way to reach
        # the client in it.
        staff = "Chat: Client wants a call after 5"
        after = await _lead_after({"airline_preference": "Delta", "contact_channel": "text"},
                                  {"airline_avoid": "Delta"}, f"{staff}\nChat: Prefers=Delta")
        assert after["notes"] == f"{staff}\nChat: Avoid=Delta | Reach by: text"
        after = await _lead_after({"airline_preference": "Delta", "contact_channel": "text"},
                                  {"airline_avoid": "Delta"}, "Chat: Prefers=Delta | Reach by: email")
        assert after["notes"] == "Chat: Avoid=Delta | Reach by: text"
        after = await _lead_after({"airline_preference": "Delta", "price_seen": "$2,500"},
                                  {"airline_avoid": "Delta"}, "Chat: Prefers=Delta | Seen: ~$3,000")
        assert after["notes"] == "Chat: Avoid=Delta | Seen: ~$2,500"
        # Controls: a line whose other parts differ stays, as a person's does, and so does a person's line that
        # starts "Chat: Reach by" beside our line, which has other parts.
        after = await _lead_after({"airline_preference": "Delta", "contact_channel": "text"},
                                  {"airline_avoid": "Delta"}, "Chat: Prefers=Qatar | Reach by: email")
        assert after["notes"] == "Chat: Prefers=Qatar | Reach by: email\nChat: Avoid=Delta | Reach by: text"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Delta"},
                                  "Chat: Reach by: his cell after 6\nChat: Prefers=Delta")
        assert after["notes"] == "Chat: Reach by: his cell after 6\nChat: Avoid=Delta"

    @pytest.mark.asyncio
    async def test_a_line_with_only_the_parts_set_elsewhere_is_no_proof_of_ours(self):
        # CodeRabbit #321 (round 35): with only the way to reach the client stored, our line is "Chat: Reach by: text",
        # and a person's "Chat: Reach by: use the office line after 6" read but for that part was ours as well, and
        # went. Our line word for word goes, the person's stays.
        staff = "Chat: Reach by: use the office line after 6"
        after = await _lead_after({"contact_channel": "text"}, {"airline_avoid": "Delta"},
                                  f"{staff}\nChat: Reach by: text")
        assert after["notes"] == f"{staff}\nChat: Avoid=Delta | Reach by: text"
        # ... and an older line of ours that held only the way to reach the client, changed since by the call-back
        # branch, is not told from a person's: it stays (the price of keeping the person's line)
        after = await _lead_after({"contact_channel": "text"}, {"airline_avoid": "Delta"}, "Chat: Reach by: email")
        assert after["notes"] == "Chat: Reach by: email\nChat: Avoid=Delta | Reach by: text"
        # Control: a line of ours with a part of its own still goes once only the way to reach the client changed
        after = await _lead_after({"airline_preference": "Qatar", "contact_channel": "text"},
                                  {"airline_avoid": "Delta"}, f"{staff}\nChat: Prefers=Qatar | Reach by: email")
        assert after["notes"] == f"{staff}\nChat: Prefers=Qatar | Avoid=Delta | Reach by: text"
        # ... and so with lines given as text alone, read from their text (_cores): nothing but the parts set
        # elsewhere is left of "Chat: Reach by: email" or of our "Chat: Reach by: text", and it is not ours. The lines
        # built from the signals since round 49 hold no line of those parts alone, so only this reading shows it.
        # Control: a line with a part of its own is ours but for the way to reach the client
        from app.services import lead_service
        assert not lead_service._ours("Chat: Reach by: email", ("Chat: Reach by: text",))
        assert lead_service._ours("Chat: Prefers=Qatar | Reach by: email", ("Chat: Prefers=Qatar | Reach by: text",))

    @pytest.mark.asyncio
    async def test_our_line_word_for_word_is_the_only_one_that_goes(self):
        # CodeRabbit #321 (round 36): our "Chat: Prefers=Delta | Reach by: text" and a person's "Chat: Prefers=Delta |
        # Reach by: use the office line after 6" are alike but for the way to reach the client: ours is there word for
        # word, and only it goes; on df267a5 both went
        staff = "Chat: Prefers=Delta | Reach by: use the office line after 6"
        stored = {"airline_preference": "Delta", "contact_channel": "text"}
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, f"Chat: Prefers=Delta | Reach by: text\n{staff}")
        assert after["notes"] == f"{staff}\nChat: Avoid=Delta | Reach by: text"
        # ... and with no line word for word, the person's line, its way to reach the client in words of their own, is
        # never ours (_written_as_ours): it stays, alone (CodeRabbit #321, round 37: on 89099c1 it went) or beside an
        # older line of ours, which goes
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, staff)
        assert after["notes"] == f"{staff}\nChat: Avoid=Delta | Reach by: text"
        after = await _lead_after(stored, {"airline_avoid": "Delta"},
                                  f"Chat: Prefers=Delta | Reach by: whatsapp\n{staff}")
        assert after["notes"] == f"{staff}\nChat: Avoid=Delta | Reach by: text"
        # ... and an older line of ours with a call wanted first, in the order contact_order writes, goes too
        ordered = "Chat: Prefers=Delta | Reach by: call first, then WhatsApp or SMS; no email"
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, f"{ordered}\n{staff}")
        assert after["notes"] == f"{staff}\nChat: Avoid=Delta | Reach by: text"
        # ... while beside our line word for word, a line alike written as ours is not taken: our line word for word is
        # the only one that goes, as a new line is written and when nothing is left to say
        older = "Chat: Prefers=Delta | Reach by: email"
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, f"Chat: Prefers=Delta | Reach by: text\n{older}")
        assert after["notes"] == f"{older}\nChat: Avoid=Delta | Reach by: text"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_preference": ["Emirates"]},
                                  f"Chat: Prefers=Delta\n{older}")
        assert after["notes"] == older
        # ... so is a price a person wrote in words, while ours, as the cards write it, goes
        priced = {"airline_preference": "Delta", "price_seen": "$2,500"}
        worded = "Chat: Prefers=Delta | Seen: ~ask the client first"
        after = await _lead_after(priced, {"airline_avoid": "Delta"}, worded)
        assert after["notes"] == f"{worded}\nChat: Avoid=Delta | Seen: ~$2,500"
        after = await _lead_after(priced, {"airline_avoid": "Delta"}, "Chat: Prefers=Delta | Seen: ~$3,000")
        assert after["notes"] == "Chat: Avoid=Delta | Seen: ~$2,500"
        # ... while two alike but for that part, each written as ours, and none word for word, cannot be told apart:
        # both stay
        after = await _lead_after(stored, {"airline_avoid": "Delta"},
                                  "Chat: Prefers=Delta | Reach by: whatsapp\nChat: Prefers=Delta | Reach by: email")
        assert after["notes"] == ("Chat: Prefers=Delta | Reach by: whatsapp\nChat: Prefers=Delta | Reach by: email\n"
                                  "Chat: Avoid=Delta | Reach by: text")
        # Control: one alike and none word for word is ours, the way to reach the client changed since: it goes
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, "Chat: Prefers=Delta | Reach by: whatsapp")
        assert after["notes"] == "Chat: Avoid=Delta | Reach by: text"
        # ... while one word of a person's own is no way this service writes: "Reach by: office", or "call", which no
        # signal stores, stays, alone (CodeRabbit #321, round 38: on 770e43f "office" went) or beside an older line of
        # ours, which goes
        for word in ("office", "call", "his cell"):
            alone = f"Chat: Prefers=Delta | Reach by: {word}"
            after = await _lead_after(stored, {"airline_avoid": "Delta"}, alone)
            assert after["notes"] == f"{alone}\nChat: Avoid=Delta | Reach by: text"
            after = await _lead_after(stored, {"airline_avoid": "Delta"},
                                      f"{alone}\nChat: Prefers=Delta | Reach by: email")
            assert after["notes"] == f"{alone}\nChat: Avoid=Delta | Reach by: text"
        # ... and so when nothing is left to say (_without_lines_written), a list in the airline's place: our line
        # word for word goes, and the person's line alike but for the way to reach the client stays
        alike = "Chat: Prefers=Delta | Reach by: use the office line after 6"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_preference": ["Emirates"]},
                                  f"Chat: Prefers=Delta\n{alike}")
        assert after["notes"] == alike
        # ... and a person's copy of our line word for word, beside ours, cannot be told from it: one copy goes, the
        # last, and the other stays, as a new line is written, when nothing is left to say, and for a block over
        # several rows (CodeRabbit #321, round 45: on d184f62 every copy went). Control: one copy alone goes
        copy = "Chat: Prefers=Delta"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Delta"},
                                  f"{copy}\nCalled twice.\n{copy}")
        assert after["notes"] == f"{copy}\nCalled twice.\nChat: Avoid=Delta"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_preference": ["Emirates"]},
                                  f"{copy}\nCalled twice.\n{copy}")
        assert after["notes"] == f"{copy}\nCalled twice."
        block = "Chat: Prefers=Delta\n\nor Emirates"
        after = await _lead_after({"airline_preference": "Delta\n\nor Emirates"}, {"airline_avoid": "Delta"},
                                  f"{block}\nCalled twice.\n{block}")
        assert after["notes"] == f"{block}\nCalled twice.\nChat: Prefers=Emirates | Avoid=Delta"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Delta"}, f"Called twice.\n{copy}")
        assert after["notes"] == "Called twice.\nChat: Avoid=Delta"
        # ... and one copy across the ways a line was written: a stored "Delta\nor Emirates" is written as one line
        # and as the old block of two rows, and a person's copy of the one line beside our block stays, as a new line
        # is written and when nothing is left to say (CodeRabbit #321, round 46: on cad3e16 both went)
        folded, rows = "Chat: Prefers=Delta or Emirates", "Chat: Prefers=Delta\nor Emirates"
        two_ways = {"airline_preference": "Delta\nor Emirates"}
        after = await _lead_after(two_ways, {"airline_avoid": "Delta"}, f"{folded}\nCalled twice.\n{rows}")
        assert after["notes"] == f"{folded}\nCalled twice.\nChat: Prefers=Emirates | Avoid=Delta"
        after = await _lead_after(two_ways, {"airline_preference": ["Qatar"]}, f"{folded}\nCalled twice.\n{rows}")
        assert after["notes"] == f"{folded}\nCalled twice."
        after = await _lead_after(two_ways, {"airline_avoid": "Delta"}, f"{rows}\nCalled twice.\n{folded}")
        assert after["notes"] == f"{rows}\nCalled twice.\nChat: Prefers=Emirates | Avoid=Delta"

    @pytest.mark.asyncio
    async def test_a_line_that_does_not_change_stays_where_it_is(self):
        # CodeRabbit #321, round 46: a change the line does not show leaves our row where it is, the person's notes
        # after it still after it (on cad3e16 it went last, below "Called twice."). Controls: a line that changes takes
        # the last place, and a person's row that reads as the new line keeps ours from being written again
        line = "Chat: Prefers=Delta"
        after = await _lead_after({"airline_preference": "Delta"}, {"first_name_asked": True},
                                  f"{line}\nCalled twice.")
        assert after["notes"] == f"{line}\nCalled twice."
        assert after["intent_signals"] == {"airline_preference": "Delta", "first_name_asked": True}
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Qatar"}, f"{line}\nCalled twice.")
        assert after["notes"] == "Called twice.\nChat: Prefers=Delta | Avoid=Qatar"
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Qatar"},
                                  f"{line}\nChat: Prefers=Delta | Avoid=Qatar\nCalled twice.")
        assert after["notes"] == "Chat: Prefers=Delta | Avoid=Qatar\nCalled twice."

    @pytest.mark.asyncio
    async def test_the_line_we_wrote_goes_before_a_persons_row_the_signals_give(self):
        # CodeRabbit #321, round 50: our "Chat: Prefers=Delta | Reach by: text", the channel stored since as email by
        # another writer, and a person's "Chat: Prefers=Delta | Reach by: email" after it, which the stored signals give
        # word for word: the person's row was taken for ours and went, ours left with the old wish. The line we wrote is
        # kept in the signals as written (chat_line_written), and goes first. Controls: notes written before the
        # signals held it are read as before (our line word for word, round 36); the mark goes with the line when
        # nothing is left to say, and when the line is a person's row
        ours, staff = "Chat: Prefers=Delta | Reach by: text", "Chat: Prefers=Delta | Reach by: email"
        stored = {"airline_preference": "Delta", "contact_channel": "email", "chat_line_written": ours}
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, f"{ours}\n{staff}", keep_written=True)
        assert after["notes"] == f"{staff}\nChat: Avoid=Delta | Reach by: email"
        assert after["intent_signals"]["chat_line_written"] == "Chat: Avoid=Delta | Reach by: email"
        legacy = {k: v for k, v in stored.items() if k != "chat_line_written"}
        after = await _lead_after(legacy, {"airline_avoid": "Delta"}, f"{ours}\n{staff}", keep_written=True)
        assert after["notes"] == f"{ours}\nChat: Avoid=Delta | Reach by: email"
        gone = await _lead_after({"airline_preference": "Delta", "chat_line_written": "Chat: Prefers=Delta"},
                                 {"airline_preference": ["Emirates"]}, "Chat: Prefers=Delta", keep_written=True)
        assert gone["notes"] == "" and "chat_line_written" not in gone["intent_signals"]
        theirs = await _lead_after({"airline_preference": "Delta", "chat_line_written": "Chat: Prefers=Delta"},
                                   {"airline_avoid": "Delta"}, "Chat: Avoid=Delta\nCalled twice.\nChat: Prefers=Delta",
                                   keep_written=True)
        assert theirs["intent_signals"].get("chat_line_theirs") is True
        assert "chat_line_written" not in theirs["intent_signals"]
        # ... its last copy: the line we write goes at the notes' end, and a copy a person put above it stays
        twice = await _lead_after({"airline_preference": "Delta", "chat_line_written": "Chat: Prefers=Delta"},
                                  {"airline_avoid": "Delta"}, "Chat: Prefers=Delta\nCalled twice.\nChat: Prefers=Delta",
                                  keep_written=True)
        assert twice["notes"] == "Chat: Prefers=Delta\nCalled twice.\nChat: Avoid=Delta"
        # ... and a stored value that is no line (a number, a blank) is read as none: the notes as before it
        for odd in (5, "  ", ["Chat: Prefers=Delta"]):
            read = await _lead_after({"airline_preference": "Delta", "chat_line_written": odd},
                                     {"airline_avoid": "Delta"}, "Called twice.\n  \nChat: Prefers=Delta",
                                     keep_written=True)
            assert read["notes"] == "Called twice.\n  \nChat: Avoid=Delta"

    @pytest.mark.asyncio
    async def test_a_staff_row_stays_when_the_line_we_wrote_is_gone(self):
        # CodeRabbit #321, round 52: the line we last wrote, kept in the signals, taken away by a person, and a staff
        # row that reads as the line the signals give now: the staff row was taken for ours and went. Controls: our
        # line there with its spaces changed is ours and goes, and notes written before the signals held it are read
        # as before
        ours, staff = "Chat: Prefers=Delta | Reach by: text", "Chat: Prefers=Delta | Reach by: email"
        stored = {"airline_preference": "Delta", "contact_channel": "email", "chat_line_written": ours}
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, f"{staff}\nCalled twice.")
        assert after["notes"] == f"{staff}\nCalled twice.\nChat: Avoid=Delta | Reach by: email"
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, f"  {ours}\nCalled twice.")
        assert after["notes"] == "Called twice.\nChat: Avoid=Delta | Reach by: email"
        legacy = {k: v for k, v in stored.items() if k != "chat_line_written"}
        after = await _lead_after(legacy, {"airline_avoid": "Delta"}, f"{staff}\nCalled twice.")
        assert after["notes"] == "Called twice.\nChat: Avoid=Delta | Reach by: email"

    @pytest.mark.asyncio
    async def test_a_staff_row_with_the_parts_out_of_our_order_stays(self):
        # CodeRabbit #321, round 51: a staff "Chat: Reach by: email | Prefers=Delta" read as our "Chat: Prefers=Delta"
        # once "Reach by: email" was left out, wherever it stood, and went on the next airline. This service writes the
        # way to reach the client after the airline, and a price seen before it. Controls: our own line, the channel
        # and the price changed since, is replaced, with the price and without it
        staff = "Chat: Reach by: email | Prefers=Delta"
        after = await _lead_after({"airline_preference": "Delta", "contact_channel": "email"},
                                  {"airline_avoid": "Delta"}, staff)
        assert after["notes"] == f"{staff}\nChat: Avoid=Delta | Reach by: email"
        after = await _lead_after({"airline_preference": "Delta", "contact_channel": "text"},
                                  {"airline_avoid": "Delta"}, "Chat: Prefers=Delta | Reach by: email")
        assert after["notes"] == "Chat: Avoid=Delta | Reach by: text"
        stored = {"airline_preference": "Delta", "contact_channel": "text", "price_seen": "$3,000"}
        after = await _lead_after(stored, {"airline_avoid": "Delta"},
                                  "Chat: Prefers=Delta | Seen: ~$2,500 | Reach by: email")
        assert after["notes"] == "Chat: Avoid=Delta | Seen: ~$3,000 | Reach by: text"
        staff = "Chat: Prefers=Delta | Reach by: email | Seen: ~$2,500"
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, staff)
        assert after["notes"] == f"{staff}\nChat: Avoid=Delta | Seen: ~$3,000 | Reach by: text"

    @pytest.mark.asyncio
    async def test_a_value_that_holds_a_way_to_reach_of_its_own_keeps_our_line(self):
        # CodeRabbit #321, round 51: our "Chat: Must-have=window seat | Reach by: office | Prefers=Delta | Reach by:
        # email", the must-have written "window seat | Reach by: office", was refused as ours once the channel changed:
        # "Reach by: office" is no way this service writes, but it is the value's words, not a part left out, and the
        # new line was written beside the old wish. Control: a person's line whose own way to reach the client is in
        # words of their own stays
        must = "window seat | Reach by: office"
        stored = {"must_haves": must, "airline_preference": "Delta", "contact_channel": "text"}
        after = await _lead_after(stored, {"airline_avoid": "Delta"},
                                  f"Chat: Must-have={must} | Prefers=Delta | Reach by: email")
        assert after["notes"] == f"Chat: Must-have={must} | Avoid=Delta | Reach by: text"
        theirs = f"Chat: Must-have={must} | Prefers=Delta | Reach by: use the office line"
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, theirs)
        assert after["notes"] == f"{theirs}\nChat: Must-have={must} | Avoid=Delta | Reach by: text"

    @pytest.mark.asyncio
    async def test_a_turn_with_one_side_of_the_route_writes_the_route_shown_again(self):
        # CodeRabbit #321, round 51: a turn that names one side alone, the destination corrected to Lisbon, left the
        # stored "JFK → LHR" beside the codes JFK and LIS, and the lead list, the offers queue and the generator read
        # the old route. Controls: both sides in one turn as before, and one side of a lead with no other side yet
        fields = {"origin_code": "JFK", "destination_code": "LHR", "route_display": "JFK → LHR"}

        async def route_sent(entities, stored_fields):   # the update that carries the route's codes
            payloads: list = []
            await _lead_after({}, entities, fields=stored_fields, sent=payloads)
            return next(p for p in payloads if "origin_code" in p or "destination_code" in p)

        sent = await route_sent({"destination": "LIS"}, fields)
        assert (sent["destination_code"], sent["route_display"]) == ("LIS", "JFK → LIS")
        sent = await route_sent({"origin": "BOS"}, fields)
        assert (sent["origin_code"], sent["route_display"]) == ("BOS", "BOS → LHR")
        assert (await route_sent({"origin": "BOS", "destination": "CDG"}, fields))["route_display"] == "BOS → CDG"
        assert "route_display" not in await route_sent({"destination": "LIS"}, {})

    @pytest.mark.asyncio
    async def test_a_persons_row_that_stood_for_our_line_stays_theirs(self):
        # CodeRabbit #321, round 47: a staff "Chat: Avoid=Delta" that read as our new line kept ours from being written
        # again, and on the next turn was taken for ours and went once the client asked for Delta. The lead marks the
        # line a person's (chat_line_theirs) until a line of ours is written. Control: our own line, written, is
        # replaced as before, and no mark is left
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Delta"},
                                  "Chat: Avoid=Delta\nCalled twice.\nChat: Prefers=Delta")
        assert after["notes"] == "Chat: Avoid=Delta\nCalled twice."
        assert after["intent_signals"].get("chat_line_theirs") is True
        again = await _lead_after(after["intent_signals"], {"airline_preference": "Delta"}, after["notes"])
        assert again["notes"] == "Chat: Avoid=Delta\nCalled twice.\nChat: Prefers=Delta"
        assert "chat_line_theirs" not in again["intent_signals"]
        mine = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Delta"},
                                 "Called twice.\nChat: Prefers=Delta")
        assert mine["notes"] == "Called twice.\nChat: Avoid=Delta"
        assert "chat_line_theirs" not in mine["intent_signals"]
        mine = await _lead_after(mine["intent_signals"], {"airline_preference": "Delta"}, mine["notes"])
        assert mine["notes"] == "Called twice.\nChat: Prefers=Delta"
        assert "chat_line_theirs" not in mine["intent_signals"]
        # ... and our own line, which a person copied above it, stays ours: no mark when it reads as the new line (a
        # change the line does not show), and the next change replaces it, the copy kept
        both = "Chat: Avoid=Delta\nCalled twice.\nChat: Avoid=Delta"
        same = await _lead_after({"airline_avoid": "Delta"}, {"first_name_asked": True}, both)
        assert same == {"intent_signals": {"airline_avoid": "Delta", "first_name_asked": True}, "notes": both}
        changed = await _lead_after(same["intent_signals"], {"airline_preference": "Delta"}, same["notes"])
        assert changed["notes"] == "Chat: Avoid=Delta\nCalled twice.\nChat: Prefers=Delta"

    @pytest.mark.asyncio
    async def test_a_value_with_a_line_break_is_written_on_one_line(self):
        # CodeRabbit #321 (round 40): a stored value with a line break, "Delta\nor Emirates", wrote our line over two
        # rows, which no row of ours matched once the client said "No Delta": the old "Prefers=Delta" stayed beside
        # "Avoid=Delta". The line is one row now, the break a space, and the block written over two rows before that
        # is ours where its rows stand together: it goes, the notes people wrote beside it kept
        staff = "Chat: Client wants a call after 5"
        stored = {"airline_preference": "Delta\nor Emirates"}
        assert build_chat_context_line(stored) == "Chat: Prefers=Delta or Emirates"
        assert build_chat_context_line({"airline_avoid": "Qatar \r\n and\u2028Emirates"}) == (
            "Chat: Avoid=Qatar and Emirates")
        settled = "Called twice.\nChat: Client wants a call after 5\nChat: Prefers=Emirates | Avoid=Delta"
        for ours in ("Chat: Prefers=Delta\nor Emirates", "Chat: Prefers=Delta or Emirates"):
            after = await _lead_after(stored, {"airline_avoid": "Delta"}, f"Called twice.\n{ours}\n{staff}")
            assert after == {"intent_signals": {"airline_preference": "Emirates", "airline_avoid": "Delta"},
                             "notes": settled}
        # ... and so when nothing is left to say, a list in the airline's place
        after = await _lead_after(stored, {"airline_preference": ["Qatar"]},
                                  f"Chat: Prefers=Delta\nor Emirates\n{staff}")
        assert after["notes"] == staff
        # ... and a new value with a break is written on one line
        after = await _lead_after({"airline_preference": "Delta"}, {"airline_avoid": "Qatar\nand Emirates"},
                                  f"Chat: Prefers=Delta\n{staff}")
        assert after["notes"] == f"{staff}\nChat: Prefers=Delta | Avoid=Qatar and Emirates"
        # Control: the rows of such a block apart, a person's line between them, are not ours: they stay
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, f"Chat: Prefers=Delta\n{staff}\nor Emirates")
        assert after["notes"] == f"Chat: Prefers=Delta\n{staff}\nor Emirates\nChat: Prefers=Emirates | Avoid=Delta"
        # ... and such a block is ours but for the way to reach the client, as one line is, once another writer changed
        # the way stored: it goes, the notes people wrote beside it kept (CodeRabbit #321, round 41: on 9798d57 its
        # rows stayed beside the new line, the old "Prefers=Delta" among them)
        texted = dict(stored, contact_channel="text")
        block = "Chat: Prefers=Delta\nor Emirates | Reach by: email"
        after = await _lead_after(texted, {"airline_avoid": "Delta"}, f"Called twice.\n{block}\n{staff}")
        assert after["notes"] == (f"Called twice.\n{staff}\nChat: Prefers=Emirates | Avoid=Delta | Reach by: text")
        # Controls: a block whose way is a person's words stays, and two candidates, the block and a line alike, cannot
        # be told apart: both stay
        worded = "Chat: Prefers=Delta\nor Emirates | Reach by: use the office line after 6"
        after = await _lead_after(texted, {"airline_avoid": "Delta"}, worded)
        assert after["notes"] == f"{worded}\nChat: Prefers=Emirates | Avoid=Delta | Reach by: text"
        both = f"{block}\nChat: Prefers=Delta or Emirates | Reach by: whatsapp"
        after = await _lead_after(texted, {"airline_avoid": "Delta"}, both)
        assert after["notes"] == f"{both}\nChat: Prefers=Emirates | Avoid=Delta | Reach by: text"
        # ... while a block of ours word for word goes, and a line alike but for those parts stays beside it: the one
        # word for word is ours, as with lines (CodeRabbit #321, round 41)
        alike = "Chat: Prefers=Delta or Emirates | Reach by: whatsapp"
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, f"Chat: Prefers=Delta\nor Emirates\n{alike}")
        assert after["notes"] == f"{alike}\nChat: Prefers=Emirates | Avoid=Delta"
        # ... and a line the client's words add (a cruise's days, _note_lines) goes before such a block, which stays
        # whole, so a later refusal still replaces it (CodeRabbit #321, round 43: on c3217d6 the "Chat:" row alone was
        # moved after the new line, "or Emirates" left before it, and the old "Prefers=Delta" stayed beside the refusal)
        cruise = "Cruise: 7 days from Miami"
        noted = await _lead_after(stored, {"_note_lines": [cruise]}, "Called twice.\nChat: Prefers=Delta\nor Emirates")
        assert noted["notes"] == f"Called twice.\n{cruise}\nChat: Prefers=Delta\nor Emirates"
        after = await _lead_after(stored, {"airline_avoid": "Delta"}, noted["notes"])
        assert after["notes"] == f"Called twice.\n{cruise}\nChat: Prefers=Emirates | Avoid=Delta"
        # ... and so a block with a blank row in it, which stays (CodeRabbit #321, round 44: on 53719ef the blank row
        # was dropped as the line went in, and the block no longer read as ours)
        blank = {"airline_preference": "Delta\n\nor Emirates"}
        noted = await _lead_after(blank, {"_note_lines": [cruise]}, "Called twice.\nChat: Prefers=Delta\n\nor Emirates")
        assert noted["notes"] == f"Called twice.\n{cruise}\nChat: Prefers=Delta\n\nor Emirates"
        after = await _lead_after(blank, {"airline_avoid": "Delta"}, noted["notes"])
        assert after["notes"] == f"Called twice.\n{cruise}\nChat: Prefers=Emirates | Avoid=Delta"
        # Control: with no line of ours, the new line goes last, the person's lines kept in their order
        noted = await _lead_after({}, {"_note_lines": [cruise]}, f"Called twice.\n{staff}")
        assert noted["notes"] == f"Called twice.\n{cruise}\n{staff}"
        # ... the notes' first row's indentation and a blank row at their start kept (CodeRabbit #321, round 47)
        noted = await _lead_after({}, {"_note_lines": [cruise]}, "\n  Called twice.")
        assert noted["notes"] == f"\n  Called twice.\n{cruise}"
        # ... and a blank row at their end, written so that the next rewrite reads it (CodeRabbit #321, round 48)
        noted = await _lead_after({}, {"_note_lines": [cruise]}, f"Called twice.\n{staff}\n\n")
        assert noted["notes"] == f"Called twice.\n{cruise}\n{staff}\n\n"
        assert noted["notes"].splitlines()[-1] == ""
        # ... and so a leg's range of dates (_with_leg_lines), which goes before the first "Chat:" row: the block stays
        # whole, its blank row too, and a later refusal still replaces it; a range that changes takes only its own
        # rows' place (CodeRabbit #321, round 45: on d184f62 the blank row was dropped and the "Chat:" row moved after
        # "or Emirates", and the old "Prefers=Delta" stayed beside the refusal)
        from app.pipeline.date_ranges import DEPARTURE, RETURN, leg_lines
        from app.services.lead_service import _with_leg_lines

        def legs(after):
            return {"dates_legs": [{"leg": DEPARTURE, "words": "1 day either side", "before": 1, "after": 1},
                                   {"leg": RETURN, "words": f"{after} days after", "before": 0, "after": after}]}

        two, three = (leg_lines(legs(n)["dates_legs"], None, None) for n in (2, 3))
        assert len(two) == 2 and two != three
        ranged = _with_leg_lines("Called twice.\nChat: Prefers=Delta\n\nor Emirates", legs(2), None, None)
        assert ranged.splitlines() == ["Called twice.", *two, "Chat: Prefers=Delta", "", "or Emirates"]
        moved = _with_leg_lines(f"{ranged}\n{staff}", legs(3), None, None)
        assert moved.splitlines() == ["Called twice.", *three, "Chat: Prefers=Delta", "", "or Emirates", staff]
        after = await _lead_after({**blank, **legs(3)}, {"airline_avoid": "Delta"}, moved)
        assert after["notes"] == "\n".join(["Called twice.", *three, staff, "Chat: Prefers=Emirates | Avoid=Delta"])
        # Controls: the same range is no change, and a range dropped takes its rows away, the block's rows as they were
        assert _with_leg_lines(moved, legs(3), None, None) is None
        assert _with_leg_lines(moved, {}, None, None).splitlines() == [
            "Called twice.", "Chat: Prefers=Delta", "", "or Emirates", staff]
        # ... and so the lines of who flies each leg (leg_groups.with_agent_lines) and the client's order of the ways
        # to reach them (callback_intent.notes_with_contact_order): the block's rows stay, blank row and order
        # (CodeRabbit #321, round 45: on d184f62 both dropped the blank row, and the first moved the "Chat:" row)
        from app.pipeline.callback_intent import notes_with_contact_order
        from app.pipeline.leg_groups import with_agent_lines

        travellers = "Travellers out: MEL → MAA, 20 Dec 2026: 2 adults, 1 child"
        block = "Called twice.\nChat: Prefers=Delta\n\nor Emirates"
        assert with_agent_lines(block, [travellers]).splitlines() == [
            "Called twice.", travellers, "Chat: Prefers=Delta", "", "or Emirates"]
        ordered = notes_with_contact_order(block, {"call_first": True, "contact_channel": "whatsapp"})
        assert ordered.splitlines() == [
            "Contact order: call first, then WhatsApp", "Called twice.", "Chat: Prefers=Delta", "", "or Emirates"]
        after = await _lead_after({**blank, "call_first": True, "contact_channel": "whatsapp"},
                                  {"airline_avoid": "Delta"}, ordered)
        assert after["notes"] == ("Contact order: call first, then WhatsApp\nCalled twice.\n"
                                  "Chat: Prefers=Emirates | Avoid=Delta | Reach by: call first, then WhatsApp")
        # Controls: the same lines are no change, and lines gone take their rows away alone
        listed = f"Called twice.\n{travellers}\nChat: Prefers=Delta\n\nor Emirates"
        assert with_agent_lines(listed, [travellers]) is None
        assert with_agent_lines(listed, []) == block
        assert notes_with_contact_order(ordered, {"call_first": True, "contact_channel": "whatsapp"}) is None
        assert notes_with_contact_order(ordered, {}) == block

    def test_every_way_to_reach_the_client_we_write_reads_as_ours(self):
        # CodeRabbit #321 (round 38): our line's "Reach by:" as the service writes it, from the channel words one to
        # three of them in any order, alone or after a call wanted first (contact_order), each reads as ours; a word of
        # a person's own does not
        import itertools

        from app.pipeline.callback_intent import _WAY_NAMES
        from app.pipeline.entity_extractor import CONTACT_CHANNEL_RES
        from app.services import lead_service as ls
        labels = [label for label, _ in CONTACT_CHANNEL_RES]
        written = 0
        for n in (1, 2, 3):
            for ways in itertools.permutations(labels, n):
                for call_first in (False, True):
                    line = build_chat_context_line({"contact_channel": ", ".join(ways), "call_first": call_first})
                    assert line is not None and "Reach by: " in line and ls._written_as_ours(line), line
                    written += 1
        assert written == 2 * (6 + 30 + 120) and sorted(labels) == sorted(
            ["text", "whatsapp", "email", "no calls", "no texts", "no email"])
        assert sorted(_WAY_NAMES.values()) == sorted(ls._OUR_ORDER_WAY.split("|"))
        for word in ("office", "call", "his cell", "texting", "call first, then pigeon", "text, office"):
            assert not ls._written_as_ours(f"Chat: Prefers=Delta | Reach by: {word}"), word

    def test_the_wish_reaches_the_lead_s_signals(self):
        e = extract_entities("Turkish airlines only")
        assert signals_from_entities({"airline_preference": e.airline_preference}) == {
            "airline_preference": "Turkish Airlines"}


class TestNoWish:
    """The messages that do not enter the new reading (rule 5): an airline named with no wish, a flight had, a
    booking held, a person's name, a place."""

    @pytest.mark.parametrize("text", [
        "Is Emirates flying that route?",
        "why united doesnt list first class on paris flights.",
        "Right now we have emirates booked, can we upgrade it?",
        "We flew with Delta last time",
        # CodeRabbit #321: the cabin's name after the airline tells of the flight had, as the words before it do.
        "We flew with Delta One last time",
        "Delta One last time was great",
        "I booked on Lufthansa and need to change the date",
        # Control (CodeRabbit #321): "booked" tells of a booking held; only "book" asks.
        "I booked Emirates last time",
        # CodeRabbit #321: the past told in a clause hung on the names, after a comma or in brackets.
        "Delta One, which we flew last time, was great",
        "Delta One (we flew it last time) was great",
        # Control: "was" and "were" still tell of a flight had when they are no help of a wish.
        "My flight was with Delta and it was delayed",
        "We were on Delta last month",
        # CodeRabbit #321: "going" with no "to" tells of the flight, and a hung clause tells of one with its words.
        "We were going on Delta One when the engine failed",
        "Delta One, which we were on last month, was great",
        "Delta One, which we were flying on when the engine failed, was awful",
        "Delta One (I was traveling with it last year) was fine",
        "Ana Tolentino",
        "Ana",
        "How much is a ticket from Chicago Illinois United States to Seville",
        "Flying to the United Arab Emirates in May",
        "A week in the Swiss Alps",
        "We fly from Canada to Kansas",
        # Control (CodeRabbit #321): "didn't" refuses a wish, not a flight told of.
        "I didn't fly Delta last time",
        "I did not fly Delta last time",
        "I did not fly Delta",
        "tap the button",
        "One adult, Delta one way",
        "Lufthansa comma business class",
        # CodeRabbit #321: a question about the airline, not for it.
        "What baggage allowance comes with Emirates?",
        "How is the food on Qatar?",
        "Hi, what lounge comes with Lufthansa?",
        # CodeRabbit #321: ... also without its "?", as chat often has it: at the end of the message or of a line, or
        # ended by "." or ";".
        "What baggage allowance comes with Emirates",
        "How is the food on Qatar",
        "Hi, what lounge comes with Lufthansa",
        "What baggage allowance comes with Emirates. We are two adults",
        "what lounge comes with lufthansa\nwe are 2 adults",
        "Which lounge comes with Lufthansa; we are 2",
        # The words after the names are the airline's, not a request: its flights are not asked for.
        "What baggage allowance comes with Emirates flights?",
        # CodeRabbit #321: what a flight has, or how it is, is no request.
        "How many seats are on Emirates?",
        "How long are flights on Emirates?",
        "How are the seats on Qatar?",
        "What are flights on Emirates like?",
        "What is the flight time on Emirates?",
        "How much legroom is on Emirates?",
        # CodeRabbit #321: a question that starts with its verb and names a service of the airline asks about it.
        "Do you get Wi-Fi with Emirates?",
        "Do you get Wi-Fi with Emirates",
        "Is there Wi-Fi on Qatar?",
        "Are there lounges with Emirates?",
        "Does the food on Emirates taste good?",
        # CodeRabbit #321: a flight had, told in a long clause.
        "We flew from New York to London in business class with Delta",
        # Control (CodeRabbit #321): a booking held or a flight had told after a request made now, or with no request
        # before it, still tells of the past.
        "My flight was cancelled so I booked a new ticket on Emirates",
        "I'm looking at the flight we booked with Delta",
        "Please note we flew with Delta last time",
        # Control (CodeRabbit #321): a bare "can" after the "and" stays under the negation before it, so neither
        # refuses nor asks.
        "I can't fly tomorrow and can book Emirates",
        # Control (CodeRabbit #321): a negation before a verb that is no wish, flight or choice refuses nothing,
        # "do not" as "don't".
        "I do not see Emirates on your site",
        "I don't see Emirates on your site",
        "I do not know if Emirates flies there",
        # CodeRabbit #321: an "and" between two cabins' names joins them, so the flight had reaches past it.
        "We flew business and first class with Delta",
        "We flew business class and first class with Delta.",
        "We flew from New York to London in business and first class with Delta",
        "Last time we flew economy and premium economy with Delta",
        # ... after the names too, and in a clause hung on them.
        "The Delta One business and first class cabins we flew last time were great",
        "Delta One, which in business and first class we flew last time, was great",
        # CodeRabbit #321: availability, a price or the options of a service the question names before any flight or
        # cabin are asked of that service, before the names and after them.
        "Is Wi-Fi available on Emirates?",
        "Does Wi-Fi cost extra on Emirates?",
        "What does Wi-Fi cost on Emirates?",
        "How much does Wi-Fi cost on Emirates?",
        "What is the price of Wi-Fi on Emirates?",
        "Is lounge access available with Qatar?",
        "Do they offer Wi-Fi on Emirates?",
        "What are the Wi-Fi options on Emirates?",
        "Is Wi-Fi available in business class on Emirates?",
        "Is Wi-Fi on Emirates free or does it cost extra?",
        # CodeRabbit #321: a cabin said right before the service is the service's.
        "Is business class Wi-Fi available on Emirates?",
        "Is premium economy Wi-Fi available on Emirates?",
        "Is in-flight Wi-Fi available on Emirates?",
        # CodeRabbit #321: a service named after the names, with no flight or cabin before it, is asked about.
        "Does everyone on Emirates get Wi-Fi?",
        "Does everyone on Emirates get business class Wi-Fi?",
        # CodeRabbit #321: an "and" between two places of the trip joins them, so the flight had reaches past it.
        "We flew to Dubai and Abu Dhabi with Emirates",
        "We flew to Dubai and to Abu Dhabi with Emirates",
        "We flew to New York and London with Delta",
        # CodeRabbit #321: a "please" that asks no flight starts no request.
        "We flew, please note, with Delta",
        # CodeRabbit #321: a ticket, fare or cabin said as what holds a service asks what it includes, not for it.
        "Does the ticket include Wi-Fi on Emirates?",
        "Does the fare include baggage on Qatar?",
        "Does a business class ticket come with lounge access on Qatar?",
        "Does the ticket include Wi-Fi at no extra cost on Emirates?",
        "Do business class tickets include lounge access on Qatar?",
        # CodeRabbit #321: the airline said alone after a colon is no answer when its sentence asks about it.
        "What is the baggage allowance for this airline: Emirates?",
        # CodeRabbit #321: "used to" tells of a habit past, before the names, in a clause hung on them, or before a
        # word of a wish.
        "We used to book Emirates",
        "We used to fly with Delta",
        "I used to always fly Emirates",
        "Delta One, which we used to fly, was great",
        # CodeRabbit #321: the words after the names say the ticket, seat or fare before them holds the service.
        "Does the ticket on Emirates include Wi-Fi?",
        "Does a business class seat on Qatar come with lounge access?",
        "Does the fare with Delta include baggage?",
        # CodeRabbit #321: a request whose clause ended before the names governs none of them.
        "Please book a hotel, Delta One, which we flew last time, was great",
        # CodeRabbit #321: "used to" with adverbs in a row, "be" or "have" before the word of a wish.
        "We used to almost always fly with Delta",
        "We used to nearly always fly with Delta",
        "I used to really almost always fly Emirates",
        "We used to be loyal to Delta",
        "I used to have miles with Delta",
        # CodeRabbit #321: the flight a question about a service is asked of.
        "Does Wi-Fi work when flying on Emirates?",
        "Is the food good when flying Emirates?",
        "Does Wi-Fi work while we're flying with Qatar?",
        "What is the baggage allowance when flying with Emirates?",
        # Control (CodeRabbit #321): with spaces in a row, a place stays a place.
        "We are going to the United Arab  Emirates",
        # CodeRabbit #321: "used to" further back than the words read for the wish.
        "We used to almost always fly business class with Delta",
        "I used to really almost always fly business class on Emirates",
        # Controls (CodeRabbit #321): what a ticket gets asked, not a ticket asked for; a flight had with no request
        # made now; a request whose words before the names tell of the flight had.
        "Do I get a ticket on Emirates including Wi-Fi?",
        "We flew Emirates on the same route last time",
        "Please book the route we flew with Delta last time",
        # CodeRabbit #321: a word of a wish and its "to" in the habit past, before another word of a wish.
        "We used to prefer to fly with Delta",
        "I used to love to fly with Emirates",
        "I used to like to fly with Qatar",
        # CodeRabbit #321: a request made now that does not govern the names leaves the flight had before it read.
        "We flew, please book a hotel, with Delta",
        # CodeRabbit #321: a word of a wish in a question about a service.
        "Do you like the food on Qatar?",
        # CodeRabbit #321: an adverb before what the ticket includes, after the names or before them.
        "Does the ticket on Emirates also include Wi-Fi?",
        "Does the ticket also include Wi-Fi on Emirates?",
        # CodeRabbit #321: Wi-Fi written with a hyphen of another code point.
        "Is Wi\u2011Fi available on Emirates?",
        "Is Wi\u2010Fi available on Emirates?",
        # CodeRabbit #321: a service said as the airline's, asked to book.
        "Can I book Emirates lounge access?",
        "Could you book Qatar's Wi-Fi for me?",
        # ... also beside another service, or anything but a flight, joined after it (CodeRabbit #321, round 36)
        "Can I book Emirates lounge access and Wi-Fi?",
        "Can I book Emirates lounge access and a hotel?",
        "Can I book Emirates lounge access and a car for the flight?",
        # CodeRabbit #321: a check whether asks about a flight had, not for one.
        "Please check whether Delta One was delayed",
        # Control (CodeRabbit #321): with no "so", a negated flight verb asks for nothing.
        "I can't fly tomorrow on Emirates",
        # CodeRabbit #321: a booking asked about, made already.
        "When did we book Emirates?",
        "When did we last book Emirates?",
        # Control (CodeRabbit #321, round 46): a question of how it was done, past, asks nothing, as "when" does
        "How did we book Emirates last time?",
        "When did you book Emirates for us?",
        "Did my wife book Emirates?",
        # CodeRabbit #321: ... with a subject of several words too, a possessive's or "the"'s
        "Did my travel agent book Emirates?",
        "Did our company's travel team book Emirates?",
        "Did the travel agent book us on Emirates?",
        # CodeRabbit #321: a ticket checked for what it includes, not asked for.
        "Could you check whether the ticket on Emirates includes Wi-Fi?",
        "Could you check the ticket on Emirates includes Wi-Fi?",
        "Could you check that the ticket on Emirates includes Wi-Fi?",
        "Can you see if the seat on Qatar comes with lounge access?",
        # CodeRabbit #321: a wish in the habit past, "used to want to".
        "We used to want to fly with Delta",
        # CodeRabbit #321: a service said as the airline's, asked to book in a question that starts with a question
        # word.
        "How do I book Emirates lounge access?",
        "When can I book Emirates lounge access?",
        "What do I need to book Emirates lounge access?",
        # CodeRabbit #321: the service booked in a question, the airline after it: no flight asked for.
        "Can I book lounge access on Emirates?",
        "Do we need to book extra baggage on Qatar?",
        "Can I book the lounge with Emirates?",
        # Controls (CodeRabbit #321): a cancellation or a refund made still tells of a flight had; a refund policy is
        # asked about.
        "Our Delta flight was cancelled",
        "Delta refunded our tickets last month",
        "We got a refund from Delta",
        "What is the refund policy on Emirates?",
        # CodeRabbit #321: a word of a wish asked with "did" asks of a flight had, with its "?" or not.
        "When did we fly with Emirates?",
        "When did we fly with Emirates",
        "Did you ever fly with Emirates?",
        "When did my husband fly with Emirates?",
        # CodeRabbit #321: a service said as the airline's after a request asks for the service, also after another
        # service.
        "Can I get lounge access and book Emirates Wi-Fi?",
        # CodeRabbit #321: a "did" after its subject tells of a booking held or a flight had, as one before it does.
        "I did book Emirates",
        "We did fly with Delta",
        # CodeRabbit #321: checked baggage booked is a service booked.
        "Can I book checked baggage on Emirates?",
        # Control (CodeRabbit #321): "reserved" tells of a booking held, as "booked" does.
        "I reserved Emirates last time",
        # CodeRabbit #321: the lounge's seats are no flight's seats: the lounge is asked about.
        "Can I book Emirates lounge seats?",
        "Can I book Emirates meal tickets?",
        # CodeRabbit #321: two or three adverbs after "did" and its subject tell of a flight had, as one does.
        "Did you ever really fly with Emirates?",
        "Did we really actually first fly with Delta?",
        "We did already really fly with Delta",
        # CodeRabbit #321: a booking command for a service of the names asks for the service, as the question does.
        "Please book Emirates lounge access",
        "Please book Emirates lounge access!",
        "Please book Qatar's Wi-Fi",
        # CodeRabbit #321: a word of a wish in a question about a service of the names asks about the service: the
        # question's own check (_asks_about) decides it, as the request's check above does not reach a wish.
        "Why do I prefer Emirates lounge access?",
        # CodeRabbit #321: "reserve" books a service as "book" does; "reservation" tells of a booking held.
        "Can I reserve lounge access on Emirates?",
        "How do I change my reservation on Emirates?",
        # CodeRabbit #321: "China" at a line's end and "Southern Europe" on the next are places, no airline.
        "I'd like to fly to China\nSouthern Europe is another option",
        # ... a line ended by CRLF, a lone CR or a Unicode line separator too, read as the "\n" they are (CodeRabbit #321)
        "I'd like to fly to China\r\nSouthern Europe is another option",
        "I'd like to fly to China\rSouthern Europe is another option",
        "I'd like to fly to China\u2028Southern Europe is another option",
        # CodeRabbit #321: a preference of a service in a question asks about the service, as "like" does.
        "Do you prefer the food on Qatar?",
        # CodeRabbit #321: a booking of an airline's service books the service, in a command or a wish as in a
        # question.
        "Please book lounge access on Emirates",
        "I'd like to book lounge access on Emirates",
        # ... after a booking of what is no flight, a hotel, a room or a car, whose "book" asks for no flight either
        # (CodeRabbit #321, round 41: on 9798d57 Emirates was asked for)
        "Please book a hotel and book lounge access on Emirates",
        "Please reserve a room and book lounge access on Emirates",
        # ... and after a flight booked before it, to another place: the airline is the service's (CodeRabbit #321,
        # round 47: Emirates was asked for). Controls: a flight booked on it after the service asks for it (above)
        "Please book a flight to Paris and book lounge access on Emirates",
        "Book a flight to Paris, then book lounge access on Emirates",
        "Put me on the 9 am flight to Paris and book lounge access on Emirates",
        # ... and a hotel or a room booked after the service, before the names, holds its "book" still: no flight asked
        "Please book lounge access and then book a hotel on Emirates",
        "Please book lounge access and then reserve a room on Emirates",
        "Please book the hotel and book lounge access on Emirates",
        "Book a rental car and book Wi-Fi on Qatar",
        # Controls (CodeRabbit #321, round 42): a seat reserved before, one in words, asks for nothing, and a flight a
        # service is booked for is the service's
        "I reserved one seat on Emirates",
        "Can I book lounge access for my flight on Emirates?",
        # CodeRabbit #321 (round 43): a service with its cabin before it is still the service booked (on c3217d6
        # "business class" stood between the booking and the lounge, and Emirates was asked for)
        "Please reserve business class lounge access on Emirates",
        "Please reserve first-class lounge access on Emirates",
        # Control (CodeRabbit #321): with an article before the names, a service after them books the service, and a
        # word that is neither a service nor a flight, a ticket, a seat or a fare asks for no flight either: the
        # Emirates Palace is a hotel, the Sky Club Delta's lounge.
        "Please book an Emirates lounge pass",
        # ... and with a cabin between, the pass still (CodeRabbit #321, round 38)
        "Please book an Emirates business class lounge pass",
        "Please book an Emirates Palace suite",
        "Please book a Delta Sky Club pass",
        # CodeRabbit #321: a service after "Air Lines" is the names' service, as after "Airlines", in a command, a
        # question or a wish; and what the ticket on them includes is asked about.
        "Please book Delta Air Lines lounge access",
        "Can I book Delta Air Lines lounge access?",
        "I'd like to book Delta Air Lines lounge access",
        "Does the ticket on Delta Air Lines include Wi-Fi?",
        # CodeRabbit #321: "reserved" tells of a booking held without "last time" too, a ticket or seats reserved, also
        # in a clause hung on the names, as "booked" does there.
        "I reserved a ticket on Emirates",
        "I reserved seats on Emirates",
        "I reserved two seats on Emirates",
        "We reserved 2 seats on Emirates",
        "We reserved business class on Qatar",
        "Delta One, which we reserved last month, was great",
        # CodeRabbit #321: a wish to book a service said after the names books the service, as the command does.
        "I'd like to book Emirates lounge access",
        "I want to book Qatar's Wi-Fi",
        # CodeRabbit #321: "prefer to" before a booking of a service is the booking's, as "want to" is.
        "I'd prefer to book lounge access on Emirates",
        # CodeRabbit #321: a flight asked of the past with "did" and a word of a wish before its verb, as without.
        "Did you prefer to fly with Delta?",
        "Did you like to fly with Delta?",
        "Did you ever really prefer to fly with Delta?",
        "Did you want to book Emirates?",
        # CodeRabbit #321: a flight had to places joined by "and", with another of the route's words after them.
        "We flew to Paris and London from New York with Delta",
        "We flew from Paris and London to New York with Delta",
        # CodeRabbit #321: a service of a cabin after the names, booked as the lounge without a cabin is.
        "Please book Emirates business class lounge access",
        "Please book Emirates first class Wi-Fi",
        "Please book Emirates premium economy meals",
        # ... and the airport's lounge after the names (CodeRabbit #321, round 45: on d184f62 Emirates was asked for)
        "Can I book Emirates airport lounge access?",
        "Please book Emirates airport lounge access",
        # Controls (CodeRabbit #321): a flight had on the same route, and a booking held asked about with "can".
        "We flew Emirates on the same route last time",
        "Can I change the flight we booked on Delta?",
        "Could we please change the flight we booked on Delta?",
        # CodeRabbit #321 (round 39): a flight after "for" is what the service booked is for, no flight asked for (on
        # 79e910e it dropped the lounge's booking, and Emirates was asked for)
        "Can I book lounge access for my flight on Emirates?",
        "Please book lounge access for our return flight on Qatar",
        "Could I book Wi-Fi for the flight on Emirates?",
        # CodeRabbit #321 (round 39): a negated booking with an article before the names refuses what the word after
        # them names (on 79e910e it refused Emirates), as the request asks for no airline (below)
        "I don't want to book an Emirates Palace suite",
        "I don't want to book an Emirates business class lounge pass",
        "Can I book an Emirates Palace suite?",
        # ... and a wish in words to book one asks for no airline either (CodeRabbit #321, round 40: on 6db7112 "I'd
        # like" asked for Emirates); "I'd like to book an Emirates flight" asks for it (above)
        "I'd like to book an Emirates Palace suite",
        "I would love to book an Emirates Palace suite",
        # CodeRabbit #321 (round 40): "now" after the names is a time, refused as "on Friday" is (on 6db7112 Delta was
        # refused); "No Delta now" refuses Delta (above), and so does "I can't fly with Delta" (above)
        "I can't fly with Delta now",
        "I can't fly with Delta right now",
        "I can't fly now with Delta",
        # CodeRabbit #321 (round 40): a colon or period inside a time in figures ends no negation (on 6db7112 "with
        # Delta" after "5:30 PM" asked for Delta), as "at 5 PM" ends none
        "I can't fly at 5:30 PM with Delta",
        "I can't fly at 17:30 with Delta",
        "I can't fly at 5.30 PM with Delta",
        "I can't fly at 5 p.m. with Delta",
        "I can't fly at 5p.m. with Delta",
        "I can't fly at 5 a.m. with Delta",
        "I can't fly at 5 PM with Delta",
    ])
    def test_none(self, text):
        assert _wish(text) == (None, None)

    def test_a_wish_beside_a_refusal_of_another_airline(self):
        # Controls (CodeRabbit #321): the refusal takes only the airline it names.
        assert _wish("Please book Delta. Actually, no Emirates.") == ("Delta", "Emirates")
        assert _wish("Please book Delta or Emirates. No Delta.") == ("Emirates", "Delta")

    def test_only_the_first_lists_of_airlines_are_read(self):
        # CodeRabbit #321: a message that names more lists of airlines than a client does is read for the first ones
        # alone, each in its sentence once, not the whole message for each name: a 20,000-character message naming
        # Delta 2,850 times took 4.9 s.
        from app.pipeline import entity_extractor as ee
        filler = "Delta " * (ee._AIRLINE_LISTS_READ - 1)
        assert _wish(filler + "and please book Emirates") == ("Emirates", None)
        assert _wish(filler + "Delta and please book Emirates") == (None, None)
        calls = []
        original = ee._alone_in_its_clause
        try:
            ee._alone_in_its_clause = lambda *a: calls.append(a[1]) or original(*a)
            assert _wish("Delta " * 2850) == (None, None)
        finally:
            ee._alone_in_its_clause = original
        assert 0 < len(calls) <= ee._AIRLINE_LISTS_READ
        # CodeRabbit #321: the scan of the names stops at the list after the last one read, so the names after it are
        # never read; the last list read keeps the names joined to it. The names the scan takes are counted as the
        # pattern yields them, so a scan that took every name first and read 20 of them fails too (CodeRabbit #321).
        shown, taken = [], []
        display, names = ee._airline_display, ee._AIRLINE_NAME_RE

        class Counted:
            def finditer(self, text):
                for m in names.finditer(text):
                    taken.append(m.start())
                    yield m

        try:
            ee._airline_display = lambda m: shown.append(m) or display(m)
            ee._AIRLINE_NAME_RE = Counted()
            assert ee._airline_lists("Delta " * 2850, ee._AIRLINE_LISTS_READ) == [
                (6 * i, 6 * i + 5, ["Delta"]) for i in range(ee._AIRLINE_LISTS_READ)]
            assert len(taken) == ee._AIRLINE_LISTS_READ + 1   # the lists read, and the first name of the next
            taken.clear()
            assert ee._airline_lists("Delta, Emirates or Qatar. United", 1) == [
                (0, 24, ["Delta", "Emirates", "Qatar"])]
            assert len(taken) == 4
        finally:
            ee._airline_display, ee._AIRLINE_NAME_RE = display, names
        assert len(shown) == ee._AIRLINE_LISTS_READ + 3
        # CodeRabbit #321: one list joined to its last name for the whole message is read no further than
        # _AIRLINE_NAMES_READ names.
        taken.clear()
        try:
            ee._AIRLINE_NAME_RE = Counted()
            assert ee._airline_lists("Delta, " * 2850, ee._AIRLINE_LISTS_READ) == [(0, 7 * ee._AIRLINE_NAMES_READ - 2,
                                                                                ["Delta"])]
        finally:
            ee._AIRLINE_NAME_RE = names
        assert len(taken) == ee._AIRLINE_NAMES_READ + 1
        assert _wish("Delta, " * 2850 + "please book Emirates") == ("Delta", None)

    def test_a_preposition_said_again_joins_after_any_spaces(self):
        # The preposition before the list is found with any spaces after it, so the one said again after "or" joins
        # the second airline to the list, as with one space; the two lists of the same names would give the same wish,
        # so the lists are read here (CodeRabbit #321)
        from app.pipeline import entity_extractor as ee
        for text in ("Please book through  Emirates or through Qatar", "Please book through Emirates or through Qatar",
                     "I don't want to book through  Emirates or through Qatar"):
            assert [names for _, _, names in ee._airline_lists(text, 5)] == [["Emirates", "Qatar"]], text
        # Control: with no preposition before the list, the one after "or" joins nothing.
        assert [names for _, _, names in ee._airline_lists("Emirates is fine, or through Qatar", 5)] == [
            ["Emirates"], ["Qatar"]]

    def test_the_first_clause_end_is_found_without_reading_the_rest(self):
        # CodeRabbit #321: a caller that needs only the first end of a clause stops there, so a message of many short
        # sentences is read once, not once per airline.
        from app.pipeline import entity_extractor as ee
        seen = []

        class Counting:
            def finditer(self, text, start, end):
                for m in ee._AIRLINE_HAD_AFTER_END_RE.finditer(text, start, end):
                    seen.append(m.start())
                    yield m

        text = "Delta was great. " * 50
        first = next(ee._clause_ends(Counting(), text), None)
        assert first is not None and first.start() == text.index(".") and seen == [first.start()]
        # ... and one that needs them all still gets them all, an "and" between two cabins or two places left out.
        ends = [m.start() for m in ee._clause_ends(ee._AIRLINE_HAD_AFTER_END_RE, "to Dubai and Abu Dhabi, then home")]
        assert ends == [len("to Dubai and Abu Dhabi"), len("to Dubai and Abu Dhabi, ")]

    def test_an_airline_s_name_is_still_no_place(self):
        assert places_named("Korean air") == []
        assert places_named("Malaysia Airlines only") == []
        # CodeRabbit #321: nor is a place in an airline's name of more than one word; the place said alone still is.
        assert area_named("I prefer China Southern") is None
        assert area_named("China Eastern please") is None
        assert area_named("I prefer Virgin Australia") is None
        assert extract_entities("I prefer China Southern").destination_area is None
        assert extract_entities("I prefer China Southern").airline_preference == "China Southern"
        # CodeRabbit #321 (round 38): any space within a line between the words, as the airline reading has it: a
        # no-break space, a thin space, an ideographic space; on 770e43f the name was the airline and a trip to China
        for space in ("\u00a0", "\u2009", "\u3000", " \t "):
            named = f"I prefer China{space}Southern"
            assert area_named(named) is None and extract_entities(named).destination_area is None, repr(space)
            assert extract_entities(named).airline_preference == "China Southern", repr(space)
        # ... a line's end still ends it: "China" then "Southern Europe" on the next line is a trip to China
        assert area_named("I want to go to China\u2028Southern Europe could work too") == "China"
        assert area_named("I want to go to China") == "China"
        assert area_named("I want to fly to Australia") == "Australia"
        assert extract_entities("I want to go to China on China Southern").destination_area == "China"
        # CodeRabbit #321: the words of a name are on one line: "China" before a line break and "Southern Europe" after
        # it are a trip to China, and "Japan" then "Airlines ..." on the next line one to Japan
        assert area_named("I want to go to China\nSouthern Europe could work too") == "China"
        assert area_named("I want to go to Japan\nAirlines can wait") == "Japan"
        assert area_named("I want to go to Japan Airlines") is None
        # CodeRabbit #321 (round 39): and any space within a line joins the words of the suffix rule's names too, as it
        # joins the known names' (_LINE_SPACE): on 79e910e "Japan Air Lines" with a no-break space was a trip to Japan;
        # a line's end still ends the name
        for space in ("\u00a0", "\u2009", "\u3000", " \t "):
            assert area_named(f"I want to go to Japan{space}Air Lines") is None, repr(space)
            assert area_named(f"I want to go to Japan{space}Airlines") is None, repr(space)
            assert places_named(f"Fly Air{space}France to Paris") == [("CDG", "destination")], repr(space)
        assert area_named("I want to go to Japan\nAir Lines can wait") == "Japan"
        assert area_named("I want to go to Japan\u2028Air Lines can wait") == "Japan"
        # CodeRabbit #321: the known name is read whole before "Airlines" after it, so its place stays no place.
        assert area_named("I prefer China Southern Airlines") is None
        assert area_named("I prefer Virgin Australia Airlines") is None
        assert extract_entities("I prefer China Southern Airlines").destination_area is None
        assert extract_entities("I want to go to China and fly China Southern Airlines").destination_area == "China"
        # CodeRabbit #321: the known name goes with its suffix, so the place before it stays the trip's; before, the
        # suffix rule read "Miami" and "Airlines" as one name across the blank. Controls: without the suffix, and with
        # a one-word name's suffix.
        assert places_named("From Miami China Southern Airlines") == [("MIA", "origin")]
        assert places_named("From Miami China Southern Airways to Guangzhou") == [("MIA", "origin"), ("CAN", "destination")]
        assert places_named("From Miami China Southern") == [("MIA", "origin")]
        assert places_named("From Miami Delta Airlines") == [("MIA", "origin")]

    def test_the_flight_word_reads_the_spans_of_the_services_once(self):
        # CodeRabbit #321: _flight_word reads the spans of the services once, beside the flight words, never once for
        # each word: a question of many separate phrases of what a ticket includes made the checks the square of their
        # number. Counted, not timed, as below.
        from app.pipeline import entity_extractor as ee
        text = "Does the ticket include Wi-Fi and " * 60 + "a flight on Emirates?"
        real = ee._service_own
        reads = []

        class Spans(list):
            def __iter__(self):
                reads.append(1)
                return super().__iter__()

        with patch.object(ee, "_service_own", lambda *args: Spans(real(*args))):
            word = ee._flight_word(text, 0, len(text))
        assert len(real(text, 0, len(text))) >= 60 and reads == [1]
        assert word is not None and word.group().lower() == "flight"

        # ... and the word it gives is the first one no span holds, as checking each word against each span finds
        def each_against_each(t):
            own = real(t, 0, len(t))
            return next((m.start() for m in ee._AIRLINE_FLIGHT_WORD_RE.finditer(t)
                         if not any(a <= m.start() < b for a, b in own)), None)

        for t in (text, "Does the ticket on Emirates include Wi-Fi?", "the business class ticket includes free Wi-Fi",
                  "seats include Wi-Fi, then a seat", "Is business class Wi-Fi available on a flight?", "no such words",
                  "flight"):
            got = ee._flight_word(t, 0, len(t))
            assert (got.start() if got else None) == each_against_each(t), t

    def test_the_bookings_of_a_service_read_the_services_once(self):
        # CodeRabbit #321: a question or a command of many separate bookings of a lounge, then one airline, reads the
        # services' spans a few times in all, not once for each booking, and the words of a request beside every span
        # once: each booking's own scan of the rest of the question made the checks the square of their number (a
        # question of 72,000 characters took 11.7 s). Counted, not timed, as above.
        from app.pipeline import entity_extractor as ee
        real = ee._service_own
        calls = []

        def counted(*args):
            calls.append(1)
            return real(*args)

        reads = {}
        for n in (50, 500):
            question = "Can I book lounge access, " * n + "on Emirates?"
            command = "Please " + "book lounge access and " * n + "Emirates"
            calls.clear()
            with patch.object(ee, "_service_own", counted):
                asked = ee._asks_about(question, question.index("Emirates"), len(question) - 1)
                booked = ee._books_service(command, command.index("Emirates"))
            assert asked and booked
            reads[n] = len(calls)
        assert reads[50] == reads[500] <= 4, reads
        assert _wish("Can I book lounge access, " * 500 + "on Emirates?") == (None, None)

        # ... and each word of a request is read beside the bookings' spans once, in their order (_outside), not against
        # every span: the starts of the words read grow with the number of bookings, not with its square
        real_words = ee._AIRLINE_REQUEST_WORD_RE
        starts = []

        class Word:
            def __init__(self, m):
                self.m = m

            def start(self):
                starts.append(1)
                return self.m.start()

            def group(self, *args):
                return self.m.group(*args)

        class Words:
            def __getattr__(self, name):
                return getattr(real_words, name)

            def finditer(self, *args):
                return (Word(m) for m in real_words.finditer(*args))

        # ... also the words after the last booking of a service, each in a hotel's booking that holds it (CodeRabbit
        # #321, round 47: only those are read now)
        looked = {}
        for n in (50, 500):
            question = "Can I book lounge access, " * n + "on Emirates?"
            command = "Please " + "book lounge access and " * n + "Emirates"
            hotels = "Please book lounge access and " + "book a hotel and " * n + "Emirates"
            starts.clear()
            with patch.object(ee, "_AIRLINE_REQUEST_WORD_RE", Words()):
                assert ee._asks_about(question, question.index("Emirates"), len(question) - 1)
                assert ee._books_service(command, command.index("Emirates"))
                assert ee._books_service(hotels, hotels.index("Emirates"))
            looked[n] = len(starts)
        assert looked[500] <= 12 * looked[50], looked

        # ... and the bookings it gives are those each booking's own scan of the rest of the question gave: every
        # booking with no flight word after it that is not a service's own (_flight_word, from its end)
        def each_from_its_end(before):
            return [m.span() for pattern in (ee._BOOKS_SERVICE_RE, ee._PREFERS_SERVICE_RE) for m in pattern.finditer(before)
                    if ee._flight_word(before, m.end(), len(before)) is None]

        texts = ["Can I book lounge access and a flight on ", "Can I book lounge access, then book the lounge with ",
                 "Do I need to book extra baggage, a business class seat and the lounge on ",
                 "book the lounge, a ticket that includes Wi-Fi and book more baggage on ",
                 "Do you prefer the food, the business class meals or the lounge on ",
                 "book Wi-Fi, a seat, book the lounge, book business class Wi-Fi on ",
                 "Can I book lounge access " * 3 + "and tickets that include meals on ", "no booking at all on ", ""]
        for before in texts:
            got = ee._booked_services(before, (ee._BOOKS_SERVICE_RE, ee._PREFERS_SERVICE_RE))
            assert got == each_from_its_end(before), before
        assert ee._booked_services(texts[0], (ee._BOOKS_SERVICE_RE,)) == []
        assert ee._booked_services(texts[1], (ee._BOOKS_SERVICE_RE,)) == each_from_its_end(texts[1]) != []

    def test_a_long_run_of_cabin_or_flight_words_is_read_once(self):
        # CodeRabbit #321: _service_own reads each run of cabin words or of flight words once, then what follows it:
        # the spans the two patterns give, a cabin before a service the service's and one before "with" not ...
        from app.pipeline import entity_extractor as ee
        texts = ["Is business class Wi-Fi available on Emirates?", "Is business class with Wi-Fi available on Emirates?",
                 "Does the ticket on Emirates include Wi-Fi?", "Does a business class seat also include lounge access?",
                 "in-flight Wi-Fi", "in-flight business Wi-Fi", "business firstly business Wi-Fi",
                 "premium economy meals and the first-class lounge", "the business class ticket includes free Wi-Fi",
                 "seats include Wi-Fi", "Business-First Wi-Fi", "tickets class has the lounge", "economy economy"]
        for text in texts:
            spans = ([m.span() for m in ee._SERVICE_QUALIFIER_RE.finditer(text)]
                     + [m.span() for m in ee._SERVICE_HOLDER_RE.finditer(text)])
            assert ee._service_own(text, 0, len(text)) == spans, text
        assert ee._service_own(texts[0], 0, len(texts[0])) == [(3, len("Is business class "))]
        assert ee._service_own(texts[1], 0, len(texts[1])) == []
        # ... in one pass: a run of 3,000 of them took 1.5 s and more read from each word (CodeRabbit #321). Counted, not
        # timed, so a pause of the test process fails nothing (CodeRabbit #321): what follows a run is read once for
        # the run, never once for each of its words
        class Counted:
            def __init__(self, pattern):
                self.pattern, self.calls = pattern, 0

            def match(self, *args):
                self.calls += 1
                return self.pattern.match(*args)

        for word in ("business ", "ticket "):
            text = word * 3000 + "on Emirates"
            tails = {name: Counted(getattr(ee, name))
                     for name in ("_SERVICE_QUALIFIER_TAIL_RE", "_SERVICE_HOLDER_TAIL_RE")}
            with patch.multiple(ee, **tails):
                assert ee._service_own(text, 0, len(text)) == []
            runs = (len(list(ee._SERVICE_QUALIFIER_RUN_RE.finditer(text)))
                    + len(list(ee._SERVICE_HOLDER_RUN_RE.finditer(text))))
            assert runs <= 2 and sum(c.calls for c in tails.values()) == runs, (word, runs)
