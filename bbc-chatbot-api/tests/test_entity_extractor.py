"""Tests for entity extraction V1 — regex-based."""

from datetime import date

import pytest
from freezegun import freeze_time
from app.pipeline.entity_extractor import extract_entities, extract_kb_keywords


class TestEmailExtraction:
    def test_simple_email(self):
        e = extract_entities("my email is john@example.com")
        assert e.email == "john@example.com"

    def test_email_in_sentence(self):
        e = extract_entities("send quote to sarah.miller@gmail.com thanks")
        assert e.email == "sarah.miller@gmail.com"

    def test_no_email(self):
        e = extract_entities("I want to fly to London")
        assert e.email is None

    def test_corporate_email(self):
        e = extract_entities("contact me at mike.chen@corp.com")
        assert e.email == "mike.chen@corp.com"

    @pytest.mark.parametrize("text, email", [
        # #3831 (27 Nov 2026): a space before the @, as a phone's keyboard leaves it; nothing was kept.
        ("sarah.k.miller @gmail.com", "sarah.k.miller@gmail.com"),
        ("my email is Sarah.Miller @ gmail.com please", "sarah.miller@gmail.com"),
        ("send it to mike_chen@ corp.co.uk", "mike_chen@corp.co.uk"),
    ])
    def test_an_address_with_a_space_at_the_at(self, text, email):
        assert extract_entities(text).email == email

    @pytest.mark.parametrize("text", [
        "meet @ 5.30pm",                         # no domain after the @
        "budget @ 4.5k per seat",
        "@ home",
        "flying to NYC @ christmas",
        "john @gmail.com or jane @yahoo.com",     # two @: which one is theirs is not guessed
    ])
    def test_control_no_address_without_one(self, text):
        assert extract_entities(text).email is None

    def test_control_an_address_written_whole_is_read_as_before(self):
        assert extract_entities("me@example.com, not you @ there").email == "me@example.com"


class TestPhoneExtraction:
    def test_us_format_dashes(self):
        e = extract_entities("call me at 212-555-0187")
        assert e.phone is not None
        assert "212" in e.phone

    def test_us_format_plus(self):
        e = extract_entities("phone +1-310-555-0293")
        assert e.phone is not None

    def test_no_phone(self):
        e = extract_entities("I need a flight to Paris")
        assert e.phone is None


class TestAirportCodes:
    def test_two_codes(self):
        e = extract_entities("I need JFK to LHR flights")
        assert e.origin_code == "JFK"
        assert e.destination_code == "LHR"

    def test_three_codes_takes_first_two(self):
        e = extract_entities("flying JFK to LHR via CDG")
        assert e.origin_code == "JFK"
        assert e.destination_code == "LHR"

    def test_single_code(self):
        e = extract_entities("I want to go to DXB")
        assert e.destination_code == "DXB"


class TestCityNames:
    def test_new_york_to_london(self):
        e = extract_entities("from New York to London")
        assert e.origin_code == "JFK"
        assert e.destination_code == "LHR"

    def test_miami_to_paris(self):
        e = extract_entities("from Miami to Paris please")
        assert e.origin_code == "MIA"
        assert e.destination_code == "CDG"

    def test_unknown_city(self):
        e = extract_entities("from Timbuktu to Mars")
        assert e.origin_code is None


class TestCitiesTheLeadsUse:
    """28 Nov 2026: the airports the leads of 120 days held three times or more that no city name gave
    ("Newark to Saigon" read no route), the island and beach destinations clients ask for, and a destination
    of two words or more, read as its first word: "to Los Angeles" was Lagos, "to San Francisco" San Diego,
    "to New York" nothing. Phrasings invented."""

    @pytest.mark.parametrize("text,origin,dest", [
        ("Newark to Saigon", "EWR", "SGN"),
        ("Grand Rapids to Lisbon", "GRR", "LIS"),
        ("from Baltimore to Tel Aviv", "BWI", "TLV"),
        ("Atlanta to Berlin", "ATL", "BER"),
        ("Phoenix to Santorini", "PHX", "JTR"),
        ("from Perth to Phuket", "PER", "HKT"),
        ("JFK to bali", "JFK", "DPS"),
        ("Houston to Naples", "IAH", "NAP"),
        ("Dallas to Cape Town", "DFW", "CPT"),
        ("Chicago to Ho Chi Minh City", "ORD", "SGN"),
        ("flying to the maldives", None, "MLE"),
        ("Atlanta to Punta Cana next week", "ATL", "PUJ"),
        ("BWI to BER", "BWI", "BER"),
    ])
    def test_the_cities_the_leads_use(self, text, origin, dest):
        e = extract_entities(text)
        assert (e.origin_code, e.destination_code) == (origin, dest)

    @pytest.mark.parametrize("text,dest", [
        ("Boston to Los Angeles", "LAX"),
        ("Miami to San Francisco", "SFO"),
        ("Paris to New York in May", "JFK"),
        ("London to Hong Kong", "HKG"),
        ("flights from Dallas to Abu Dhabi", "AUH"),
        ("Seattle to Kuala Lumpur.", "KUL"),
        ("Denver to Salt Lake City", "SLC"),
        ("Paris to Rio de Janeiro", "GIG"),
        ("Denver to Las Vegas, 2 people", "LAS"),
        ("Miami to Porto Alegre", "POA"),           # not Porto, the first word
    ])
    def test_a_destination_of_several_words(self, text, dest):
        assert extract_entities(text).destination_code == dest

    @pytest.mark.parametrize("text,dest", [
        ("JFK to SAN", "SAN"),          # a code typed in capitals
        ("Boston to LOS", "LOS"),
        ("Houston to Lagos", "LOS"),
        ("jfk to lhr", "LHR"),          # a code alone, in lower case, as before
        ("Miami to San Fran", None),    # the start of a longer name is no code
        ("Dubai to Male", None),        # a name that is also a word is left to the AI's reading
        ("we fly to the airport", None),
    ])
    def test_codes_and_the_starts_of_names(self, text, dest):
        assert extract_entities(text).destination_code == dest

    def test_codes_that_are_words_in_capitals_are_no_airports(self):
        from app.pipeline.entity_extractor import AIRPORTS, CITY_TO_CODE

        words = {"DAY", "DAD", "SAT", "PER", "FAT", "LIT", "NAP", "AMA", "SAL", "CTA", "AMD", "CPT", "MEM",
                 "OAK", "BUF", "ALB", "RIC", "TIA", "OMA", "MYR", "HER"}
        assert not words & AIRPORTS
        e = extract_entities("ME AND MY DAD, SAT OR SUN, 500 MYR PER PERSON")
        assert (e.origin_code, e.destination_code) == (None, None)
        # Their cities still read by name.
        assert CITY_TO_CODE["dayton"] == "DAY" and extract_entities("Denver to Perth").destination_code == "PER"

    def test_heraklion_reads_and_her_stays_a_word(self):
        # #3932 (29 Nov 2026): the client flew to Heraklion, which only the AI's reading knew.
        assert extract_entities("Boston to Heraklion").destination_code == "HER"
        assert extract_entities("New York to Iraklion").destination_code == "HER"
        e = extract_entities("Boston to London, and please send the fares to her too")
        assert (e.origin_code, e.destination_code) == ("BOS", "LHR")

    @pytest.mark.parametrize("path,city", [
        ("/business-class-flights/ho-chi-minh-city", "Ho Chi Minh City"),
        ("/business-class-flights/maldives", "Maldives"),
        ("/business-class-flights/barcelona", "Barcelona"),
    ])
    def test_the_landing_pages_of_the_new_cities(self, path, city):
        from app.pipeline.entity_extractor import parse_landing_hints

        assert parse_landing_hints(path) == {"destination_city": city, "landing_kind": "city"}


class TestPlacesWithTheirRoles:
    """places_named / sides_said / turned_down (29 Nov 2026): one side of the trip said on its own, the answers after
    the contact ("From Chicago", "No, Dublin") and the itinerary told to an agent in a sentence ("flying out of
    Louisville Kentucky on June 2nd to Paris"). extract_entities itself reads them no more than before."""

    @pytest.mark.parametrize("text,sides", [
        ("From Chicago", ("ORD", None)),
        ("Yes, from Chicago", ("ORD", None)),
        ("Flights from ORD", ("ORD", None)),
        ("from new york", ("JFK", None)),
        ("Heading to Heraklion", (None, "HER")),
        ("fly into Rome and back from Venice", (None, "FCO")),
        ("It would be nice to go to Paris", (None, "CDG")),
        ("not from Boston, from Chicago", ("ORD", None)),
        ("We will be flying out of Louisville Kentucky on June 2nd to Paris France CDG airport and return from "
         "Nice on June 15th back to Louisville", ("SDF", "CDG")),
    ])
    def test_a_side_said_with_its_word(self, text, sides):
        from app.pipeline.entity_extractor import sides_said

        assert sides_said(text) == sides

    @pytest.mark.parametrize("text", [
        "Chicago",                                 # a place alone: the question it answers decides
        "Chicago, Rome",
        "returning from Milan",                    # the way back's start (trip_constraints)
        "Rome in May, back from Venice",
        "I got an email from Austin",              # a from that is no flight's
        "my friend from Boston recommended you",
        "please send it to her",                   # HER is a word
        "I want to add my wife",                   # a code in lower case is a word (ADD)
        "from ord",
        "from nice",                               # a city that is a word, not capitalised
        "la playa",
        "we fly to the airport",
        "from Boston or from Chicago",             # two origins: neither
        "Japan in 2027",
    ])
    def test_no_side_without_its_word(self, text):
        from app.pipeline.entity_extractor import sides_said

        assert sides_said(text) == (None, None)

    def test_the_places_in_order_and_the_one_turned_down(self):
        from app.pipeline.entity_extractor import places_named, turned_down

        assert places_named("Dublin, not Barcelona") == [("DUB", None)]
        assert turned_down("Dublin, not Barcelona") == {"BCN"}
        assert places_named("No, Dublin, from Boston") == [("DUB", None), ("BOS", "origin")]
        assert turned_down("No, Dublin") == set()
        assert places_named("Chicago, Rome") == [("ORD", None), ("FCO", None)]
        assert places_named("fly into Rome and back from Venice") == [("FCO", "destination"), ("VCE", None)]

    @pytest.mark.parametrize("text", ["From Chicago", "No, Dublin, from Boston", "fly into Rome and back from Venice"])
    def test_extract_entities_reads_no_more_than_before(self, text):
        # A lone side fills an empty one where the caller checks the lead (operator_card, after_contact): read in
        # every message of a chat with Skye, a "to <name>" would replace the lead's destination.
        e = extract_entities(text)
        assert (e.origin_code, e.destination_code) == (None, None)
        # "Heading to Heraklion" was a route pattern's reading already (a "to" alone): it stays one.
        assert extract_entities("Heading to Heraklion").destination_code == "HER"


class TestARoughTimeAnAreaAndAnOpenDestination:
    """travel_period, area_named, DESTINATION_OPEN_RE (29 Nov 2026): the answers to "What month or dates should we
    check? A rough idea is fine." and "Japan in 2027" kept nothing on the lead."""

    @pytest.mark.parametrize("text, when", [
        ("June", "June"), ("in June", "June"), ("June 2027", "June 2027"), ("sometime in June", "June"),
        ("mid June", "mid June"), ("early March 2027", "early March 2027"), ("March or April", "March or April"),
        ("April/May", "April to May"), ("first week of July", "first week of July"), ("in Jan", "January"),
        ("the summer", "summer"), ("next spring", "next spring"), ("spring 2027", "spring 2027"),
        ("in the fall", "fall"), ("Christmas", "Christmas"), ("around Easter", "Easter"), ("2027", "2027"),
        ("Japan in 2027", "2027"), ("next year", "2027"), ("next month", "December 2026"),
    ])
    def test_a_rough_time(self, text, when):
        from app.pipeline.entity_extractor import travel_period

        assert travel_period(text, date(2026, 11, 29)) == when

    @pytest.mark.parametrize("text", [
        "we may fly", "May I ask a question", "May", "March",  # the verb, or a month alone (the question's to read)
        "Jan and I", "prices fall", "my number is 2027", "flight 2027 cancelled", "$2027",
        "I already filled it out",
    ])
    def test_no_time_in_words_that_are_none(self, text):
        from app.pipeline.entity_extractor import travel_period

        assert travel_period(text, date(2026, 11, 29)) is None

    def test_a_date_says_more(self):
        e = extract_entities("June 10-20")
        assert e.departure_date and e.travel_when is None

    @pytest.mark.parametrize("text, area", [
        ("Japan in 2027", "Japan"), ("somewhere in Europe", "Europe"), ("Turkey", "Turkey"),
        ("summer vacation in Italy", "Italy"), ("Flights from the UK to Japan", "Japan"),
        ("I'm from India", None), ("turkey dinner", None),
        # The origin's cues of a city mark an area's too, and "to" says the place over a name said with no role
        # (CodeRabbit #301).
        ("I'm flying out of India to Japan", "Japan"), ("Leaving Canada for Europe", "Europe"),
        ("departing from the UK", None), ("not Japan, Korea", "South Korea"),
        ("Send it to Spain, we go to Portugal", "Portugal"), ("My friend from Spain recommended Japan", "Japan"),
    ])
    def test_an_area_with_no_city(self, text, area):
        assert extract_entities(text).destination_area == area

    def test_a_city_says_more_than_its_area(self):
        assert extract_entities("Boston to Tokyo, Japan").destination_area is None

    @pytest.mark.parametrize("text, open_", [
        ("anywhere warm", True), ("Anywhere.", True), ("open to suggestions", True), ("not sure where yet", True),
        ("surprise us", True), ("flexible on destination", True),
        ("anywhere in that window", None), ("I can fly anywhere in June", None),
    ])
    def test_a_destination_left_open(self, text, open_):
        assert extract_entities(text).destination_open is open_

    def test_flexible_on_the_destination_is_not_flexible_dates(self):
        assert extract_entities("flexible on destination").date_flexible is None
        assert extract_entities("our dates are flexible").date_flexible is True

    def test_the_agents_line_names_them(self):
        from app.services.lead_service import build_chat_context_line

        line = build_chat_context_line({"travel_when": "2027", "destination_area": "Japan", "destination_open": True})
        assert line == "Chat: When=2027 | Area=Japan | Destination=open to ideas"


class TestNameExtraction:
    def test_my_name_is(self):
        e = extract_entities("My name is John Thompson")
        assert e.name == "John Thompson"

    def test_im(self):
        e = extract_entities("Hi, I'm Sarah")
        assert e.name == "Sarah"

    def test_no_name(self):
        e = extract_entities("I want a flight")
        assert e.name is None


class TestPassengers:
    def test_explicit(self):
        e = extract_entities("2 passengers business class")
        assert e.passengers == 2

    def test_just_me(self):
        e = extract_entities("just me flying business")
        assert e.passengers == 1

    def test_two_of_us(self):
        e = extract_entities("two of us going to Rome")
        assert e.passengers == 2


class TestCabinClass:
    def test_business(self):
        e = extract_entities("I want business class to London")
        assert e.cabin_class == "business"

    def test_first(self):
        e = extract_entities("first class JFK to DXB")
        assert e.cabin_class == "first"


class TestCombined:
    def test_full_message(self):
        e = extract_entities(
            "Hi, I'm John Thompson. I need business class flights "
            "from New York to London for 2 passengers. "
            "Email: john@example.com, phone +1-212-555-0187"
        )
        assert e.name == "John Thompson"
        assert e.email == "john@example.com"
        assert e.phone is not None
        assert e.origin_code == "JFK"
        assert e.destination_code == "LHR"
        assert e.passengers == 2
        assert e.cabin_class == "business"

    def test_minimal_message(self):
        e = extract_entities("hello")
        assert e.email is None
        assert e.phone is None
        assert e.name is None
        assert e.origin_code is None


class TestKBKeywords:
    def test_removes_stopwords(self):
        kw = extract_kb_keywords("I want to fly from New York to London")
        assert "want" not in kw
        assert "from" not in kw

    def test_keeps_meaningful(self):
        kw = extract_kb_keywords("business class baggage allowance London")
        assert "baggage" in kw or "allowance" in kw
        assert "london" in kw

    def test_airport_codes_boosted(self):
        kw = extract_kb_keywords("flights from JFK to LHR nonstop")
        assert kw[0] == "jfk" or kw[1] == "lhr"


@freeze_time("2026-07-20")
class TestDateExtraction:
    """Test date extraction from chat messages. Frozen at 2026-07-20 so
    assertions stay stable across real-world time (and prove the future gate)."""

    def test_month_day(self):
        # March 15 already passed in 2026 → next occurrence 2027.
        e = extract_entities("I want to fly March 15")
        assert e.departure_date == "2027-03-15"

    def test_month_abbreviated(self):
        e = extract_entities("Departing Mar 20")
        assert e.departure_date == "2027-03-20"

    def test_day_month_inverted(self):
        e = extract_entities("Leaving on 15th March")
        assert e.departure_date == "2027-03-15"

    def test_numeric_with_year(self):
        # Explicit past year 2026 (March already passed) → corrected forward.
        e = extract_entities("Flying 3/15/2026")
        assert e.departure_date == "2027-03-15"

    def test_numeric_no_year(self):
        e = extract_entities("Travel on 3/15")
        assert e.departure_date == "2027-03-15"

    def test_range_dash(self):
        e = extract_entities("March 15-22 business class")
        assert e.departure_date == "2027-03-15"
        assert e.return_date == "2027-03-22"

    def test_month_day_with_year(self):
        # June 10, 2026 already passed → corrected to next occurrence 2027.
        e = extract_entities("June 10, 2026")
        assert e.departure_date == "2027-06-10"

    def test_future_month_same_year(self):
        # August 15 is still ahead of Jul 20 → stays 2026.
        e = extract_entities("Flying August 15, 2026")
        assert e.departure_date == "2026-08-15"

    def test_future_month_no_year(self):
        e = extract_entities("Departing December 10")
        assert e.departure_date == "2026-12-10"

    def test_no_dates(self):
        e = extract_entities("I need a flight to London")
        assert e.departure_date is None
        assert e.return_date is None

    def test_ordinal(self):
        # April 3 already passed → 2027.
        e = extract_entities("Departing on the 3rd of April")
        assert e.departure_date == "2027-04-03"

    def test_numeric_ddmm_first_gt_12(self):
        # 15/03/2026 — first number 15 can't be a month → DD/MM → 15 March.
        e = extract_entities("Flying 15/03/2026")
        assert e.departure_date == "2027-03-15"

    def test_numeric_mmdd_ambiguous_unchanged(self):
        # 09/05 — both <= 12 → stays MM/DD (September 5), future in 2026.
        e = extract_entities("Travel on 09/05")
        assert e.departure_date == "2026-09-05"

    def test_combined_with_route(self):
        e = extract_entities("JFK to LHR March 15-22 business class for 2 passengers")
        assert e.origin_code == "JFK"
        assert e.destination_code == "LHR"
        assert e.departure_date == "2027-03-15"
        assert e.return_date == "2027-03-22"
        assert e.cabin_class == "business"
        assert e.passengers == 2

    def test_invalid_date_ignored(self):
        e = extract_entities("Flying on February 30")
        assert e.departure_date is None


@freeze_time("2026-11-23")
class TestRangeEndsAndMonthYear:
    """23 Nov 2026: a range whose end is only a day, written with a word ("april 5 to 26"), kept the
    departure and lost the return; "Nov. 8" (with the period) was no date; a month with its year
    ("January 2027") became the 20th, a day no client wrote. Phrasings written like the chats', none
    copied from one."""

    @pytest.mark.parametrize("text,dep,ret", [
        ("april 5 to 26", "2027-04-05", "2027-04-26"),
        ("december 15 to 27", "2026-12-15", "2026-12-27"),
        ("january 9 t0 23 round trip 2027", "2027-01-09", "2027-01-23"),
        ("Feb 3rd through the 10th", "2027-02-03", "2027-02-10"),
        ("March 28-5", "2027-03-28", "2027-04-05"),          # the end before the start: next month
        ("december 31 to 3", "2026-12-31", "2027-01-03"),
        ("November 20-28", "2027-11-20", "2027-11-28"),      # never a return a year before the departure
        ("March 15-22", "2027-03-15", "2027-03-22"),         # as before
        ("dec 23 to jan 02", "2026-12-23", "2027-01-02"),    # as before
        ("May 6 to 7", "2027-05-06", "2027-05-07"),
        # An end with its own month is a whole date, read by the named dates (CodeRabbit #279).
        ("May 6 to 7 June", "2027-05-06", "2027-06-07"),
        ("March 15-22 April", "2027-03-15", "2027-04-22"),
    ])
    def test_a_range_with_a_day_for_its_end(self, text, dep, ret):
        e = extract_entities(text)
        assert (e.departure_date, e.return_date) == (dep, ret)

    @pytest.mark.parametrize("text", [
        "march 5 - 10 days", "april 7 to 2 people", "june 9 to 12:30", "may 6 to 7 pm", "december 28 to 2 weeks",
    ])
    def test_a_length_a_count_or_a_time_is_no_return(self, text):
        e = extract_entities(text)
        assert e.departure_date is not None
        assert e.return_date is None

    def test_a_day_the_month_lacks_is_no_return(self):
        e = extract_entities("feb 27 to 30")
        assert (e.departure_date, e.return_date) == ("2027-02-27", None)

    @pytest.mark.parametrize("text,dep,ret", [
        ("we land on nov. 8 and fly home on nov. 16.", "2027-11-08", "2027-11-16"),
        ("Nov.14", "2027-11-14", None),
        ("6 nov. 2027", "2027-11-06", None),
    ])
    def test_a_month_with_a_period(self, text, dep, ret):
        e = extract_entities(text)
        assert (e.departure_date, e.return_date) == (dep, ret)

    @pytest.mark.parametrize("text", [
        "in Nov 2026", "sometime in June 2027", "dec 2026 - jan 2027", "January 2027 for two weeks",
    ])
    def test_a_month_with_its_year_is_no_day(self, text):
        e = extract_entities(text)
        assert e.departure_date is None and e.return_date is None


@freeze_time("2026-11-28")
class TestRangesWithTheMonthLast:
    """#3830 (27 Nov 2026): "7-22 August" kept the 22nd as the departure and no return; the ranges whose month
    comes only with the last day all did, and "the 7th of August to the 22nd" lost its return. Phrasings
    written like the chats', none copied from one."""

    @pytest.mark.parametrize("text,dep,ret", [
        ("7-22 August", "2027-08-07", "2027-08-22"),
        ("7 to 22 August", "2027-08-07", "2027-08-22"),
        ("from 7 to 22 of August", "2027-08-07", "2027-08-22"),
        ("7th-22nd August", "2027-08-07", "2027-08-22"),
        ("we would go 7 - 22 august", "2027-08-07", "2027-08-22"),
        ("the 7th to the 22nd of August", "2027-08-07", "2027-08-22"),
        ("7th to August 22", "2027-08-07", "2027-08-22"),
        ("from the 3rd to March 15", "2027-03-03", "2027-03-15"),
        ("the 7th of August to the 22nd", "2027-08-07", "2027-08-22"),
        ("7 Aug - 22", "2027-08-07", "2027-08-22"),
        # The first day after the last one: it is in the month before.
        ("20th to January 5", "2026-12-20", "2027-01-05"),
        ("28-5 March", "2027-02-28", "2027-03-05"),
        ("the 3rd to March 1", "2027-02-03", "2027-03-01"),
        # A year with the last day.
        ("7-22 Aug 2027", "2027-08-07", "2027-08-22"),
        ("28-5 January 2027", "2026-12-28", "2027-01-05"),
        ("20th to January 5, 2027", "2026-12-20", "2027-01-05"),
        ("the 7th of August 2027 to the 22nd", "2027-08-07", "2027-08-22"),
        # A count before the dates, and the first range written wins.
        ("we will be 2-3 people 7-22 August", "2027-08-07", "2027-08-22"),
        ("I can do 7-22 August or 10-25 August", "2027-08-07", "2027-08-22"),
    ])
    def test_the_first_day_is_the_departure_and_the_last_the_return(self, text, dep, ret):
        e = extract_entities(text)
        assert (e.departure_date, e.return_date) == (dep, ret)
        assert e.trip_type == "round_trip"

    @pytest.mark.parametrize("text,dep,ret", [
        ("August 7-22", "2027-08-07", "2027-08-22"),
        ("August 7 to 22", "2027-08-07", "2027-08-22"),
        ("Aug 7 - Aug 22", "2027-08-07", "2027-08-22"),
        ("7 August to 22 August", "2027-08-07", "2027-08-22"),
        ("7th August - 22nd August", "2027-08-07", "2027-08-22"),
        ("from August 7th to the 22nd", "2027-08-07", "2027-08-22"),
        ("Dec 20 - Jan 5", "2026-12-20", "2027-01-05"),
        ("20 Dec to 5 Jan", "2026-12-20", "2027-01-05"),
        ("Dec 20th - 5th January", "2026-12-20", "2027-01-05"),
        ("May 6th to June 7", "2027-05-06", "2027-06-07"),
        ("May 6 to 7 June", "2027-05-06", "2027-06-07"),
        ("march 28-5", "2027-03-28", "2027-04-05"),
        ("leaving on the 7th of August", "2027-08-07", None),
        ("7 august", "2027-08-07", None),
        ("returning August 22", None, "2027-08-22"),
    ])
    def test_what_was_read_before_reads_the_same(self, text, dep, ret):
        e = extract_entities(text)
        assert (e.departure_date, e.return_date) == (dep, ret)

    @pytest.mark.parametrize("text,dep", [
        ("Option 2 - March 15", "2027-03-15"),      # a bare number with no "th" or "the" is no first day
        ("7 August to 2 people", "2027-08-07"),
        ("7 August to 10:30", "2027-08-07"),
        ("7 August - 10 days", "2027-08-07"),
        ("10:30 - 22 August", "2027-08-22"),
        ("3-4 people in August", None),
    ])
    def test_no_range_where_the_numbers_are_something_else(self, text, dep):
        e = extract_entities(text)
        assert (e.departure_date, e.return_date) == (dep, None)

    def test_a_first_day_the_month_lacks_leaves_the_dates_unread(self):
        # The 30th of February does not exist: the 5th of March is the return of a range, not a departure.
        e = extract_entities("30-5 March")
        assert (e.departure_date, e.return_date) == (None, None)


@freeze_time("2026-11-23")
class TestACountWithADashIsNoDate:
    """23 Nov 2026: a stay or a count written with a dash ("for 2-3 weeks", "10-14 days") was read as a month
    and a day (the 3rd of February, the 14th of October) and became the lead's departure. 7 such messages in
    60 days, 6 of them in chats that had an agent; #279 reads the agent's part by default. Phrasings invented."""

    @pytest.mark.parametrize("text", [
        "for 2-3 weeks", "10-14 days", "we'd stay 5-7 nights", "3-4 days in Rome", "a 3-4 hour layover",
        "1-2 stops is fine", "we are 3-4 people", "2-3 bags each", "give me 2-3 options", "10-15% off", "1-2 pm",
    ])
    def test_a_length_or_a_count_is_no_date(self, text):
        e = extract_entities(text)
        assert (e.departure_date, e.return_date) == (None, None)

    def test_the_count_is_still_read_as_travellers(self):
        assert extract_entities("we are 3-4 people").passengers == 4

    @pytest.mark.parametrize("text,dep,ret", [
        ("on 12-15", "2026-12-15", None),
        ("12-20 2 adults", "2026-12-20", None),
        ("12/20 for 2 weeks", "2026-12-20", None),
        ("dec 20 for 2-3 weeks", "2026-12-20", None),
        ("3/15 pm flight", "2027-03-15", None),             # a slash is a date, whatever follows
        ("12/20-1/5", "2026-12-20", "2027-01-05"),
        ("12/23/26-1/3/27", "2026-12-23", "2027-01-03"),
        ("12-15-2026 2 weeks", "2026-12-15", None),         # with its year, a date
    ])
    def test_a_date_written_in_digits_is_still_a_date(self, text, dep, ret):
        e = extract_entities(text)
        assert (e.departure_date, e.return_date) == (dep, ret)

    def test_a_range_ending_in_stops_is_no_return(self):
        e = extract_entities("march 5 to 2 stops")
        assert (e.departure_date, e.return_date) == ("2027-03-05", None)


@freeze_time("2026-11-29")
class TestTheWayBackNamedByItsDate:
    """29 Nov 2026: a client gave the way back as its date with "return" after it, and the date became the
    departure. In 90 days 16 client messages gave a single date right after a word of the way back ("return June 9",
    "flying back June 9") and 6 right before one, with none of the words the parser knew ("returning", "back on",
    "return on"), and each was read the same way. Phrasings and dates invented."""

    @pytest.mark.parametrize("text,dep,ret", [
        ("June 9 return", None, "2027-06-09"),
        ("9 June back", None, "2027-06-09"),
        ("June 9th for the return", None, "2027-06-09"),
        ("return June 9", None, "2027-06-09"),
        ("Return: 9 June", None, "2027-06-09"),
        ("the return flight is June 9", None, "2027-06-09"),
        ("flying back June 9", None, "2027-06-09"),
        ("we fly home on June 9", None, "2027-06-09"),
        ("back home June 9", None, "2027-06-09"),
        ("leaving May 20, return June 9", "2027-05-20", "2027-06-09"),
        ("May 20 out and June 9 back", "2027-05-20", "2027-06-09"),
        # The way back said first, the way out marked after it (CodeRabbit #301).
        ("Return June 16; depart June 6", "2027-06-06", "2027-06-16"),
        ("return June 16, leaving on June 6", "2027-06-06", "2027-06-16"),
        ("returning June 16, departing June 6", "2027-06-06", "2027-06-16"),
        # Only so marked: a second date with no word of the way out leaves the departure unset.
        ("Return June 16, June 6", None, "2027-06-16"),
        ("Return June 16", None, "2027-06-16"),
    ])
    def test_the_date_beside_a_word_of_the_way_back_is_the_return(self, text, dep, ret):
        e = extract_entities(text)
        assert (e.departure_date, e.return_date) == (dep, ret)

    @pytest.mark.parametrize("text,dep,ret", [
        ("no return, one way on May 20", "2027-05-20", None),
        ("a return flight on May 20", "2027-05-20", None),       # a round trip, said the British way
        ("May 20 return ticket", "2027-05-20", None),
        ("May 20 back and forth", "2027-05-20", None),
        ("June 9 back on the 16th", "2027-06-09", None),         # leaves on the 9th
        ("push it back June 9", "2027-06-09", None),             # a date moved
        ("call me back June 9", "2027-06-09", None),
        ("I'll get back to you June 9", "2027-06-09", None),
        ("7-22 August return", "2027-08-07", "2027-08-22"),      # a range is still read whole
        ("returning June 9", None, "2027-06-09"),                # the words read before, as before
        ("back on June 9", None, "2027-06-09"),
    ])
    def test_no_such_word_beside_the_date_reads_as_before(self, text, dep, ret):
        e = extract_entities(text)
        assert (e.departure_date, e.return_date) == (dep, ret)


@freeze_time("2026-11-29")
class TestTomorrowIsTheFlightOnlyWhenSaidSo:
    """29 Nov 2026: a client answered "when can we call you?" with "today or tomorrow", and the lead's departure
    in May became the next day. Of the 18 client messages with "tomorrow" in 90 days, 12 answered a question
    about a call, three of those (in two chats) moved the lead's departure to the next day, and none was a bare
    answer to a question about dates: that one is left to the AI's reading, which sees the question. Phrasings
    invented."""

    @pytest.mark.parametrize("text", [
        "today or tomorrow", "tomorrow morning works", "tomorrow", "call me tomorrow",
        "I'll get back to you tomorrow", "please return the call tomorrow", "I'll book the flight tomorrow",
        "we leave tomorrow, can you call me?",
    ])
    def test_a_tomorrow_said_of_no_flight_is_no_departure(self, text):
        e = extract_entities(text)
        assert (e.departure_date, e.return_date) == (None, None)

    @pytest.mark.parametrize("text", [
        "we fly tomorrow", "leaving tomorrow", "is there a flight tomorrow?", "we are flying out tomorrow",
        "tomorrow's flight to Rome",
        # A call in another sentence says nothing of the flight's "tomorrow" (CodeRabbit #301).
        "We fly tomorrow. Call me today.", "We fly tomorrow!\nPlease text me the fares",
    ])
    def test_a_flight_tomorrow_is_still_the_departure(self, text):
        assert extract_entities(text).departure_date == "2026-11-30"

    def test_a_call_tomorrow_leaves_the_trip_s_own_words_read(self):
        assert extract_entities("call me tomorrow, we fly next month").departure_date == "2026-12-15"
