"""Entity extraction V1 — regex patterns for structured data from chat messages.

Extracts: email (99%), phone (95%), airport codes (100%), 
city names top-20 (100%), passengers, cabin class, name (~70%).

Does NOT extract: dates from text, verbal phone numbers, airport aliases.
Those are V2 (Claude-based extraction).
"""

import re
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

from app.flags import flag
from app.pipeline import date_ranges

logger = logging.getLogger(__name__)


@dataclass
class ExtractedEntities:
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    origin_code: Optional[str] = None
    destination_code: Optional[str] = None
    passengers: Optional[int] = None
    cabin_class: Optional[str] = None
    # A cabin the client would also take, beside the one asked for ("otherwise premium economy"), by its name for
    # the agent ("Premium Economy"): read_cabin.
    cabin_alternative: Optional[str] = None
    # Cabins to price beside the lead's own, to compare ("Can you also quote economy?"): keys, in the order said
    # (read_cabins). lead_service names them for the agent, without the lead's own cabin.
    cabin_compare: Optional[list] = None
    # Cabins by traveller or by leg, in the client's words ("1 business and 2 economy"): read_cabins.
    cabin_mix: Optional[str] = None
    departure_date: Optional[str] = None   # YYYY-MM-DD
    return_date: Optional[str] = None      # YYYY-MM-DD
    trip_type: Optional[str] = None        # one_way, round_trip
    children_count: Optional[int] = None
    infant_count: Optional[int] = None
    # Sales-methodology signals. The chat never asks for the volunteered ones —
    # it keeps them when the client offers them, for the consultant's call.
    occasion: Optional[str] = None         # business, celebration, family, medical, raw phrase
    booking_for: Optional[str] = None      # boss, parents, wife… when booking for someone else
    itinerary: Optional[str] = None        # full leg chain when >2 cities (multi-city)
    date_flexible: Optional[bool] = None
    # How far the dates move, said in so many words ("+/- 1 day", "a day before or two after"), and each leg's range
    # when both legs have one (date_ranges, #3969).
    dates_flex: Optional[str] = None
    dates_legs: Optional[list] = None
    # The dates given are a window the whole trip can fall in, not the departure and the return (DATES_WINDOW_RE).
    dates_window: Optional[bool] = None
    # How long they stay, in their words made plain: "2-3 weeks", "10 nights", "a month" (stay_length_of).
    stay_length: Optional[str] = None
    airline_preference: Optional[str] = None
    airline_avoid: Optional[str] = None
    nonstop_only: Optional[bool] = None
    # The most stops the client takes ("max 1 stop", "two stops at most"): 1 or 2 (MAX_STOPS_RE).
    max_stops: Optional[int] = None
    # A rough time with no date ("June", "spring 2027", "next year"), an area with no city ("Japan", "Europe"), a
    # destination left open ("anywhere warm"): what the agent searches with until the dates and the city come
    # (29 Nov 2026, the answers after the contact: "Japan in 2027" kept nothing). travel_period, area_named.
    travel_when: Optional[str] = None
    destination_area: Optional[str] = None
    destination_open: Optional[bool] = None
    budget_hint: Optional[str] = None
    price_seen: Optional[str] = None
    best_call_time: Optional[str] = None
    # How the client wants to be reached, when they say it: "text", "email",
    # "no calls" (comma-joined). The consultant reads it before dialling.
    contact_channel: Optional[str] = None
    # A call wanted before any other way ("preferred is call", "call first"): True, or None when not said (call_first_of).
    call_first: Optional[bool] = None
    # What the client needs on the trip, as labels ("aisle seat; travel insurance"): needs_of().
    needs: Optional[str] = None
    # Set ONLY on the correction path (context given): "17th am" — the
    # morning/evening preference rides into the lead notes.
    time_preference: Optional[str] = None
    # Two dates the client offered as alternatives ("Oct 1 or Oct 8") —
    # the pipeline must ASK which, never choose.
    date_alternatives: Optional[list] = None


# ── Patterns ──────────────────────────────────────────────────

# An address's name starts the word it is in: after a space, a mark or nothing. Never inside a masked one: "j***doe"
# gave "doe@gmail.com", an address the client never wrote (CodeRabbit #305).
_LOCAL_START = r'(?<![^\s,;:(<\[{"\'=/“‘«‹`])'
EMAIL_RE = re.compile(_LOCAL_START + r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b')
# An address typed with a space at the @ ("john.doe @gmail.com": a phone's keyboard puts one after the word it
# completes). #3831 (27 Nov 2026) wrote it so in the chat: nothing was kept, and the bot told the client the fares
# would go "to that address". Read only when the message has one @ and EMAIL_RE finds no address in it.
SPACED_EMAIL_RE = re.compile(
    _LOCAL_START + r'([A-Za-z0-9._%+-]+)[ \t]{0,2}@[ \t]{0,2}'
    r'([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b'
)
# An email's domain after an @ ("@gmail.com"), whatever is before it.
_AT_DOMAIN_RE = re.compile(r'@[ \t]{0,2}[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b')


def email_in(text: Optional[str]) -> Optional[str]:
    """The email address a message carries, lower-cased, or None."""
    text = (text or "").strip()
    m = EMAIL_RE.search(text)
    if m:
        return m.group(0).lower()
    if text.count("@") == 1:
        m = SPACED_EMAIL_RE.search(text)
        if m:
            return f"{m.group(1)}@{m.group(2)}".lower()
    return None


def unreadable_email(text: Optional[str]) -> bool:
    """The message names an email's domain ("@gmail.com") and no address can be read from it: a masked
    "j***@gmail.com", two addresses written with spaces at the @. Nothing of it is saved. #3680 (25 Nov 2026) heard
    "Email's captured" and #3831 (27 Nov) that the fares would go "to that address"; neither was on the lead."""
    return bool(_AT_DOMAIN_RE.search(text or "")) and email_in(text) is None

PHONE_RE = re.compile(
    r'(?:\+?1[-.\s]?)?\(?[2-9]\d{2}\)?[-.\s]?\d{3}[-.\s]?\d{4}'
    # A number never ends on a lone digit after a space or a dash: that digit is the next field
    # ("+61 412 345 678 2 adults", "0412 345 678 2 passengers" — CodeRabbit #270).
    r'|(?:\+\d{1,3}[-.\s]?)(?:\d[-.\s]?){7,14}\d(?<![-.\s]\d)'
    # A number typed the local way, with its trunk 0 and no country code
    # ("0412 345 678", "07911 123456"): #3296 was never taken. The country
    # comes from the visit (app.services.phone_country) when it is formatted.
    r'|(?<![\d+])0[1-9](?:[-.\s]?\d){7,11}(?!\d)(?<![-.\s]\d)'
)
# "01.12.2026", "05-10-2026 to 05-20-2026": a date has the shape of a local number.
_DATE_LIKE = re.compile(r"^\d{1,2}[./-]\d{1,2}[./-]\d{2,4}$")

AIRPORTS = {
    "JFK", "LHR", "CDG", "FCO", "LAX", "SFO", "ORD", "MIA", "BOS", "ATL",
    "DXB", "SIN", "HKG", "NRT", "HND", "ICN", "FRA", "AMS", "MAD", "BCN",
    "IST", "DOH", "AUH", "EWR", "IAD", "DFW", "SEA", "DEN", "PHX", "LGA",
    "YYZ", "YVR", "MEX", "GRU", "SCL", "LIM", "BOG", "PTY", "SYD", "MEL",
    "ZRH", "VIE", "MUC", "CPH", "OSL", "ARN", "HEL", "LIS", "DUB", "EDI",
    # Extended coverage — popular BBC destinations
    "MXP", "LIN", "BKK", "DEL", "BOM", "CAI", "JNB", "EZE", "GIG",
    "KUL", "CGK", "MNL", "TPE", "KIX", "PEK", "PVG", "CAN",
    "NBO", "LOS", "ACC", "CMN", "ATH", "WAW", "PRG", "BUD", "OTP",
    "BRU", "NCE", "LYO", "MAN", "YUL", "YYC", "HNL",
    "LAS", "MCO", "IAH", "PHL", "CLT", "PDX", "SAN", "TPA", "MSP",
    "DTW", "SLC", "MSY", "BNA", "AUS", "RDU", "PIT", "CLE", "CMH",
    "IND", "STL", "MKE", "MCI", "CVG", "RUH",
    "KIV", "TAS", "BEG", "KBP", "TBS", "GYD", "TLL", "RIX", "VNO",
    "SOF", "ZAG", "AKL", "CUN", "MAA", "CCU", "BLR", "HYD",
    "GOI", "JED", "MCT", "KWI", "AMM", "ADD", "DAR", "KGL",
    # The cities added to CITY_TO_CODE on 28 Nov 2026. Not the codes that are also words or currencies a
    # client may type in capitals: DAY, DAD, SAT, PER, FAT, LIT, NAP, AMA, SAL, CTA, AMD, CPT, MEM, OAK,
    # BUF, ALB, RIC, TIA, OMA, MYR, and HER (Heraklion, 29 Nov: "send it to her"): their city names still read.
    "BWI", "JAX", "SMF", "YEG", "TYS", "FLL", "YOW", "PNS", "RSW", "OKC", "ABQ", "SDF", "RNO", "TUS",
    "GEG", "DSM", "ORF", "GRR", "ANC", "ITO", "GUA", "BZE", "PUJ",
    "BER", "VCE", "FLR", "OPO", "AGP", "SVQ", "GVA", "KRK", "TGD", "KEF", "SOU", "JTR", "JMK",
    "TLV", "BEY", "RAK", "DLA", "NSI", "MRU", "SEZ",
    "LHE", "KHI", "ISB", "DAC", "COK", "CJB", "ATQ", "CMB", "KTM", "MLE",
    "SGN", "HAN", "CEB", "DVO", "DPS", "HKT", "CNX", "BNE", "ADL",
}
AIRPORT_RE = re.compile(r'\b([A-Z]{3})\b')

CITY_TO_CODE = {
    # North America
    "new york": "JFK", "nyc": "JFK", "manhattan": "JFK",
    "los angeles": "LAX", "la": "LAX",
    "san francisco": "SFO", "sf": "SFO",
    "chicago": "ORD", "miami": "MIA", "boston": "BOS",
    "atlanta": "ATL", "seattle": "SEA", "denver": "DEN",
    "dallas": "DFW", "houston": "IAH",
    "washington": "IAD", "dc": "IAD",
    "philadelphia": "PHL", "charlotte": "CLT", "phoenix": "PHX",
    "portland": "PDX", "san diego": "SAN", "tampa": "TPA",
    "minneapolis": "MSP", "detroit": "DTW", "salt lake city": "SLC",
    "new orleans": "MSY", "nashville": "BNA", "austin": "AUS",
    "raleigh": "RDU", "pittsburgh": "PIT", "cleveland": "CLE",
    "columbus": "CMH", "indianapolis": "IND",
    "st louis": "STL", "saint louis": "STL",
    "milwaukee": "MKE", "kansas city": "MCI", "cincinnati": "CVG",
    "las vegas": "LAS", "orlando": "MCO", "honolulu": "HNL",
    "toronto": "YYZ", "vancouver": "YVR", "montreal": "YUL", "calgary": "YYC",
    "mexico city": "MEX",
    # Europe
    "london": "LHR", "paris": "CDG", "rome": "FCO", "roma": "FCO",
    "milan": "MXP", "milano": "MXP",
    "frankfurt": "FRA", "amsterdam": "AMS",
    "madrid": "MAD", "barcelona": "BCN", "istanbul": "IST",
    "zurich": "ZRH", "vienna": "VIE", "munich": "MUC",
    "dublin": "DUB", "lisbon": "LIS", "copenhagen": "CPH",
    "athens": "ATH", "warsaw": "WAW", "prague": "PRG",
    "budapest": "BUD", "bucharest": "OTP",
    "helsinki": "HEL", "oslo": "OSL", "stockholm": "ARN",
    "brussels": "BRU", "nice": "NCE", "lyon": "LYO",
    "edinburgh": "EDI", "manchester": "MAN",
    # Middle East
    "dubai": "DXB", "doha": "DOH", "abu dhabi": "AUH", "riyadh": "RUH",
    # Asia Pacific
    "singapore": "SIN", "hong kong": "HKG",
    "tokyo": "NRT", "osaka": "KIX",
    "seoul": "ICN", "beijing": "PEK", "shanghai": "PVG",
    "guangzhou": "CAN", "taipei": "TPE",
    "bangkok": "BKK", "kuala lumpur": "KUL", "jakarta": "CGK",
    "manila": "MNL", "delhi": "DEL", "new delhi": "DEL", "mumbai": "BOM",
    "sydney": "SYD", "melbourne": "MEL",
    # South America
    "sao paulo": "GRU", "rio de janeiro": "GIG", "rio": "GIG",
    "buenos aires": "EZE", "lima": "LIM", "bogota": "BOG",
    # Africa
    "cairo": "CAI", "johannesburg": "JNB", "nairobi": "NBO",
    "lagos": "LOS", "accra": "ACC", "casablanca": "CMN",
    # Abbreviations, typos, and missing cities
    "mil": "MXP", "malpensa": "MXP",
    "chisinau": "KIV", "kishinev": "KIV",
    "istambul": "IST",
    "tashkent": "TAS",
    "belgrade": "BEG", "beograd": "BEG",
    "kyiv": "KBP", "kiev": "KBP",
    "tbilisi": "TBS",
    "baku": "GYD",
    "tallinn": "TLL",
    "riga": "RIX",
    "vilnius": "VNO",
    "sofia": "SOF",
    "zagreb": "ZAG",
    "bucuresti": "OTP",
    "auckland": "AKL",
    "cancun": "CUN",
    "chennai": "MAA", "madras": "MAA",
    "kolkata": "CCU", "calcutta": "CCU",
    "bangalore": "BLR", "bengaluru": "BLR",
    "hyderabad": "HYD",
    "goa": "GOI",
    "jeddah": "JED",
    "muscat": "MCT",
    "kuwait": "KWI",
    "amman": "AMM",
    "addis ababa": "ADD", "addis": "ADD",
    "dar es salaam": "DAR",
    "kigali": "KGL",
    # 28 Nov 2026: the airports the leads of the last 120 days held three times or more that no name here
    # gave ("Newark to Saigon" read no route), and the island and beach destinations clients ask for. A name
    # that is also a common word or another place is left to the AI's reading: male, split, sal, clark,
    # birmingham, santiago, san jose, santa cruz, kingston, victoria, columbia, ontario, panama, sicily.
    # North America
    "newark": "EWR", "baltimore": "BWI", "jacksonville": "JAX", "sacramento": "SMF", "omaha": "OMA",
    "edmonton": "YEG", "memphis": "MEM", "knoxville": "TYS", "fort lauderdale": "FLL", "ft lauderdale": "FLL",
    "ottawa": "YOW", "pensacola": "PNS", "fort myers": "RSW", "ft myers": "RSW", "oklahoma city": "OKC",
    "myrtle beach": "MYR", "albuquerque": "ABQ", "fresno": "FAT", "little rock": "LIT", "louisville": "SDF",
    "reno": "RNO", "tucson": "TUS", "san antonio": "SAT", "spokane": "GEG", "des moines": "DSM",
    "oakland": "OAK", "buffalo": "BUF", "albany": "ALB", "richmond": "RIC", "norfolk": "ORF",
    "dayton": "DAY", "amarillo": "AMA", "grand rapids": "GRR", "anchorage": "ANC", "hilo": "ITO",
    # Central America and the Caribbean
    "san salvador": "SAL", "el salvador": "SAL", "guatemala city": "GUA", "guatemala": "GUA",
    "belize": "BZE", "belize city": "BZE", "punta cana": "PUJ",
    # Europe
    "berlin": "BER", "venice": "VCE", "venezia": "VCE", "florence": "FLR", "firenze": "FLR",
    "naples": "NAP", "napoli": "NAP", "catania": "CTA", "porto": "OPO", "oporto": "OPO",
    "porto alegre": "POA", "malaga": "AGP",
    "seville": "SVQ", "sevilla": "SVQ", "geneva": "GVA", "geneve": "GVA", "krakow": "KRK", "cracow": "KRK",
    "tirana": "TIA", "podgorica": "TGD", "reykjavik": "KEF", "southampton": "SOU",
    "santorini": "JTR", "mykonos": "JMK",
    # Crete's main airport (#3932, 29 Nov 2026: only the AI's reading knew it).
    "heraklion": "HER", "iraklion": "HER",
    # Middle East and Africa
    "tel aviv": "TLV", "beirut": "BEY", "marrakech": "RAK", "marrakesh": "RAK", "cape town": "CPT",
    "douala": "DLA", "yaounde": "NSI", "mauritius": "MRU", "seychelles": "SEZ", "the seychelles": "SEZ",
    # South Asia
    "ahmedabad": "AMD", "lahore": "LHE", "karachi": "KHI", "islamabad": "ISB", "dhaka": "DAC",
    "kochi": "COK", "cochin": "COK", "coimbatore": "CJB", "amritsar": "ATQ", "colombo": "CMB",
    "kathmandu": "KTM", "maldives": "MLE", "the maldives": "MLE",
    # Southeast Asia and Australia
    "ho chi minh city": "SGN", "ho chi minh": "SGN", "saigon": "SGN", "hanoi": "HAN",
    "da nang": "DAD", "danang": "DAD", "cebu": "CEB", "davao": "DVO", "bali": "DPS", "denpasar": "DPS",
    "phuket": "HKT", "chiang mai": "CNX", "brisbane": "BNE", "perth": "PER", "adelaide": "ADL",
}

NAME_PATTERNS = [
    re.compile(r"(?:my name is|I'm|I am|this is|call me)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)", re.I),
]

# "Going by myself. Ticket for me only." — 18 Aug 2026, said AFTER a summary
# showed 7 passengers, and matched nothing: `just me` was the only solo phrase
# we knew. The client repeated himself three times and the lead still went to a
# consultant saying seven people were flying.
#
# Intent without a number is still a number: every one of these means one.
# (Bare "solo" already has SOLO_RE further down — left exactly as it was.)
SOLO_PAX_RE = re.compile(
    r"\b(?:"
    r"by\s+myself|just\s+me|only\s+me|me\s+only|myself\s+only|just\s+for\s+me|"
    r"ticket\s+for\s+me\s+only|(?:travell?ing|flying|going)\s+alone"
    r")\b",
    re.I,
)
# …unless the same breath adds someone. "just me and 3 friends" is four people,
# and reading that as one would be the same bug pointing the other way.
SOLO_VETO_RE = re.compile(
    r"\b(?:and|plus|with)\s+"
    r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|a|an|my|his|her|their|the)\b"
    r"|\b\d+\s*(?:friends?|others?|colleagues?|family|kids?|children|people|persons?)\b",
    re.I,
)

PAX_RE = re.compile(r'(\d+)\s*(?:passengers?|people|persons?|travelers?|pax|of us|adults?)', re.I)
# Word-number passengers: "one" as a short answer, "two travelers", …
# Conv #1244: the client confirmed "one" and passengers stayed NULL.
WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9,
}
PAX_WORD_RE = re.compile(
    r'\b(one|two|three|four|five|six|seven|eight|nine)\s*'
    r'(?:travell?ers?|passengers?|persons?|people|pax)?\b', re.I
)
# PR-0 (PAX_REGEX_V2): the phrasings the 3 Nov reading found lost. "2 seniors"
# and "3 tickets" carry the count with a unit the old list did not know; "my
# husband and I" carries it with no number at all. Old patterns stay as they
# are; the v2 ones are chosen per call. On by default since 23 Nov 2026: of the
# month's chats whose client said how many travel and the lead kept none, most
# were these phrasings or "passanger", "one adult and a child", "only one (me)".
# PAX_REGEX_V2=false brings back exactly the old reading.
_PAX_UNITS_V2 = r'pass[ae]ngers?|people|persons?|travell?ers?|pax|of us|adults?|seniors?|elderly|tickets?|seats?'
# The cabin said between the count and its unit: "six business class tickets", "2 first-class seats", "two premium
# economy tickets". #3923 (29 Nov 2026) asked for six seats so and the lead kept no count; 9 client messages in 90
# days were written so.
_CABIN_BEFORE_UNIT_V2 = r'(?:(?:business|first|premium(?:[\s-]+economy)?|economy)(?:[\s-]+class)?\s+)?'
PAX_RE_V2 = re.compile(r'(\d+)\s*' + _CABIN_BEFORE_UNIT_V2 + r'(?:' + _PAX_UNITS_V2 + r')\b', re.I)
PAX_WORD_RE_V2 = re.compile(
    r'\b(one|two|three|four|five|six|seven|eight|nine)\s*(?:' + _CABIN_BEFORE_UNIT_V2 +
    r'(?:travell?ers?|pass[ae]ngers?|persons?|people|pax|adults?|seniors?|elderly|tickets?|seats?))?\b', re.I
)
_PAX_WORD_UNIT_V2 = re.compile(
    r'travell?er|pass[ae]nger|person|people|pax|adult|senior|elderly|ticket|seat', re.I
)
# "Only one (me)", "just 1 - me", "one (myself)": one traveller, said with the count and "me".
# Never "only one stop", "just one more question": "me" or "myself" must follow the count.
SOLO_ONE_ME_RE = re.compile(
    r"\b(?:(?:only|just)\s+(?:one|1)\b\s*[(\[,:\-–]?\s*|(?:one|1)\s*[(\[]\s*)(?:me|myself)\b",
    re.I,
)
# A minor counted in words after the adults: "one adult and a child", "2 adults with one baby".
# Only after "and"/"with"/"plus", and never a child seat, fare or discount.
_WORD_COUNT = {"a": 1, "an": 1, **WORD_NUMBERS}
_NOT_A_MINOR = r"(?!\s*(?:seats?|fares?|discounts?|prices?|tickets?|polic(?:y|ies)|meals?|menus?|rates?)\b)"
CHILD_WORD_RE = re.compile(
    r"(?:\b(?:and|with|plus)\s+|\+\s*)(a|an|one|two|three|four|five|six)\s+(?:child(?:ren)?|kids?|minors?)\b"
    + _NOT_A_MINOR,
    re.I,
)
INFANT_WORD_RE = re.compile(
    r"(?:\b(?:and|with|plus)\s+|\+\s*)(a|an|one|two|three)\s+(?:lap\s+)?(?:infants?|bab(?:y|ies))\b"
    + _NOT_A_MINOR,
    re.I,
)
# "my wife and I", "our son and me": two people, no digit anywhere. Not vetoed
# by SOLO_VETO_RE — children are added by CHILD_RE below, as for "me and my".
MY_X_AND_I_RE = re.compile(
    r"\b(?:my|our)\s+(?:wife|husband|partner|spouse|mom|mother|dad|father|son|daughter|"
    r"friend|colleague|boss|sister|brother|fianc[eé]e?|girlfriend|boyfriend)\s+and\s+(?:I|me)\b",
    re.I,
)
# "me and my 9-year-old", "me and my son": the one companion "me and my"
# counts may be the minor the age names, not an extra traveller.
ME_AND_MY_MINOR_RE = re.compile(
    r"\bme and my\s+(?:"
    r"\d{1,2}[\s-]?(?:years?|yrs?)[\s-]?old"
    r"|(?:little\s+|baby\s+)?(?:kid|child|baby|toddler|infant)"
    # a son or daughter is a minor only when the age follows: "my son, 9"
    r"|(?:son|daughter|boy|girl|grandson|granddaughter|nephew|niece)[\s,(]+"
    r"(?:(?:who\s+is|who's|he's|she's|he\s+is|she\s+is|aged?)\s+)?\d{1,2}\b(?!\s*(?:pm|am|h|:))"
    r")\b",
    re.I,
)
# "a 9-year-old", "my 15 year old": the age, not the count, names a minor.
AGE_RE = re.compile(r'\b(\d{1,2})[\s-]?(?:years?|yrs?)[\s-]?old\b', re.I)
# The same with the word that makes it a person: "and a 1-year-old", "and her 5 year old" is one more minor
# beside a kind already counted ("2 kids and a 1-year-old"), where "he is 1 year old" or "2 kids (5 and 1 years
# old)" only describes one already counted.
_PERSON_AGE = r'\b(?:a|an|one|my|our|his|her|their)\s+(\d{1,2})[\s-]?(?:years?|yrs?)[\s-]?old\b'
ADDED_AGE_RE = re.compile(_PERSON_AGE, re.I)
# Ages set off right after the kids counted name those kids, a baby among them: "2 kids, a 5-year-old and a
# 1-year-old" is two kids, not two kids and a baby. A baby's age joined by "and"/"plus" is one more.
KIDS_NAMED_RE = re.compile(r'\s*(?P<sep>[,:(\[]|--?|[–—])\s*(?P<age>' + _PERSON_AGE + ')', re.I)
# The run of such ages after a comma, colon or dash: "a 5-year-old and a 1-year-old". Inside brackets the
# closing bracket ends them (_kids_named_span).
_PERSON_AGE_ANY = r'\b(?:a|an|one|my|our|his|her|their)\s+\d{1,2}[\s-]?(?:years?|yrs?)[\s-]?old\b'
KIDS_NAMED_RUN_RE = re.compile(_PERSON_AGE_ANY + r'(?:\s*(?:,|&|\band\b)\s*' + _PERSON_AGE_ANY + r')*', re.I)


def _kids_named_span(text: str, named: re.Match) -> tuple[int, int]:
    """Where the ages that name the kids counted stand (KIDS_NAMED_RE matched right after the count): up to the
    closing bracket, or the run of ages after a comma, colon or dash. An age after that span is one more minor:
    "2 kids (a 5-year-old and a 7-year-old) plus a 1-year-old" is two kids and an infant (CodeRabbit #279, round 4)."""
    closer = {"(": ")", "[": "]"}.get(named.group("sep"))
    if closer:
        end = text.find(closer, named.end())
        return named.start(), (end + 1 if end >= 0 else len(text))
    run = KIDS_NAMED_RUN_RE.match(text, named.start("age"))
    return named.start(), (run.end() if run else named.end())
# "we are a family of four" — FAMILY_RE only knew digits.
FAMILY_WORD_RE = re.compile(
    r'\b(?:family|group|party)\s+of\s+(one|two|three|four|five|six|seven|eight|nine)\b', re.I
)
# A whole answer that is just "myself" / "just me" — never "I'll book it myself".
SOLO_SHORT_RE = re.compile(r'\s*(?:just\s+|only\s+)?(?:myself|me)\s*[.!]*\s*', re.I)
# Leading digit followed by punctuation (catches "2. Both over 65", "3, all adults")
# Hyphen excluded when followed by digit (avoids "2-3 options" false positive).
PAX_LEADING_RE = re.compile(r'^\s*(\d{1,2})\s*(?:[.,;:!)\]]|\-(?!\d))', re.I)
CHILD_RE = re.compile(r'(\d+)\s*(?:child(?:ren)?|kids?|minors?)', re.I)
INFANT_RE = re.compile(r'(\d+)\s*(?:infants?|babies|baby)', re.I)
FAMILY_RE = re.compile(r'\bfamily\s+of\s+(\d+)\b', re.I)
GROUP_RE = re.compile(r'\b(?:group|party)\s+of\s+(\d+)\b', re.I)
COUPLE_RE = re.compile(r'\b(?:a\s+)?couple\b', re.I)
SOLO_RE = re.compile(r'\bsolo(?:\s+traveler)?\b', re.I)

CABIN_KEYWORDS = {
    "business", "business class", "first", "first class", "economy", "coach",
    "biz", "biz class", "j class", "premium economy", "premium",
}
CABIN_RE = re.compile(
    r'\b(business\s*class|first\s*class|biz\s*class|j\s*class|premium\s*economy|'
    r'business|first|economy|coach|biz|premium)\b',
    re.I,
)
CABIN_MAP = {
    "business": "business", "business class": "business",
    "biz": "business", "biz class": "business",
    "j class": "business",
    "first": "first", "first class": "first",
    "economy": "economy", "coach": "economy",
    "premium economy": "premium_economy", "premium": "premium_economy",
}
# The cabin's name for the agent, where a signal carries it (a cabin the client would also take).
CABIN_NAMES = {"business": "Business", "first": "First", "economy": "Economy", "premium_economy": "Premium Economy"}

# What the client meant by a cabin's word, not only that the word is there (plan for the lead's cabin, 29 Nov 2026).
# A word read alone set the cabin: "the first week of March" asked for first class, "it's a business trip" for
# business, "not premium economy, business please" for premium economy, and "What does Premium Economy mean?" too.
#
# "first" alone is the cabin only where a cabin is meant: the whole answer ("First", "first please"), beside another
# cabin ("business or first"), after a word that flies or books it ("fly first", "in first", "upgrade to first"), or
# before a word of the cabin ("first cabin", "first seats"). Otherwise it is an ordinal: the first week, time, leg.
_FIRST_AFTER_RE = re.compile(
    r"(?:\b(?:fly|flying|flown|in|book|booking|want|wants|prefer|upgrade\s+to|upgrading\s+to|go\s+with|try|"
    r"price\s+for|prices\s+for|fare\s+for|fares\s+for|quote\s+for|seats?\s+in)\s+)$",
    re.I,
)
# "first-class" too: the hyphen keeps CABIN_RE's "first class" from matching it whole (CodeRabbit #298).
_FIRST_BEFORE_RE = re.compile(r"^\s*(?:-\s*)?(?:class|cabin|seats?|tickets?|fares?|suites?|flights?)\b", re.I)
# ...and an ordinal whatever stands before it, when what it counts follows: "we prefer first week of June", "I want
# first thing in the morning", "book the first available", "first of July" (CodeRabbit #301). "We prefer first" is
# still the cabin.
_FIRST_ORDINAL_RE = re.compile(
    r"^\s+(?:weeks?|weekends?|days?|nights?|mornings?|times?|half|part|leg|stop|thing|choice|option|available|one"
    r"|of|two|three|few|couple|dates?|slot|departure|segment)\b",
    re.I,
)
# "business" alone is the purpose, not the cabin, before the trip's word or after "on" ("on business"), or after
# travelling "for business".
_BUSINESS_PURPOSE_BEFORE_RE = re.compile(
    r"^\s*(?:trips?|travel|travell?ers?|travell?ing|meetings?|purposes?|reasons?|partners?|conference|events?|"
    r"lunch|dinner|visits?|cards?|hours|days?|accounts?|owners?|e-?mails?|address|names?|numbers?)\b",
    re.I,
)
_BUSINESS_PURPOSE_AFTER_RE = re.compile(
    r"(?:\bon\s+|\b(?:travel|travels|travell?ing|fly|flies|flying|going|here|there|trip)\s+for\s+)$", re.I
)
# A cabin said not to be wanted: "not premium economy", "instead of first", "rather than economy". Not a cabin
# that is not available: "if business is not available premium economy is fine" names its fallback (CodeRabbit
# #298), with or without the comma.
_CABIN_NEGATED_RE = re.compile(
    r"\b(?:not|no|never|don'?t\s+want|do\s+not\s+want|instead\s+of|rather\s+than|except|without)\s+"
    r"(?!available\b)(?:\w+\s+)?$",
    re.I,
)
# Between two cabins, the words that make the second one the client's fallback: "business if the price is good,
# otherwise premium economy", "business or premium economy", "if business is too expensive, premium economy".
_CABIN_FALLBACK_RE = re.compile(
    r"\b(?:otherwise|else|if\s+not|or|failing\s+that|alternatively|as\s+a\s+(?:backup|fallback)|backup|"
    r"second\s+choice|plan\s+b|too\s+expensive|too\s+much|not\s+available|unavailable|sold\s+out)\b",
    re.I,
)
# A question about a cabin chooses none: "What does Premium Economy mean?", "What's the difference between business
# and first?", "Is business worth it?". A question that asks for one still does ("Can we do premium economy
# instead?"), and so does one about its price ("How much is premium economy?"): that is a cabin the client wants
# priced.
_CABIN_REQUEST_RE = re.compile(
    r"\b(?:want|wants|need|needs|would\s+like|like\s+to|'d\s+like|prefer|book|get\s+(?:me|us)|can\s+(?:we|i|you)|"
    r"could\s+(?:we|i|you)|please|pls|switch|change|instead|rather|go\s+(?:with|for)|let'?s|upgrade|downgrade)\b",
    re.I,
)
# "Can you explain premium economy?": the request's own words ("can you") ask for an explanation, never for the
# cabin (CodeRabbit #298). Taken out before the request's words are looked for.
_CABIN_EXPLAIN_ASK_RE = re.compile(
    r"\b(?:can|could|would|will)\s+(?:you|u)\s+(?:please\s+)?"
    r"(?:explain|describe|tell\s+(?:me|us)\s+(?:more\s+)?about)\b",
    re.I,
)
_CABIN_COMPARED_RE = re.compile(r"\b(?:differen(?:ce|t)|differ|compare[ds]?|comparison|vs\.?|versus|better)\b", re.I)
_CABIN_PRICED_RE = re.compile(r"\b(?:how\s+much|price[sd]?|pricing|costs?|fares?|quote)\b", re.I)
# "describe" and "tell us about" too: _CABIN_EXPLAIN_ASK_RE takes them out of the request's words, so the question
# is recognized here as well ("Can you describe premium economy?", CodeRabbit #298, the second look).
_CABIN_ASKED_ABOUT_RE = re.compile(
    r"\b(?:what(?:'s|\s+is|\s+are|\s+does|\s+do)|whats|mean|means|meaning|explain|describe|"
    r"tell\s+(?:me|us)\s+(?:more\s+)?about|worth|include[sd]?|come[s]?\s+with|get\s+in)\b",
    re.I,
)
# The "please" that closes a question asking for an explanation is its courtesy, not a request for the cabin:
# "Could you describe premium economy, please?". Taken out only after an explanation asked for.
_COURTESY_PLEASE_RE = re.compile(r"[,\s]*\b(?:please|pls)\s*\?\s*$", re.I)


def asks_what_a_cabin_is(text: str) -> bool:
    """The message asks about a cabin rather than choosing one ("What does Premium Economy mean?")."""
    t = (text or "").strip()
    rest = _CABIN_EXPLAIN_ASK_RE.sub(" ", t)
    if rest != t:
        rest = _COURTESY_PLEASE_RE.sub("?", rest)
    if not t.endswith("?") or not CABIN_RE.search(t) or _CABIN_REQUEST_RE.search(rest):
        return False
    if _CABIN_COMPARED_RE.search(t):
        return True
    if _CABIN_PRICED_RE.search(t):
        return False
    return bool(_CABIN_ASKED_ABOUT_RE.search(t))


def _only_the_cabin(text: str, m: re.Match) -> bool:
    """The message is the cabin alone, give or take punctuation and a please or thanks: "First", "first please"."""
    rest = (text[:m.start()] + " " + text[m.end():]).lower()
    rest = re.sub(r"\b(?:please|pls|thanks|thank\s+you|thx|class|cabin|ok|okay|yes|yeah)\b", " ", rest)
    return not re.search(r"[^\W\d_]", rest)


def _cabin_means_the_cabin(text: str, m: re.Match, others: list) -> bool:
    """Whether this cabin word, where it stands, names the cabin the client means."""
    word = re.sub(r"\s+", " ", m.group(1).lower())
    before, after = text[:m.start()], text[m.end():]
    if _CABIN_NEGATED_RE.search(before[-40:]):
        return False
    if word == "first":
        if _FIRST_ORDINAL_RE.match(after):
            return False
        if _only_the_cabin(text, m) or _FIRST_AFTER_RE.search(before[-30:]) or _FIRST_BEFORE_RE.match(after):
            return True
        # Beside another cabin, with only "or", "and", "vs" or a comma between them: "business or first".
        return any(
            re.fullmatch(r"\s*(?:(?:,|/|or|and|vs\.?|versus|&)\s*)?", text[o.end():m.start()] if o.end() <= m.start()
                         else text[m.end():o.start()], re.I)
            for o in others if o is not m
        )
    if word == "business":
        return not (_BUSINESS_PURPOSE_BEFORE_RE.match(after) or _BUSINESS_PURPOSE_AFTER_RE.search(before[-30:]))
    return True


def read_cabin(text: str) -> tuple[Optional[str], Optional[str]]:
    """The cabin the client asks for in this message, and one they would also take, each None when not said.

    The first cabin the client means is the one asked for; a later one after a fallback's word ("otherwise",
    "or", "if not", "too expensive") is the one they would also take. "Business if the price is good, otherwise
    Premium Economy" asks for business and would take premium economy. A question about a cabin asks for none, and
    so does a cabin to price only to compare ("Can you also quote economy?", read_cabins).
    A phone types ’ (U+2019): "I don’t want business" refuses it as "don't" does (CodeRabbit #301)."""
    reading = read_cabins(text)
    return reading.cabin, reading.also


# ── A price to compare, and cabins by traveller or by leg (BCT, 16 Nov 2026) ──
# "Can you also quote economy for the same trip?" and #3603's "How much would an ordinary ticket cost also? same
# travel date and place" ask for a price to compare, not for another cabin: the lead keeps the cabin asked for, and
# the agent reads the one to compare beside it ("Compare with: Economy", lead_service). "1 business and 2 economy"
# and "economy is fine on the domestic leg, business on the long haul" ask for cabins by traveller or by leg: the
# lead takes the highest of them, the one the offer is built on, and the agent reads the client's own words
# ("Cabins: 1 business and 2 economy"). Before, the first set the lead's cabin to Economy, the second kept Business
# alone, the third Economy alone.

@dataclass(frozen=True)
class CabinReading:
    """What a message says of the cabins: the one asked for, one the client would also take, the ones to price
    beside it to compare (keys, in the order said), and the client's words for cabins by traveller or by leg."""
    cabin: Optional[str] = None
    also: Optional[str] = None
    compare: tuple[str, ...] = ()
    mix: Optional[str] = None


# The order the offer is built on: the highest cabin of a mix is the lead's.
_CABIN_RANK = {"economy": 0, "premium_economy": 1, "business": 2, "first": 3}
# "vs." ends no sentence (the same length, so every place in the text stays where it was).
_VS_DOT_RE = re.compile(r"\bvs\.", re.I)
_SENTENCE_CUT_RE = re.compile(r"[.!?\n]+")
# "as well as" cuts as "and" does: "business as well as first class tickets for 2 adults" is two cabins asked side by
# side, not one clause whose travellers each cabin would share (CodeRabbit #302).
_CLAUSE_CUT_RE = re.compile(r"[,;:&/+]|\b(?:and|but|or|while|whereas|plus|then|as\s+well\s+as)\b", re.I)
_PRICE_ASK_RE = re.compile(
    r"\b(?:how\s+much|prices?|priced|pricing|costs?|costing|fares?|quotes?|quoted|quoting|rates?|estimates?)\b", re.I
)
# Said in so many words, the whole sentence compares: "How much more is business than economy?", "business vs
# economy", "compare business and first". "The difference between business and first" asks what they are
# (asks_what_a_cabin_is), not their prices.
_COMPARE_SAID_RE = re.compile(
    r"\b(?:compare[ds]?|comparing|comparison|vs|versus|side\s+by\s+side|(?:price|cost|fare)\s+difference|"
    r"difference\s+in\s+(?:the\s+)?(?:price|cost|fare)s?|how\s+much\s+(?:more|less|cheaper)|"
    r"(?:more|less)\s+expensive\s+than|cheaper\s+than)(?!\w)",
    re.I,
)
# Beside a price asked for in the sentence, "also" and "same dates" compare their clause ("2 of us in business, also
# quote economy" asks for business and compares economy).
_SAME_TRIP_RE = re.compile(
    r"\bsame\s+(?:trip|route|dates?|days?|flights?|travel|itinerary|journey|place|airports?|times?)\b", re.I
)
# "as well" is "also"; "as well as" joins, as "and" does.
_ALSO_RE = re.compile(r"\b(?:also|too|as\s+well(?!\s+as\b)|in\s+addition|additionally)\b", re.I)
# "an ordinary ticket" priced to compare is Economy (#3603); anywhere else it names no cabin.
_PLAIN_TICKET_RE = re.compile(
    r"\b(?:ordinary|regular|normal|standard|basic)\s+(?:tickets?|fares?|seats?|class|cabin)\b", re.I
)
# Two cabins side by side in a sentence that asks for prices or tickets, with only "and" between them, are both to
# quote: "Can you quote business and premium economy?" asks for business and compares premium economy.
# One way to read a space run (#301, test_patterns_one_pass): each run of spaces belongs to one part only.
_CABINS_JOINED_RE = re.compile(r"\s*(?:class\b\s*)?(?:,\s*)?(?:and|&|\+|plus|/|as\s+well\s+as)\s*(?:the\s+)?", re.I)
_TICKETS_ASKED_RE = re.compile(r"\b(?:tickets?|seats?|options?|both)\b", re.I)
# A cabin said with its travellers or its leg, in its clause: a count or a day ("1 business", "2 adults in
# business", "on May 5"), who ("for me", "the kids in economy", "I fly business"), or the leg ("on the domestic
# leg", "on the long haul", "outbound").
_MIX_COUNT_RE = re.compile(
    r"\b(?:\d{1,2}(?:st|nd|rd|th)?|one|two|three|four|five|six|seven|eight|nine)\b(?!\s*(?:am|pm|:\d|%))", re.I
)
_MIX_WHO_RE = re.compile(
    r"\bfor\s+(?:me|myself|us|him|her|them|the\s+(?:kids?|child(?:ren)?|adults?|family|others|rest|parents)|"
    r"(?:my|our|his|her|their)\s+(?!(?:trip|flight|flights|travel|dates?|return|holiday|vacation|journey|budget)\b)"
    r"[^\W\d_]+)\b|"
    r"\b(?:kids?|child(?:ren)?|sons?|daughters?|wife|husband|partner|spouse|mom|mum|mother|dad|father|parents|"
    r"boss|adults?|teens?|teenagers?|baby|infants?|grand(?:ma|pa|mother|father|parents)|friends?|colleagues?)\b|"
    r"\b(?:I|we|he|she|they)(?:'ll|'d|\s+will|\s+would|\s+can|\s+could)?\s+"
    r"(?:fly|flies|go|goes|sit|sits|take|takes|travel|travels|want|wants|need|needs|prefer|prefers)\b",
    re.I,
)
_MIX_LEG_RE = re.compile(
    r"\b(?:legs?|segments?|sectors?|outbound|inbound|return(?:ing)?|way\s+(?:back|there|out|home)|"
    r"(?:coming|flying)\s+back|domestic|international|long[\s-]?haul|short[\s-]?haul|connect(?:ion|ing)|"
    r"transatlantic|transpacific|overnight|red[\s-]?eye|(?:long|short|main|last)\s+(?:flight|one|part|hop)s?)\b",
    re.I,
)


def _key_of(m: re.Match) -> str:
    return CABIN_MAP.get(re.sub(r"\s+", " ", m.group(1).lower()), "business")


def _pieces(text: str, start: int, end: int, cut: re.Pattern) -> list[tuple[int, int]]:
    """The pieces of text[start:end] between the cuts, the empty ones left out."""
    pieces, at = [], start
    for c in cut.finditer(text, start, end):
        pieces.append((at, c.start()))
        at = c.end()
    pieces.append((at, end))
    return [(a, b) for a, b in pieces if text[a:b].strip()]


def _cabins_by_who_or_leg(text: str, meant: list, clauses: list) -> Optional[tuple[list, str]]:
    """Two cabins or more, each said with its travellers or its leg in its own clause, and no fallback's word
    between them: the matches, and the client's words from the first such clause to the last."""
    said: list[tuple[re.Match, tuple[int, int]]] = []
    for m in meant:
        clause = next(((a, b) for a, b in clauses if a <= m.start() < b), None)
        if clause and any(p.search(text, clause[0], clause[1]) for p in (_MIX_COUNT_RE, _MIX_WHO_RE, _MIX_LEG_RE)):
            said.append((m, clause))
    if len({_key_of(m) for m, _ in said}) < 2:
        return None
    if _CABIN_FALLBACK_RE.search(text[said[0][0].end():said[-1][0].start()]):
        return None
    words = re.sub(r"\s+", " ", text[said[0][1][0]:said[-1][1][1]]).strip(" ,;:-")
    return [m for m, _ in said], words[:160]


def read_cabins(text: str) -> CabinReading:
    """The cabins a message speaks of (CabinReading). A cabin priced to compare ("Can you also quote economy for the
    same trip?", "How much would economy cost compared to business?") is none the client asks for; cabins by
    traveller or by leg ("1 business and 2 economy") give the lead the highest of them; a question about a cabin
    asks for none; the rest reads as read_cabin always did."""
    text = _VS_DOT_RE.sub("vs ", (text or "").replace("’", "'").replace("‘", "'"))
    found = list(CABIN_RE.finditer(text))
    meant = [m for m in found if _cabin_means_the_cabin(text, m, found)]
    compared: list[re.Match] = []
    compare: list[tuple[int, str]] = []
    clauses: list[tuple[int, int]] = []
    # The second of two cabins joined by "and", in a sentence that asks for prices or tickets and compares nothing:
    # compared beside the first, unless they are cabins by traveller or by leg (read first, below).
    side_by_side: list[re.Match] = []
    for s0, s1 in _pieces(text, 0, len(text), _SENTENCE_CUT_RE):
        own = _pieces(text, s0, s1, _CLAUSE_CUT_RE)
        clauses.extend(own)
        priced = bool(_PRICE_ASK_RE.search(text, s0, s1))
        here = [m for m in meant if s0 <= m.start() < s1]
        if _COMPARE_SAID_RE.search(text, s0, s1):
            scopes = [(s0, s1)]
        elif priced:
            # "also" and "the same dates" compare their own clause: "I want first class, also quote economy for the
            # same dates" asks for First and compares Economy (CodeRabbit #302).
            scopes = [(a, b) for a, b in own if _ALSO_RE.search(text, a, b) or _SAME_TRIP_RE.search(text, a, b)]
        else:
            scopes = []
        inside: list[re.Match] = []
        for a, b in scopes:
            inside.extend(m for m in here if a <= m.start() < b)
            # "an ordinary ticket" priced to compare is Economy, a cabin named beside it or not ("How much would an
            # ordinary ticket cost compared to business?"), unless it is turned down ("not an ordinary ticket"),
            # as a cabin is (CodeRabbit #302). The same key twice is kept once below.
            plain = _PLAIN_TICKET_RE.search(text, a, b)
            if plain and not _CABIN_NEGATED_RE.search(text[max(0, plain.start() - 40):plain.start()]):
                compare.append((plain.start(), "economy"))
        # Two cabins side by side with only "and" between them go together: both compared when one is ("economy and
        # business quotes for the same dates").
        joined = [(before, m) for before, m in zip(here, here[1:])
                  if _key_of(m) != _key_of(before) and _CABINS_JOINED_RE.fullmatch(text, before.end(), m.start())]
        if scopes:
            grew = True
            while grew:
                grew = False
                for before, m in joined:
                    if (before in inside) != (m in inside):
                        inside.append(m if before in inside else before)
                        grew = True
        elif priced or _TICKETS_ASKED_RE.search(text, s0, s1):
            side_by_side.extend(m for _, m in joined)
        for m in inside:
            if m not in compared:
                compared.append(m)
                compare.append((m.start(), _key_of(m)))
    if asks_what_a_cabin_is(text):
        return CabinReading(compare=tuple(dict.fromkeys(k for _, k in sorted(compare))))
    rest = [m for m in meant if m not in compared]
    # Cabins by traveller or by leg before the cabins side by side: "Please quote outbound economy and business on
    # the return" is a cabin for each leg, not Business priced beside Economy (CodeRabbit #302).
    mixed = _cabins_by_who_or_leg(text, rest, clauses)
    keys = tuple(dict.fromkeys(k for _, k in sorted(compare)))
    if mixed:
        top = max((_key_of(m) for m in mixed[0]), key=lambda k: _CABIN_RANK.get(k, 2))
        return CabinReading(cabin=top, compare=keys, mix=mixed[1])
    for m in side_by_side:
        if m not in compared:
            compared.append(m)
            compare.append((m.start(), _key_of(m)))
    keys = tuple(dict.fromkeys(k for _, k in sorted(compare)))
    rest = [m for m in meant if m not in compared]
    if not rest:
        return CabinReading(compare=keys)
    first = rest[0]
    cabin = _key_of(first)
    for later in rest[1:]:
        other = _key_of(later)
        if other != cabin and _CABIN_FALLBACK_RE.search(text[first.end():later.start()]):
            return CabinReading(cabin=cabin, also=other, compare=keys)
    return CabinReading(cabin=cabin, compare=keys)

ROUTE_RE = re.compile(
    r'(?:(?:from|departing|leaving|flying)\s+)?([\w\s]{2,25}?)\s+(?:to|→|->|–)\s+([\w\s]{2,25}?)(?:\s|$|[,.])',
    re.I,
)
# "flights from Dallas to Dubai" — ROUTE_RE alone captures origin wrong; this disambiguates.
ROUTE_FROM_TO_RE = re.compile(
    r'\bfrom\s+([\w\s]{2,25}?)\s+(?:to|→|->|–)\s+([\w\s]{2,25}?)(?:\s|$|[,.])',
    re.I,
)

# The longest city name in CITY_TO_CODE, in words ("ho chi minh city"), and the words that begin a longer
# name ("los" of "los angeles", "san" of "san francisco", "the" of "the maldives").
_CITY_MAX_WORDS = max(len(name.split()) for name in CITY_TO_CODE)
_CITY_FIRST_WORDS = frozenset(name.split()[0] for name in CITY_TO_CODE if " " in name)
_WORD_RUN_RE = re.compile(r"[^\W\d_]+(?:[ \t]+[^\W\d_]+)*")


def _place_at(text: str, start: int) -> Optional[str]:
    """The code of the place a route names at `start`, just after its "to": the longest city name there,
    else the word itself when it is an airport code. The routes' lazy group stops at the first space, so
    "to Los Angeles" was read "los", the code of Lagos, "to San Francisco" San Diego's, and "to New York"
    nothing. A word that only begins a longer name is no code unless typed in capitals ("to SAN")."""
    run = _WORD_RUN_RE.match(text, start)
    if not run:
        return None
    words = run.group(0).split()
    for n in range(min(len(words), _CITY_MAX_WORDS), 0, -1):
        code = CITY_TO_CODE.get(" ".join(words[:n]).lower())
        if code:
            return code
    first = words[0]
    if first.upper() in AIRPORTS and (first.isupper() or len(words) == 1 or first.lower() not in _CITY_FIRST_WORDS):
        return first.upper()
    return None

# A place said with its role (29 Nov 2026, the answers after the contact): "from Chicago", "flying out of
# Louisville" are the origin; "to Rome", "fly into Heraklion" the destination. Not the start of the way back ("back
# from Venice", "returning from Milan": trip_constraints makes it a note), nor a "from" that is no flight's ("an
# email from Sofia", "a friend from Boston"), nor a "to" said of a person or of the way home ("send it to Florence",
# "back to Louisville"). A place after "not" was turned down ("Dublin, not Barcelona").
_ORIGIN_CUE_RE = re.compile(r"\b(?:from|leaving(?:\s+from)?|departing(?:\s+from)?|out\s+of)\s+$", re.I)
_NOT_ORIGIN_RE = re.compile(
    r"\b(?:back|home|return(?:ing)?|return\s+flight|way\s+back|e-?mail|message|text|call|note|letter|quote|friend|"
    r"friends|someone|somebody|anyone|person|people|hear|heard|got\s+it|recommended)\s+from\s+$",
    re.I,
)
_DEST_CUE_RE = re.compile(r"\b(?:to|into|bound\s+for|arriving\s+(?:in|at)|landing\s+in)\s+$", re.I)
_NOT_DEST_RE = re.compile(
    r"\b(?:back|home|return(?:ing)?|send|sent|e-?mail|mail|text|texted|forward|forwarded|talk|talking|speak|"
    r"speaking|spoke|write|wrote|reply|replied|give|gave|say|said|tell|told|introduce|mention|explain|show|ask|"
    r"asked|call|called|message|it|them|this|that|him|her|married|engaged|related|thanks|thank|welcome|listen|"
    r"belongs?|addressed|nice|kind|used|due|similar|compared|next)\s+to\s+$",
    re.I,
)
_TURNED_DOWN_RE = re.compile(r"\b(?:not|no)\s+(?:from\s+|to\s+|in\s+)?$", re.I)
_TOKEN_RE = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*")
# City names that are also words ("nice", "phoenix", "buffalo"): a place only typed with its capital. Two
# letters ("la", "sf", "dc") only in capitals: "la playa" is no Los Angeles.
_WORD_LIKE_CITIES = frozenset({"nice", "phoenix", "buffalo", "anchorage", "mil"})


def _named_at(text: str, start: int) -> tuple[Optional[str], int]:
    """(the code of the place named at `start`, how many words its name takes): a city of CITY_TO_CODE, or an
    airport code typed in capitals ("ORD"); (None, 1) for anything else. A lower-case code is a word ("add",
    "sea"), and so is a city name that is one ("nice"), unless capitalised."""
    run = _WORD_RUN_RE.match(text, start)
    if not run:
        return None, 1
    words = run.group(0).split()
    for n in range(min(len(words), _CITY_MAX_WORDS), 0, -1):
        name = " ".join(words[:n])
        code = CITY_TO_CODE.get(name.lower())
        if not code:
            continue
        if len(name) <= 2 and not name.isupper():
            return None, 1
        if name.lower() in _WORD_LIKE_CITIES and not name[0].isupper():
            return None, 1
        return code, n
    first = words[0]
    if len(first) == 3 and first.isupper() and first in AIRPORTS:
        return first, 1
    return None, 1


# Space within a line: any white space but a line break, as the airline reading has it (_LINE_BREAK_RE, then
# _HORIZONTAL_SPACE_RE): a no-break, thin or ideographic space between the words of a name keeps them one name.
_LINE_SPACE = r"[^\S\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]"
# An airline's own name is no place: "Singapore Airlines preferred" was read as a trip to Singapore, "Japan Airlines"
# as Japan (#3969). The country alone stays a place ("a trip to Qatar"). Blanked, not cut: what is around keeps its
# place in the text. The words of a name are on one line: "Japan" at the end of a line and "Airlines ..." on the next
# leave Japan a place (CodeRabbit #321), and any space within a line joins them (_LINE_SPACE): "Japan Air Lines" with a
# no-break space lost "Air Lines" alone, and Japan was read as the trip's (CodeRabbit #321).
_AIRLINE_NAMED_RE = re.compile(
    rf"\b(?:[a-z]+{_LINE_SPACE}+)?(?:airways|airlines|air{_LINE_SPACE}+lines)\b"
    rf"|\bair{_LINE_SPACE}+(?:france|canada|india|china|new{_LINE_SPACE}+zealand|europa|serbia|astana|tahiti|mauritius"
    r"|seychelles|malta|arabia|baltic|portugal|algerie|austral)\b"
    rf"|\b(?:cathay{_LINE_SPACE}+pacific|virgin{_LINE_SPACE}+atlantic|aer{_LINE_SPACE}+lingus)\b",
    re.I,
)


def _without_airlines(text: str) -> str:
    """The text with every airline's name blanked: those above, and each name of more than one word the reader knows
    (_AIRLINE_WORDS_RE): "I prefer China Southern" names no trip to China, nor "Virgin Australia" one to Australia,
    while "I want to go to China" does (CodeRabbit #321). The known names go first: blanked by the suffix rule first,
    "China Southern Airlines" lost "Southern Airlines", and "China" was left a place (CodeRabbit #321). They go with
    their suffix (_AIRLINE_WORDS_BLANKED_RE): with the suffix left, the suffix rule read the word before the blank with
    it, and "From Miami China Southern Airlines" lost Miami (CodeRabbit #321)."""
    blank = lambda m: " " * len(m.group(0))  # noqa: E731
    return _AIRLINE_NAMED_RE.sub(blank, _AIRLINE_WORDS_BLANKED_RE.sub(blank, text))


def places_named(text: Optional[str]) -> list[tuple[str, Optional[str]]]:
    """The places a message names, in order, once each, as (airport code, role): "origin" after "from", "out of",
    "leaving"; "destination" after "to", "into", "bound for"; None when the words before it say neither, or say a
    way back or a person. A place after "not" is left out: it was turned down. An airline's name is none.

    The route patterns (extract_entities) read a place only beside the other one; these are the places said on
    their own: "Chicago" to "where are you flying from?", "flying out of Louisville on June 2nd to Paris"."""
    raw = _without_airlines(text or "")
    out: list[tuple[str, Optional[str]]] = []
    seen: set[str] = set()
    tokens = list(_TOKEN_RE.finditer(raw))
    i = 0
    while i < len(tokens):
        start = tokens[i].start()
        code, width = _named_at(raw, start)
        if code:
            before = raw[:start]
            if code not in seen and not _TURNED_DOWN_RE.search(before):
                if _ORIGIN_CUE_RE.search(before):
                    role = None if _NOT_ORIGIN_RE.search(before) else "origin"
                elif _DEST_CUE_RE.search(before):
                    role = None if _NOT_DEST_RE.search(before) else "destination"
                else:
                    role = None
                out.append((code, role))
            seen.add(code)
        i += max(1, width)
    return out


def turned_down(text: Optional[str]) -> set[str]:
    """The codes of the places a message turns down: "Dublin, not Barcelona", "not from Boston"."""
    raw = text or ""
    out: set[str] = set()
    for token in _TOKEN_RE.finditer(raw):
        if _TURNED_DOWN_RE.search(raw[:token.start()]):
            code, _ = _named_at(raw, token.start())
            if code:
                out.add(code)
    return out


def sides_said(text: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """(origin, destination) the message says with their words, one place for each at most: "From Chicago",
    "flying out of Louisville Kentucky on June 2nd to Paris". None for a side said of two places ("from Boston or
    from Chicago"), or not said. What the route patterns of extract_entities read stands; these fill a side they
    left empty, and only where the lead has none (the caller's to check): "send the quote to Sofia" is rare, and
    an empty side is where it costs least."""
    named = places_named(text)
    froms = [c for c, r in named if r == "origin"]
    tos = [c for c, r in named if r == "destination"]
    origin = froms[0] if len(froms) == 1 else None
    destination = tos[0] if len(tos) == 1 and tos[0] != origin else None
    return origin, destination


# Trip type detection
ONE_WAY_RE = re.compile(
    r'\b(?:one[\s\-]?way|ow|single|only\s+going)\b', re.I
)
ROUND_TRIP_RE = re.compile(
    r'\b(?:round[\s\-]?trip|rt|return\s+(?:trip|flight)|back\s+and\s+forth)\b', re.I
)

# ── Date extraction ───────────────────────────────────────────

MONTH_NAMES = {
    "january": 1, "jan": 1, "february": 2, "feb": 2,
    "march": 3, "mar": 3, "april": 4, "apr": 4,
    "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

_MONTH_PAT = '|'.join(MONTH_NAMES.keys())

# "March 15", "Mar 15th", "Nov. 8", "15 March", "15th of March", "March 15, 2026".
# The day is never the start of a year: "Nov 2026" and "January 2027" made the 20th of the month, a
# day no client wrote (23 Nov 2026), so a day must not run on into another digit.
_DATE_MONTH_DAY = re.compile(
    r'\b(?:'
    r'(?P<m1>' + _MONTH_PAT + r')(?:\.\s*|\s+)(?P<d1>\d{1,2})(?!\d)(?:st|nd|rd|th)?'
    r'|(?P<d2>\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m2>' + _MONTH_PAT + r')'
    r')(?:\s*,?\s*(?P<y>\d{4}))?',
    re.I
)

# "3/15", "3/15/2026", "03-15-2026"
_DATE_NUMERIC = re.compile(r'\b(?P<m>\d{1,2})[/\-](?P<d>\d{1,2})(?:[/\-](?P<y>\d{4}))?\b')

# "Dec23rd -1/3/27" — one client, one line, two date formats and no spaces.
# The text parser demanded a space after the month, so "Dec23rd" vanished; the
# numeric one only accepted four-digit years, so "1/3/27" was read loosely.
# What came back was the RETURN date sitting in the departure field and no
# return at all, from a client who had given a perfectly clear range.
#
# Either side may be written either way, the separator may be a dash or a word,
# and the year may be two digits. First date is the departure, second is the
# return — in that order, always.
def _range_atom(p: str) -> str:
    """One date, written as text ("Dec 23", "Dec23rd") or as slashes ("1/3/27")."""
    return (
        "(?:"
        "(?:(?P<" + p + "_tm>" + _MONTH_PAT + r")\.?\s*(?P<" + p + r"_td>\d{1,2})(?!\d)(?:st|nd|rd|th)?"
        r"(?:\s*,?\s*(?P<" + p + r"_ty>\d{2,4}))?)"
        "|"
        r"(?:(?P<" + p + r"_nm>\d{1,2})/(?P<" + p + r"_nd>\d{1,2})(?:/(?P<" + p + r"_ny>\d{2,4}))?)"
        ")"
    )


_DATE_RANGE_MIXED = re.compile(
    r"\b" + _range_atom("a")
    + r"\s*(?:-|–|—|to|until|through|thru)\s*"
    + _range_atom("b"),
    re.I,
)


def _range_side(m: "re.Match", p: str) -> "tuple[int, int, int | None] | None":
    """(month, day, year) for one side of a matched range, or None."""
    if m.group(p + "_tm"):
        month = MONTH_NAMES.get(m.group(p + "_tm").lower())
        day = int(m.group(p + "_td"))
        year = m.group(p + "_ty")
    else:
        month = int(m.group(p + "_nm"))
        day = int(m.group(p + "_nd"))
        year = m.group(p + "_ny")
    if not month or not day or month > 12:
        return None
    if year is not None:
        year = int(year)
        if year < 100:          # "27" is 2027, not year 27
            year += 2000
    return month, day, year


# A number followed by one of these counts or measures something, it is not a day: a length ("10 days"),
# a count ("2 people", "1-2 stops"), a time ("7 pm"), a share ("15%").
_UNIT_AFTER = (
    r"\s*(?:(?:days?|nights?|weeks?|months?|years?|yrs?|hours?|hrs?|people|persons?|pax|pass[ae]ngers?"
    r"|adults?|travell?ers?|kids?|child(?:ren)?|tickets?|seats?|stops?|bags?|options?|layovers?|connections?"
    r"|of\s+us|am|pm)\b|%)"
)
_UNIT_AFTER_RE = re.compile(_UNIT_AFTER, re.I)

# What may follow the end of a range that names only the day, and makes it something else: a length
# ("march 5 - 10 days"), a count ("april 7 to 2 people"), a time ("june 9 to 12:30", "may 6 to 7 pm"), or
# its own month ("May 6 to 7 June": the named dates read both, CodeRabbit #279).
_NOT_A_DAY_END = (
    r"(?!" + _UNIT_AFTER + r"|\s*[:/.]\d"
    r"|\s*(?:of\s+)?(?:" + _MONTH_PAT + r")\b)"
)
# "March 15-22" (same month range with dash)
_DATE_RANGE_DASH = re.compile(
    r'\b(?P<m>' + _MONTH_PAT + r')(?:\.\s*|\s+)(?P<d1>\d{1,2})(?!\d)(?:st|nd|rd|th)?'
    r'\s*[-–]\s*(?P<d2>\d{1,2})(?!\d)(?:st|nd|rd|th)?\b' + _NOT_A_DAY_END,
    re.I
)
# "april 5 to 26", "december 15 to 27", "january 9 t0 23": the same range written with a word, the end
# only a day. Chats #3385, #3106 and #3178 (Nov 2026) kept the departure and lost the return.
_DATE_RANGE_DAY_END = re.compile(
    r'\b(?P<m>' + _MONTH_PAT + r')(?:\.\s*|\s+)(?P<d1>\d{1,2})(?!\d)(?:st|nd|rd|th)?'
    r'\s*,?\s+(?:to|t0|till?|until|through|thru)\s+(?:the\s+)?(?P<d2>\d{1,2})(?!\d)(?:st|nd|rd|th)?\b'
    + _NOT_A_DAY_END,
    re.I
)
# "the 7th of August to the 22nd", "7 Aug - 22": the first date named day first, the last one only a day.
_DATE_RANGE_DAY_FIRST = re.compile(
    r'(?<![\d/.:])\b(?P<d1>\d{1,2})(?!\d)(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m>' + _MONTH_PAT + r')\b'
    r'(?:\s*,?\s*(?P<y>\d{4})(?!\d))?'
    r'\s*,?\s*(?:-|–|—|to|t0|till?|until|through|thru)\s*(?:the\s+)?(?P<d2>\d{1,2})(?!\d)(?:st|nd|rd|th)?\b'
    + _NOT_A_DAY_END,
    re.I
)

# The ranges whose month is written only with the last day. Chat #3830 (27 Nov 2026): "7-22 August" kept
# the 22nd as the departure and no return, and a later message put the return there too (22 → 22 Aug).
# "7-22 August", "7 to 22 August", "from 7 to 22 of August", "7th-22nd Aug 2027": the days first.
_DATE_RANGE_MONTH_LAST = re.compile(
    r'(?<![\d/.:])\b(?P<d1>\d{1,2})(?!\d)(?:st|nd|rd|th)?'
    r'\s*(?:-|–|—|to|t0|till?|until|through|thru)\s*(?:the\s+)?'
    r'(?P<d2>\d{1,2})(?!\d)(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m>' + _MONTH_PAT + r')\b'
    r'(?:\s*,?\s*(?P<y>\d{4})(?!\d))?',
    re.I
)
# "7th to August 22", "from the 3rd to March 15", "the 20th to January 5": a bare first day. It carries its
# "th" or a "the"/"from" before it: "Option 2 - March 15" is no range.
_DATE_RANGE_BARE_START = re.compile(
    r'(?<![\d/.:])(?:\b(?P<lead>(?:from\s+)?the|from)\s+)?\b(?P<d1>\d{1,2})(?!\d)'
    r'(?(lead)(?:st|nd|rd|th)?|(?:st|nd|rd|th))'
    r'\s*(?:-|–|—|to|t0|till?|until|through|thru)\s*(?:the\s+)?'
    r'(?P<m>' + _MONTH_PAT + r')(?:\.\s*|\s+)(?P<d2>\d{1,2})(?!\d)(?:st|nd|rd|th)?\b'
    r'(?:\s*,?\s*(?P<y>\d{4})(?!\d))?',
    re.I
)
# A month written just before the first day: that day is named too ("May 6 to 7 June"), and the named dates
# read the range (step 2 of _extract_dates).
_MONTH_BEFORE_RE = re.compile(r'\b(?:' + _MONTH_PAT + r')\.?\s*$', re.I)


def _month_last(pattern: "re.Pattern", text: str) -> "re.Match | None":
    """The first range of `pattern` (_DATE_RANGE_MONTH_LAST, _DATE_RANGE_BARE_START) in `text`, or None when
    there is none or its first day is named with a month of its own."""
    m = pattern.search(text)
    if m is None or _MONTH_BEFORE_RE.search(text, 0, m.start("d1")):
        return None
    return m


def _month_last_dates(m: "re.Match") -> tuple[str | None, str | None]:
    """(departure, return) of a range whose month is written only with the last day: the first day is in
    that month, or in the month before when it comes after the last day ("28-5 March" leaves on 28 Feb,
    "the 20th to January 5" on 20 Dec). (None, None) when the first day is no date ("30-5 March"): the
    last day alone is the return, never the departure."""
    month = MONTH_NAMES.get(m.group("m").lower())
    if not month:
        return None, None
    d1, d2 = int(m.group("d1")), int(m.group("d2"))
    year = int(m.group("y")) if m.group("y") else None
    if d1 > d2:
        month, year = (12, year - 1 if year else None) if month == 1 else (month - 1, year)
    dep = _make_date(month, d1, year)
    return (dep, _day_end(dep, d2)) if dep else (None, None)


def _day_end(dep_iso: str, day: int) -> str | None:
    """The return of a range whose end names only the day: the departure's month when the day comes
    after the departure's ("April 5 to 26"), the next month when it comes before ("March 28-5"), none
    when it is the same day. Counted from the departure, never from today, so "November 20-28" read on
    23 Nov is 2027-11-20 → 2027-11-28, not a return a year before the departure."""
    dep = date.fromisoformat(dep_iso)
    if day == dep.day:
        return None
    year, month = dep.year, dep.month
    if day < dep.day:
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    try:
        return date(year, month, day).isoformat()
    except ValueError:  # noqa: silent — a day the month lacks ("Feb 27 to 30") is no return; the departure stands
        return None


def _resolve_year(month: int, day: int) -> int:
    """Year for the NEXT occurrence of (month, day) relative to today.
    Compares (month, day) — not month alone — so e.g. today's month but an
    earlier day still resolves to next year."""
    today = date.today()
    return today.year + 1 if (month, day) < (today.month, today.day) else today.year


def _coerce_future_iso(month: int, day: int, explicit_year: int | None) -> str | None:
    """YYYY-MM-DD that is today or later, or None if unsalvageable.

    - inferred year (explicit_year None): next occurrence of (month, day)
    - explicit year >= today.year but already past: bump to next occurrence
    - explicit year < today.year (2+ yrs old / clearly stale): None (don't guess)
    - invalid calendar date (e.g. Feb 30): None
    """
    today = date.today()
    try:
        if explicit_year is not None:
            if explicit_year < today.year:
                return None
            d = date(explicit_year, month, day)
            if d < today:
                d = date(_resolve_year(month, day), month, day)
        else:
            d = date(_resolve_year(month, day), month, day)
        return d.isoformat() if d >= today else None
    except (ValueError, OverflowError):
        return None


def _make_date(month: int, day: int, year: int | None = None) -> str | None:
    """Create a future-safe YYYY-MM-DD string, or None if invalid/unsalvageable.
    Delegates to _coerce_future_iso so past dates never reach a lead."""
    return _coerce_future_iso(month, day, year)


# A client message that speaks of a date: a month with a day ("Feb 10", "10th of March", "Nov. 8"), a
# month by its full name, a date in digits ("2/10", "12.01", "2027-02-10"), a weekday, a day of the month ("the
# 17th", "on the 20"), a year, a length ("2 weeks", "a couple of weeks"), a holiday or season ("for
# Christmas", "next summer"), "asap", or a move ("a week later", "push it back", "change the dates").
# It errs on the side of a date: a message it takes for one only lets the AI's reading through for that
# turn, as before; a date it missed would be one the client changed and the lead did not take.
# Chats #3579 and #3403 (23 and 20 Nov 2026): the AI's extraction on each turn rewrote dates the client
# had written clearly (a January → March trip, a week in February) on a message with no date in it
# ("I will", "sounds good"), and the CRM would have had the new ones.
_DATE_MENTION_RE = re.compile(
    r"\b(?:" + _MONTH_PAT + r")\.?\s*\d{1,2}(?:st|nd|rd|th)?\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:" + _MONTH_PAT + r")\b"
    r"|\b(?:january|february|march|april|june|july|august|september|october|november|december)\b"
    # "in May", "early Feb", "mid-March": "may" alone is a verb ("we may go business"), after these a month.
    r"|\b(?:in|for|by|until|till|from|since|around|early|mid|late|end\s+of|beginning\s+of|start\s+of"
    r"|middle\s+of)[\s-]+(?:" + _MONTH_PAT + r")\b"
    r"|\b\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?\b|\b20\d\d-\d{1,2}-\d{1,2}\b"
    r"|\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)\b|\bon\s+the\s+\d{1,2}\b|\b20[2-3]\d\b"
    r"|\b(?:today|tomorrow|tonight|weekend|asap|as\s+soon\s+as\s+possible"
    r"|next\s+(?:week|month|year)|this\s+(?:week|month))\b"
    r"|\b(?:\d+|an?|one|two|three|four|five|six|seven|eight|nine|ten|couple(?:\s+of)?|few)"
    r"\s+(?:days?|weeks?|months?|nights?)\b"
    r"|\b(?:christmas|xmas|new\s+year|thanksgiving|easter|spring\s+break|summer|winter|autumn"
    r"|(?:this|next|the|in)\s+(?:spring|fall))\b"
    r"|\b(?:postpone|reschedule|push(?:ed)?\s+(?:it\s+|the\s+\w+\s+)?back"
    r"|move(?:d)?\s+(?:it|the\s+(?:trip|flight|dates?))"
    r"|(?:change|different|other|new|return|departure|travel)\s+(?:the\s+)?dates?"
    r"|(?:earlier|later)\s+(?:date|flight))\b",
    re.I,
)


def mentions_date(text: Optional[str]) -> bool:
    """True when the client's message speaks of a date (_DATE_MENTION_RE): only then may a later reading
    replace the dates the lead already holds."""
    return bool(text and _DATE_MENTION_RE.search(text))


# The message speaks of the way back, in the words clients use beside "one way" and "round trip": "returning on the
# 30th", "we fly back in May", "the way back", "back on March 30", "there and back", "both ways". Never "a day or two
# either side" (#4113), "yes", "we are back on track" or "going back to the price" (CodeRabbit #312): a "back" counts
# with a verb of travel, a way or a day.
_WEEKDAY_PAT = "monday|tuesday|wednesday|thursday|friday|saturday|sunday"
_A_DAY = r"(?:the\s+)?(?:\d{1,2}(?:st|nd|rd|th)?\b|(?:" + _MONTH_PAT + "|" + _WEEKDAY_PAT + r")\b)"
_WAY_BACK_RE = re.compile(
    r"\breturn(?:ing|s)?\b"
    r"|\b(?:come|coming|fly|flying|flew|head|heading|travel(?:l?ing)?)\s+back\b"
    r"|\b(?:go|going)\s+back\s+(?:home\b|(?:on|by|in)\s+" + _A_DAY + r")"
    r"|\b(?:way|trip|flight|leg|journey)\s+back\b"
    r"|\bback\s+(?:home\s+)?(?:on|by)\s+" + _A_DAY
    + r"|\bthere\s+and\s+back\b|\bboth\s+ways\b|\binbound\b",
    re.I,
)
# What is no word of the client about the trip: an address or a link ("return@…", "ow@…": CodeRabbit #312), and a
# "return" that is no way back (a policy, a call, a favour, a returning customer, "in return", "point of no return").
_ADDRESS_RE = re.compile(r"\S+@\S+|\bhttps?://\S+|\bwww\.\S+", re.I)
_NOT_A_WAY_BACK_RE = re.compile(
    r"point\s+of\s+no\s+return|\bin\s+return\b"
    r"|\breturn(?:ing|s)?\s+(?:the\s+|my\s+|your\s+|a\s+|an\s+)?"
    r"(?:calls?|polic(?:y|ies)|customers?|clients?|items?|orders?|favou?rs?|e-?mails?|messages?)\b",
    re.I,
)
# The same said in the languages the cards speak and their nearest: Spanish, French, Portuguese, Italian, German
# ("ida y vuelta", "solo ida", "aller-retour", "aller simple", "ida e volta", "andata e ritorno", "hin und zurück").
# The extractor reads none of these (ONE_WAY_RE and ROUND_TRIP_RE are English, and stay as they are for it), so the
# AI's reading is the only one such a message gets and must not be held back (CodeRabbit #312).
#
# A way back counts there with the trip around it (CodeRabbit #313): the type said outright; the way back as the
# trip's own leg ("la vuelta", "sin regreso", "avec retour", "vol de retour", "a volta", "il ritorno"); or a word for
# coming back beside a day or home ("volvemos el 30", "on revient le 30 mars", "el 30 regresamos", "voltamos para
# casa"). The verb alone is no way back: "Je voudrais revenir sur le prix", "¿Puede volver a llamar mañana?".
_MONTH_ELSEWHERE = (
    "enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre|noviembre|diciembre"
    "|janvier|f[eé]vrier|mars|avril|mai|juin|juillet|ao[uû]t|septembre|octobre|novembre|d[eé]cembre"
    "|janeiro|fevereiro|março|maio|junho|julho|setembro|outubro|novembro|dezembro"
    "|gennaio|febbraio|aprile|maggio|giugno|luglio|settembre|ottobre|dicembre"
    "|januar|februar|m[aä]rz|juni|juli|oktober|dezember"
)
_WEEKDAY_ELSEWHERE = (
    "lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo"
    "|lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche"
    "|segunda|ter[cç]a|quarta|quinta|sexta"
    "|luned[iì]|marted[iì]|mercoled[iì]|gioved[iì]|venerd[iì]|sabato|domenica"
    "|montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag"
)
# A day of the month, a month or a weekday. A number that counts minutes, hours or a share is no day ("vuelvo en 5
# minutos", "je reviens dans 5 minutes"); the unit as a whole word, so "dia 5 segunda-feira" keeps its day.
_NO_DAY_UNIT = (r"(?:%|min(?:s|utos?|utes?|uti|uten)?\b|seg(?:s|undos?)?\b|sec(?:s|ond[eio]?s?)?\b|horas?\b|heures?\b"
                r"|or[ae]\b|uhr\b|stunden?\b|h\b)")
_A_DAY_ELSEWHERE = (
    r"(?:\d{1,2}\b(?!\s*" + _NO_DAY_UNIT + r")"
    r"|(?:" + _MONTH_PAT + "|" + _WEEKDAY_PAT + "|" + _MONTH_ELSEWHERE + "|" + _WEEKDAY_ELSEWHERE + r")\b)"
)
_BACK_NOUN = r"(?:vuelta|regreso|retorno|retour|volta|regresso|ritorno|rientro)"
# The noun with the article its own language gives it: "una volta" is Italian for "once", "um retorno" Portuguese for
# a reply.
_THE_WAY_BACK_ELSEWHERE = (
    r"(?:la\s+vuelta|el\s+(?:regreso|retorno)"
    r"|(?:le|au)\s+retour"
    r"|(?:a|na)\s+volta|(?:o|no)\s+regresso"
    r"|(?:il|al)\s+(?:ritorno|rientro))"
)
# The verb in the forms a client writes, never a stem ("volv…" is also a car).
_BACK_VERB = (
    r"(?:volver(?:[eé]|emos|[aá]n?|[ií]a(?:mos|n)?)?|vuelv(?:o|e[sn]?|a[sn]?)|volvemos|volviendo"
    r"|regresar(?:[eé]|emos|[aá]n?|[ií]a(?:mos|n)?)?|regresa[sn]?|regresamos|regresando"
    r"|retornar|retornamos|retorna[nm]?"
    r"|revenir|reviens|revient|revenons|revenez|reviennent|reviendr\w+"
    r"|rentrer(?:ai|a|ons|ez|ont)?|rentre[sz]?|rentrons|rentrent"
    r"|retourn(?:er|e|es|ons|ez|ent|erai|erons)|repartir|repars|repart|repartons|repartent"
    r"|voltar(?:ei|emos|[aá]|[aã]o|ia(?:mos)?)?|volto|voltamos|voltam|voltando"
    r"|regressar(?:ei|emos)?|regressamos|regressam"
    r"|tornare|torno|torni|torna|torniamo|tornate|tornano|torner[oòaà]|torneremo|torneranno"
    r"|ritornare|ritorniamo|ritornano|ritorner[oòaà]|ritorneremo"
    r"|rientrare|rientriamo|rientrano|rientrer[oòaà]|rientreremo"
    r"|zur[uü]ck(?:fliegen|kommen|kehren|reisen|fahren)?)"
)
# What the way back belongs to when it is a leg of the trip: the flight, the ticket, the date, the fare.
_OF_THE_TRIP_ELSEWHERE = (
    r"(?:vuelo|billete|boleto|pasaje|viaje|fecha|d[ií]a|tramo|precio|tarifa"
    r"|vol|billet|date|jour|trajet|prix|tarif|voo|passagem|data|dia|trecho|pre[cç]o"
    r"|volo|biglietto|giorno|tratta|prezzo|tariffa)"
)
# A few words between the way back and its day ("volvemos a Buenos Aires el 20"), never across a sentence.
_FEW_WORDS = r"(?:[\s,:–-]+[^\W\d][\w'’-]*)"
_TRIP_TYPE_ELSEWHERE_RE = re.compile(
    # The type said outright, its two halves joined by a word or a sign ("aller et retour", "ida/vuelta").
    r"\bida(?:\s+[ye]\s+|\s*[/+&]\s*)(?:vuelta|regreso|volta)\b"
    r"|\b(?:s[oó]lo|solamente|[uú]nicamente|s[oó]|somente|apenas)\s+(?:de\s+|la\s+|a\s+)?ida\b|\bde\s+ida\b"
    r"|\bida\s+(?:solamente|[uú]nicamente|nada\s+m[aá]s|s[oó]lo|sola|apenas|somente|s[oó])\b"
    r"|\b(?:viaje|vuelo|boleto)\s+(?:redondo|sencillo)\b|\bredondo\b(?!\s+beach)"
    r"|\baller(?:[\s-]+|\s+et\s+|\s*[/+&]\s*)retour\b|\baller[\s-]+simple\b|\bun\s+aller\b"
    r"|\b(?:juste|seulement|uniquement|que)\s+l['’]\s*aller\b|\baller\s+(?:seulement|uniquement)\b"
    r"|\bpas\s+de\s+retour\b"
    r"|\bandata(?:\s+e\s+|\s*[/+&]\s*)ritorno\b|\bsol[oa]\s+andata\b"
    r"|\bhin(?:\s+und\s+|\s*[/+&]\s*)zur[uü]ck\b|\bnur\s+hin(?:flug)?\b|\b(?:r[uü]ckflug|r[uü]ckreise|hinflug)\b"
    # The way back as the trip's own leg: with its article, with or without it, or of the flight, the date, the fare.
    r"|\b" + _THE_WAY_BACK_ELSEWHERE + r"\b"
    r"|\b(?:con|sin|avec|sans|com|sem|senza)\s+(?:(?:la|el|un|le|il|uma?|a|o)\s+)?" + _BACK_NOUN + r"\b"
    r"|\b" + _OF_THE_TRIP_ELSEWHERE + r"\s+(?:(?:de|du|di|del|da|do)\s+)?" + _BACK_NOUN + r"\b"
    # A word for coming back, then a day within a few words; the day first ("el 30 regresamos"); or home.
    r"|\b(?:" + _BACK_NOUN + "|" + _BACK_VERB + r")\b" + _FEW_WORDS + r"{0,5}?[\s,:–-]+" + _A_DAY_ELSEWHERE
    + r"|\b" + _A_DAY_ELSEWHERE + _FEW_WORDS + r"{0,3}?[\s,:–-]+" + _BACK_VERB + r"\b"
    r"|\b" + _BACK_VERB + r"\b(?:\s+\w+)?\s+"
    r"(?:(?:a|para|pra)\s+casa|[àa]\s+la\s+maison|chez\s+(?:moi|nous)|nach\s+hause)\b",
    re.I,
)
# What only looks like a way back there: doing a thing again ("volver a llamar", "voltar a ligar"), a call returned,
# "around" ("en torno al 20", "por volta do dia 20"), a reply ("votre retour", "aguardo retorno"), getting back to
# someone or to a subject ("je reviens vers vous", "revenir sur le prix"), being back at work, "once" ("una volta").
_AGAIN_ES = (r"(?:llamar|intentar|escribir|contactar|preguntar|enviar|mandar|revisar|hablar|decir|probar|empezar"
             r"|hacer|consultar|confirmar|cotizar|mirar|checar|verificar|pedir|buscar|ver)(?:l[oea]s?|[mt]e|nos|se)?\b")
_AGAIN_PT = (r"(?:ligar|tentar|falar|escrever|enviar|mandar|perguntar|contactar|contatar|verificar|confirmar"
             r"|fazer|chamar|ver)\b")
_NOT_A_WAY_BACK_ELSEWHERE_RE = re.compile(
    r"\b(?:volver|vuelv\w+|volv\w+)\s+a\s+" + _AGAIN_ES
    + r"|\bregres\w+\s+(?:la|su|tu|mi|una)\s+llamada\b"
    r"|\b(?:en|em)\s+torno\b|\bpor\s+volta\b"
    r"|\bvolt\w+\s+a\s+" + _AGAIN_PT
    + r"|\b(?:seu|vosso|teu|pelo|aguard\w+)\s+(?:(?:o|um|seu)\s+)?retorno\b"
    r"|\b(?:revenir|reviens|revient|revenons|revenez|reviendr\w+)\s+(?:vers\s+(?:vous|toi|nous|lui|elle|eux)\b"
    r"|sur\s+(?:le|la|les|l['’]|ce|cette|ces|ma|mon|mes|notre|nos|votre|vos|un|une)\b)"
    r"|\bde\s+retour\s+au\s+(?:bureau|travail|boulot)\b"
    r"|\b(?:votre|vos|ton|tes)\s+retours?\b"
    r"|\bretour\s+(?:d['’]\s*(?:information|exp[ée]rience|appel)|sur\s+investissement|rapide|de\s+votre\s+part)\b"
    r"|\b(?:una|questa|quella|prossima|ultima|altra|ogni|qualche)\s+volta\b",
    re.I,
)


def mentions_trip_type(text: Optional[str]) -> bool:
    """True when the client's message speaks of the trip's type: one way, a round trip, or a way back (ONE_WAY_RE,
    ROUND_TRIP_RE, _WAY_BACK_RE, and the same in the other languages). Only then may a later reading replace the
    trip type the lead already holds. Read on the client's words alone: an address they typed is set aside."""
    if not text:
        return False
    said = _NOT_A_WAY_BACK_RE.sub(" ", _ADDRESS_RE.sub(" ", text))
    return bool(ONE_WAY_RE.search(said) or ROUND_TRIP_RE.search(said) or _WAY_BACK_RE.search(said)
                or _TRIP_TYPE_ELSEWHERE_RE.search(_NOT_A_WAY_BACK_ELSEWHERE_RE.sub(" ", said)))


# "leave", "leaving", "depart", "departure", "fly out", "fly on the 22nd", "outbound", "the trip starts", "our trip
# will start", "we start our trip": the message speaks of the way out. "August 22 works" does not, nor "school starts
# the next day": a start or a beginning counts only with the trip, and not the way back ("our return flight will
# start…", "the trip home begins…"); nor "leave it as is" or "we fly on Emirates" (CodeRabbit #291).
# Up to three helper words between a trip and its verb: "our trip will start", "our return flight will leave".
_AUX = r"(?:(?:will|would|should|could|can|is|are|now|then|be)\s+){0,3}"
_TRIP_WORD = (r"(?<!\breturn\s)(?<!\breturning\s)(?<!\binbound\s)(?<!\bhome\s)"
              r"(?:trip|journey|travel|vacation|holiday|flight)s?(?!\s+(?:back|home)\b)")
# Not "leave it as is", "leave a message", "leave the dates": a leave that is no journey.
_NOT_A_JOURNEY = (r"(?!\s+(?:it|this|that|them|me|us|you|him|her|everything|as\s+is"
                  r"|a\s+(?:message|note|review|comment|voicemail)|the\s+(?:dates?|rest|return|message|note|details)"
                  r"|my\s+(?:number|details|email|phone))\b)")
# "fly on" a day, never on an airline ("we fly on Emirates").
_ON_A_DAY = (r"(?=(?:the\s+)?(?:\d|(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|" + _MONTH_PAT
             + r")\b))")
_LEAVING_RE = re.compile(
    r"\b(?:leav(?:e|es|ing)" + _NOT_A_JOURNEY + r"|depart(?:s|ing|ure)?|fly(?:ing)?\s+out"
    r"|fly(?:ing)?\s+on\s+" + _ON_A_DAY + r"|outbound|head(?:ing)?\s+out"
    r"|" + _TRIP_WORD + r"\s+" + _AUX + r"(?:start(?:s|ing)?|begin(?:s|ning)?)"
    r"|(?:start(?:s|ing)?|begin(?:s|ning)?)\s+(?:the\s+|our\s+|my\s+)?" + _TRIP_WORD + r")\b",
    re.I,
)


# Leaving on the way back, in the same clause: "we leave Rome on the 22nd to fly home", "departing the 22nd on
# the return", "our return flight leaves the 22nd" leave the destination, not home. Not a return named apart, nor
# the two legs said together: "we leave on the 22nd; we'll book the return later", "leaving the 22nd, back home by
# September", "we leave the 22nd and come back the 30th" still move the departure (CodeRabbit #291).
_RETURN_LEG_RE = re.compile(
    r"\b(?:leav(?:e|es|ing)|depart(?:s|ing|ure)?)\b[^.;,!?\n]*?\b(?:"
    r"to\s+(?:fly|come|go|head|get)\s+(?:back|home)\b"
    r"|(?:on|for)\s+(?:the|our|my)\s+(?:return|inbound|way\s+(?:back|home))\b"
    r"|(?:the|our|my)\s+(?:return|inbound)\s+(?:flight|leg|trip|journey)s?\b)"
    r"|\b(?:(?:return|inbound)\s+(?:flight|leg|trip|journey)s?|(?:flight|trip)s?\s+(?:back|home))\s+" + _AUX
    + r"(?:leav|depart)\w*",
    re.I,
)


def speaks_of_leaving(text: Optional[str]) -> bool:
    """True when the client's message speaks of leaving (_LEAVING_RE) and not of the way back (_RETURN_LEG_RE):
    only then may a date it gives move the departure onto the return the lead holds
    (lead_service._departure_is_the_return). A message with a new return moves it anyway."""
    return bool(text and _LEAVING_RE.search(text) and not _RETURN_LEG_RE.search(text))


# The way back named by a word right before its date: "return June 6", "the return flight is June 6", "flying back
# 6 June", "fly home June 6", "back June 6". 16 client messages in 90 days gave one date so (13 after "return"), with
# none of the words step 0 of _extract_dates reads ("returning", "back on", "return on"), and each was read as the
# departure. Never "no return, one way on May 5", nor "a return flight on May 28": a round trip leaving that day, said
# the British way.
_RETURN_RIGHT_BEFORE_RE = re.compile(
    r"(?<!\ba\s)(?<!\ban\s)(?<!\bone\s)(?<!\bno\s)(?<!\bwithout\s)"
    r"\b(?:return(?:\s+(?:flight|date|leg))?|(?:fly(?:ing)?|flights?|head(?:ing)?)\s+(?:back|home)|back(?:\s+home)?)\b"
    r"(?:\s+(?:is|will\s+be|would\s+be|on|the))*\s*[:\-–]?\s*",
    re.I,
)
# ...and by a word right after it: "June 6 return", "6 June back", "June 6th for the return". #3923 (29 Nov 2026) gave
# the way back so, and it became the departure; 6 client messages in 90 days did. Not "May 28 back and forth" nor
# "May 28 return ticket" (a round trip leaving that day), nor "June 6 back on the 16th": that one leaves on the 6th.
_RETURN_RIGHT_AFTER_RE = re.compile(
    r"\s*(?:[:\-–]\s*)?(?:for\s+(?:the|my|our)\s+)?(?:return(?:ing)?|back|coming\s+back|flying\s+back)\b"
    r"(?!\s+(?:and\s+forth|tickets?|fares?|flights?|trips?|(?:home\s+)?(?:on|by))\b)",
    re.I,
)


def _named_date(m: Optional[re.Match]) -> str | None:
    """The date a _DATE_MONTH_DAY match names, as YYYY-MM-DD; None when it is no real day."""
    if not m:
        return None
    month = MONTH_NAMES.get((m.group("m1") or m.group("m2") or "").lower())
    day = int(m.group("d1") or m.group("d2") or "0")
    year = int(m.group("y")) if m.group("y") else None
    return _make_date(month, day, year) if month and day else None


# "push it back June 6", "move the trip back to June 6", "call me back June 6": a date moved or a call, no way back.
_BACK_IS_NO_WAY_BACK_RE = re.compile(
    r"\b(?:push(?:ed|ing)?|mov(?:e|ed|ing)|put|call(?:s|ed|ing)?)(?:\s+(?:it|this|that|them|me|us|the\s+\w+))?\s+$",
    re.I,
)


# The way out named by a word right before its date, said after the way back: "Return June 16; depart June 6",
# "back on the 16th, leaving June 6" (CodeRabbit #301: the departure was lost). Only so marked: "Return June 16,
# June 6" leaves the departure unset.
_DEPART_RIGHT_BEFORE_RE = re.compile(
    r"\b(?:depart(?:s|ing|ure)?(?:\s+(?:date|flight))?|leav(?:e|es|ing)|outbound(?:\s+(?:flight|date|leg))?"
    r"|fly(?:ing)?\s+out|head(?:ing)?\s+out)\b"
    r"(?:\s+(?:is|will\s+be|would\s+be|on|the))*\s*(?:[:\-–]\s*)?",
    re.I,
)


def _departure_named_after(text: str, start: int) -> Optional[str]:
    """The date the message names as the way out after `start` (_DEPART_RIGHT_BEFORE_RE), as YYYY-MM-DD; None
    when none is named so."""
    for w in _DEPART_RIGHT_BEFORE_RE.finditer(text, start):
        d = _named_date(_DATE_MONTH_DAY.match(text, w.end()))
        if d:
            return d
    return None


def _return_named_at(text: str) -> Optional[re.Match]:
    """The date the message names as the way back by a word right beside it (_RETURN_RIGHT_BEFORE_RE,
    _RETURN_RIGHT_AFTER_RE), the first one written; None when no date is named so."""
    for w in _RETURN_RIGHT_BEFORE_RE.finditer(text):
        d = _DATE_MONTH_DAY.match(text, w.end())
        if d and not (w.group(0).lower().startswith("back") and _BACK_IS_NO_WAY_BACK_RE.search(text, 0, w.start())):
            return d
    for d in _DATE_MONTH_DAY.finditer(text):
        if _RETURN_RIGHT_AFTER_RE.match(text, d.end()):
            return d
    return None


# "tomorrow" is the day of the flight only when the message says the flight goes then: "we fly tomorrow", "leaving
# tomorrow", "is there a flight tomorrow?". Said of a call, an answer or a booking it is none, nor as a bare answer:
# the AI reads that one with the question it answers. #3923 (29 Nov 2026) answered a question about the call with
# "today or tomorrow", and the trip's departure in May became the next day. Of the 18 client messages with "tomorrow"
# in 90 days, 12 answered a question about a call, three of those (in two chats) moved the lead's departure to the
# next day, and none was a bare answer to a question about dates.
_FLIES_TOMORROW_RE = re.compile(
    r"\b(?:fly(?:ing)?|flies|leav(?:e|es|ing)|depart(?:s|ing)?|travel(?:s|l?ing)?)(?:\s+\w+){0,3}?\s+tomorrow\b"
    r"|\btomorrow(?:'s|’s)?\s+(?:flight|departure)\b"
    r"|\b(?:flight|departure)s?\s+(?:is\s+|on\s+|for\s+)?tomorrow\b",
    re.I,
)
_TOMORROW_NOT_THE_FLIGHT_RE = re.compile(
    r"\b(?:call(?:s|ing|ed)?|phone|ring|reach|contact|talk|speak|text|e-?mail|message|reply|respond|get\s+back"
    r"|let\s+(?:you|u)\s+know|decide|think|book(?:ing)?|pay|confirm|send|check)\b",
    re.I,
)
# Where a sentence ends: what a call or a booking says in another one governs no "tomorrow" of the flight ("We fly
# tomorrow. Call me today.", CodeRabbit #301). In the same sentence it may: "we leave tomorrow, can you call me?".
_SENTENCE_END_RE = re.compile(r"[.;!?\n]")


def _flies_tomorrow(text: str) -> bool:
    """The message says the flight goes tomorrow (_FLIES_TOMORROW_RE), in a sentence that says nothing of a call,
    an answer or a booking (_TOMORROW_NOT_THE_FLIGHT_RE): "We fly tomorrow. Call me today." does, "we leave
    tomorrow, can you call me?" and "call me tomorrow" do not. The sentence runs from the last end before the match
    to the first after it."""
    ends = [e.start() for e in _SENTENCE_END_RE.finditer(text)]
    for m in _FLIES_TOMORROW_RE.finditer(text):
        start = max((e + 1 for e in ends if e < m.start()), default=0)
        end = min((e for e in ends if e >= m.end()), default=len(text))
        if not _TOMORROW_NOT_THE_FLIGHT_RE.search(text, start, end):
            return True
    return False


# A date the client turns down is no date of the trip: "Return June 16; do not depart June 6; depart June 7" put the
# 6th on the lead, the day just ruled out, and the agent would have quoted it. "not June 6", "we can't fly on June 6",
# "don't want to leave June 6", "June 6 is not possible", "June 6 won't work". Not "can't wait to fly June 6", "not
# before June 6", "can't leave until June 6", "June 6 isn't a problem": each keeps its day.
_DATE_TURNED_DOWN_RE = re.compile(
    r"(?:\bnot|n't|\bnever|\bcannot)\s+(?:(?:want(?:ing)?\s+to|wanna|able\s+to|going\s+to|planning\s+to)\s+)?"
    r"(?:(?:depart(?:s|ing)?|leav(?:e|es|ing)|fl(?:y|ies|ying)|travel(?:s|l?ing)?|go(?:ing)?|return(?:s|ing)?"
    r"|com(?:e|ing)\s+back|do|book(?:ing)?)\s+)?(?:(?:on|for)\s+)?(?:the\s+)?$",
    re.I,
)
_DATE_TURNED_DOWN_AFTER_RE = re.compile(
    r"\s*(?:(?:is|'s)\s+(?:not|no\s+longer)|isn't|won't|wouldn't|doesn't|does\s+not|will\s+not|would\s+not|can't"
    r"|cannot)\s+(?:(?:really|quite|be|going\s+to)\s+)*(?:possible|work(?:s|ing)?|good|ok(?:ay)?|an\s+option"
    r"|available|doable|fine|happen)\b",
    re.I,
)


def _turned_down_blanked(text: str) -> str:
    """`text` with the dates the client turns down (_DATE_TURNED_DOWN_RE right before the date,
    _DATE_TURNED_DOWN_AFTER_RE right after it) blanked, the same length: what is left is read as before."""
    t = text.replace("’", "'")
    out = text
    for pattern in (_DATE_MONTH_DAY, _DATE_NUMERIC):
        for m in pattern.finditer(t):
            if (_DATE_TURNED_DOWN_RE.search(t, max(0, m.start() - 48), m.start())
                    or _DATE_TURNED_DOWN_AFTER_RE.match(t, m.end())):
                out = out[:m.start()] + " " * (m.end() - m.start()) + out[m.end():]
    return out


def _extract_dates(text: str) -> tuple[str | None, str | None]:
    """Extract departure and optional return date from message text.
    Returns (departure_date, return_date) as YYYY-MM-DD strings or None.
    Handles absolute dates, relative dates, and 'returning/coming back' signals. A date turned down ("do not depart
    June 6") is none (_turned_down_blanked).
    """
    text = _turned_down_blanked(text)
    # 0. Return signal: "returning/coming back/back on [date]" → return_date
    _return_signal = re.search(
        r'\b(?:returning|coming\s+back|back\s+on|return(?:ing)?\s+on)\b', text, re.I
    )
    if _return_signal:
        _after = text[_return_signal.end():]
        _before = text[:_return_signal.start()]
        _ret_matches = list(_DATE_MONTH_DAY.finditer(_after))
        if _ret_matches:
            _rm = _ret_matches[0]
            _rm_name = (_rm.group("m1") or _rm.group("m2") or "").lower()
            _rm_day = int(_rm.group("d1") or _rm.group("d2") or "0")
            _rm_year = int(_rm.group("y")) if _rm.group("y") else None
            _rm_month = MONTH_NAMES.get(_rm_name)
            if _rm_month and _rm_day:
                ret_date = _make_date(_rm_month, _rm_day, _rm_year)
                dep_date = None
                _dep_matches = list(_DATE_MONTH_DAY.finditer(_before))
                if _dep_matches:
                    _dm = _dep_matches[0]
                    _dm_name = (_dm.group("m1") or _dm.group("m2") or "").lower()
                    _dm_day = int(_dm.group("d1") or _dm.group("d2") or "0")
                    _dm_year = int(_dm.group("y")) if _dm.group("y") else None
                    _dm_month = MONTH_NAMES.get(_dm_name)
                    if _dm_month and _dm_day:
                        dep_date = _make_date(_dm_month, _dm_day, _dm_year)
                if dep_date is None:
                    # "Returning June 16, departing June 6": the way out marked after the way back (#301).
                    dep_date = _departure_named_after(text, _return_signal.end() + _rm.end())
                return dep_date, ret_date

    # 0. Mixed-format range: "Dec23rd -1/3/27", "12/23/26-1/3/27".
    # Runs first: both sides are explicit, so there is nothing to infer.
    _mixed = _DATE_RANGE_MIXED.search(text)
    if _mixed:
        _a = _range_side(_mixed, "a")
        _b = _range_side(_mixed, "b")
        if _a and _b:
            _dep = _make_date(*_a)
            _ret = _make_date(*_b)
            if _dep and _ret:
                return _dep, _ret

    # 1. A range whose month is written once: "March 15-22", "april 5 to 26", "the 7th of August to the 22nd",
    # "7-22 August", "7th to August 22" (the first one written wins)
    _day_ranges = [r for r in (
        _DATE_RANGE_DASH.search(text), _DATE_RANGE_DAY_END.search(text), _DATE_RANGE_DAY_FIRST.search(text),
        _month_last(_DATE_RANGE_MONTH_LAST, text), _month_last(_DATE_RANGE_BARE_START, text),
    ) if r]
    m = min(_day_ranges, key=lambda r: r.start()) if _day_ranges else None
    if m and m.re in (_DATE_RANGE_MONTH_LAST, _DATE_RANGE_BARE_START):
        return _month_last_dates(m)
    if m:
        month = MONTH_NAMES.get(m.group("m").lower())
        if month:
            _y = m.groupdict().get("y")
            dep = _make_date(month, int(m.group("d1")), int(_y) if _y else None)
            if dep:
                return dep, _day_end(dep, int(m.group("d2")))

    # 1b. The way back named by a word beside its date ("return June 6", "June 6 return"): that date is the return,
    # the first date written before it the departure, else one marked as the way out after it ("Return June 16;
    # depart June 6").
    _way_back = _return_named_at(text)
    _ret = _named_date(_way_back)
    if _ret:
        _dep = _named_date(_DATE_MONTH_DAY.search(text, 0, _way_back.start()))
        return _dep or _departure_named_after(text, _way_back.end()), _ret

    # 2. Named dates: "March 15", "15th March", "June 10, 2026"
    matches = list(_DATE_MONTH_DAY.finditer(text))
    if matches:
        dates = []
        for match in matches[:2]:
            m_name = (match.group("m1") or match.group("m2") or "").lower()
            day_val = int(match.group("d1") or match.group("d2") or "0")
            year_val = int(match.group("y")) if match.group("y") else None
            month_val = MONTH_NAMES.get(m_name)
            if month_val and day_val:
                d = _make_date(month_val, day_val, year_val)
                if d:
                    dates.append(d)
        if len(dates) >= 2:
            return dates[0], dates[1]
        if len(dates) == 1:
            return dates[0], None

    # 3. Numeric: "3/15", "3/15/2026"
    matches = list(_DATE_NUMERIC.finditer(text))
    if matches:
        dates = []
        for match in matches[:2]:
            # "available 24/7" is an idiom, not a date — the European swap
            # below would coerce it into July 24 (conv "Costa").
            if re.fullmatch(r"24\s*/\s*7", match.group(0)):
                continue
            # "for 2-3 weeks", "10-14 days", "we are 3-4 people", "1-2 stops": a length or a count, not the
            # 3rd of February, and it became the lead's departure. The agent's part of a chat is read by
            # default now (#279, 23 Nov 2026: 7 such messages in 60 days, 6 in chats that had an agent).
            # Only with a dash: "3/15 pm flight" is a date.
            if (match.group("y") is None and "-" in match.group(0)
                    and _UNIT_AFTER_RE.match(text, match.end())):
                continue
            m_val, d_val = int(match.group("m")), int(match.group("d"))
            y_val = int(match.group("y")) if match.group("y") else None
            # DD/MM (European): first number can't be a month → swap. Ambiguous
            # both-<=12 case stays MM/DD (unchanged).
            if m_val > 12 and d_val <= 12:
                m_val, d_val = d_val, m_val
            if 1 <= m_val <= 12 and 1 <= d_val <= 31:
                d = _make_date(m_val, d_val, y_val)
                if d:
                    dates.append(d)
        if len(dates) >= 2:
            return dates[0], dates[1]
        if len(dates) == 1:
            return dates[0], None

    # 4. Relative dates: "next month", "tomorrow", "next week"
    _today = datetime.now()
    _lower = text.lower()

    if _flies_tomorrow(text):
        dep = (_today + timedelta(days=1)).strftime("%Y-%m-%d")
        return dep, None

    if re.search(r'\bnext\s+month\b', _lower):
        if _today.month == 12:
            dep_date = _today.replace(year=_today.year + 1, month=1, day=15)
        else:
            dep_date = _today.replace(month=_today.month + 1, day=15)
        return dep_date.strftime("%Y-%m-%d"), None

    if re.search(r'\bnext\s+week\b', _lower):
        days_until_monday = (7 - _today.weekday()) % 7 or 7
        dep_date = _today + timedelta(days=days_until_monday)
        return dep_date.strftime("%Y-%m-%d"), None

    if re.search(r'\bthis\s+month\b', _lower):
        dep_date = _today.replace(day=15)
        if dep_date < _today:
            dep_date = _today + timedelta(days=3)
        return dep_date.strftime("%Y-%m-%d"), None

    _in_weeks = re.search(r'\bin\s+(\d+)\s+weeks?\b', _lower)
    if _in_weeks:
        weeks = int(_in_weeks.group(1))
        dep_date = _today + timedelta(weeks=weeks)
        return dep_date.strftime("%Y-%m-%d"), None

    return None, None


# ── Stopwords for KB search ───────────────────────────────────
STOPWORDS = frozenset({
    "the", "and", "for", "from", "with", "that", "this", "have", "been",
    "will", "what", "when", "where", "which", "about", "into", "your",
    "just", "want", "need", "like", "some", "also", "very", "much",
    "many", "than", "then", "them", "could", "would", "should", "their",
    "there", "these", "those", "other", "each", "only", "more", "most",
    "look", "looking", "help", "please", "thanks", "hello", "class",
    "flights", "flight", "flying", "travel", "trip",
})


# ── Sales-methodology signals ─────────────────────────────────
# Keyword-first, no extra LLM call: these ride the same regex pass as the
# travel fields.

OCCASION_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("business", re.compile(
        r"\b(business trip|business travel|work trip|for work|on business|"
        r"meeting|conference|convention|summit|client visit)\b", re.I)),
    ("celebration", re.compile(
        r"\b(anniversary|honeymoon|wedding|birthday|celebration|celebrating|"
        r"proposal|graduation|bucket list|dream trip|special getaway)\b", re.I)),
    ("medical", re.compile(
        r"\b(medical|surgery|treatment|hospital|clinic|doctor's appointment)\b", re.I)),
    ("family", re.compile(
        r"\b(visiting (?:my )?(?:parents|family|relatives|mother|father|mom|dad)|"
        r"see (?:my )?family|family visit|my parents|my grandparents|relatives)\b", re.I)),
]

# "for my anniversary" / "it's our honeymoon" — a raw occasion we did not name.
OCCASION_PHRASE_RE = re.compile(
    r"\b(?:it'?s|for)\s+(?:our|my)\s+([a-z][\w' -]{2,38})", re.I
)

BOOKING_FOR_RE = re.compile(
    r"\bfor\s+(?:my|our)\s+(boss|wife|husband|partner|parents|mother|father|mom|dad|"
    r"son|daughter|brother|sister|friend|colleague|client|team|in-laws|"
    r"grandmother|grandfather|grandparents)\b", re.I
)

# Frequent or price-first family travel reads value_driven, not needs_based.
FREQUENT_TRAVEL_RE = re.compile(
    r"\b(every few months|every month|every year|a few times a year|as usual|"
    r"again|routine|regularly|cheapest|cheapest option|best price)\b", re.I
)

COMPARISON_SOURCES = {"kayak", "skyscanner", "momondo", "kiwi", "cheapflights", "expedia"}
COMPARISON_CLICK_IDS = ("kayak_click_id", "kclid", "skyscanner_click_id")

DATE_FLEXIBLE_RE = re.compile(
    r"\b(flexible|some flexibility|a day or two|couple of days|few days either|"
    r"open on dates|dates are open)\b", re.I
)
# "must be" says the dates are fixed only when it is said of them: "the dates must stay the same", "it must be on
# June 6", "it must be those dates". "It must be Qatar" or "it must be business class" set the card to Fixed (30 Nov
# 2026, the owner's probe): it says nothing of the dates.
DATE_FIXED_RE = re.compile(
    r"\b(fixed dates?|dates? are fixed|date is fixed|locked|exact dates?|"
    r"dates? (?:must|have to|has to|need to|needs to) (?:be|stay)|"
    r"must be on (?:the )?(?:\d{1,2}(?:st|nd|rd|th)?|" + _MONTH_PAT + r")|"
    r"must be (?:those|these|the same|my|our) (?:dates?|days?)|"
    r"no flexibility|can'?t move|(?:set|etched|carved|written) in stone)\b", re.I
)
# The dates said not to move by who travels or by the dates themselves: "we're not flexible", "the dates aren't very
# flexible", "not flexible on the dates". Read before DATE_FLEXIBLE_RE, whose "flexible" they hold: the card showed
# Flexible for "I'm not flexible" (CodeRabbit #301, the same inversion as in an answer to the dates question). A price,
# a budget or the destination not flexible says nothing of the dates.
DATE_NOT_FLEXIBLE_RE = re.compile(
    r"(?:\b(?:i'?m|i\s+am|we'?re|we\s+are|they'?re|they\s+are|dates?\s+(?:are|is)|schedule\s+is|timing\s+is)\s+"
    r"(?:not|never)|\b(?:we|they|dates?)\s+(?:aren'?t|isn'?t))\s+(?:(?:very|that|really|too|so)\s+)?flexible\b"
    r"(?!\s+(?:on|about|with)\s+(?:the\s+|my\s+|our\s+)?(?:price|prices|budget|cost|fare|destination|where|airline"
    r"|cabin|class|seats?)\b)"
    r"|\bnot\s+flexible\s+(?:on|with|about)\s+(?:(?:the\s+|my\s+|our\s+)?\w+\s+(?:or|and|nor)\s+)?"
    r"(?:the\s+|my\s+|our\s+)?(?:dates?|days?|timing)\b",
    re.I,
)

# The dates are a window the whole trip can fall in: "anytime between July 7 and Sept 15", "anywhere in that
# window", "within that range", "it's a travel window". #3932 (29 Nov 2026) wrote "July 7–Sept 15 but dates are
# flexible for best price", which can be either; the lead kept a 70-day round trip, the agent asked, and her answer
# was the window. Said so, the lead's dates_flexibility is "window" and its dates are the window's two ends. Not a
# window seat. The first message alone, read both ways, sets nothing: Skye asks (prompts._window_check).
DATES_WINDOW_RE = re.compile(
    r"\b(?:any\s*time|anywhere|any\s+(?:dates?|days?)|some\s*time|whenever)\s+"
    r"(?:between|within|in(?:side)?\s+(?:that|this|the|those)\s+(?:window|range|period|dates))\b"
    r"|\b(?:within|in(?:side)?)\s+(?:that|this|the|those)\s+(?:window|range|period)\b"
    r"|\b(?:it'?s|its|that'?s|it\s+is|that\s+is)\s+(?:a|the|my|our)\s+(?:travel\s+|date\s+)?window\b(?!\s+seats?)"
    r"|\b(?:travel|date)\s+window\b",
    re.I,
)
# How long the client stays: "stay 10 days", "for 2-3 weeks", "about a month", "spending two weeks". Not "in 2
# weeks" (when, not how long) nor "3 months from now". What a window needs next (#3932): the agent searches a trip
# of that length inside it.
_STAY_N = (r"(\d{1,2}(?:\s*(?:-|–|to)\s*\d{1,2})?|an?|one|two|three|four|five|six|seven|eight|nine|ten"
           r"|a\s+couple(?:\s+of)?|a\s+few)")
STAY_LENGTH_RE = re.compile(
    r"\b(?:stay(?:ing)?|spend(?:ing)?|for|trip\s+of|length\s+of|around|about|roughly)\s+"
    r"(?:about\s+|around\s+|roughly\s+|maybe\s+|approximately\s+)?" + _STAY_N
    + r"\s+(nights?|days?|weeks?|months?)\b(?!\s+(?:from\s+now|ago|later|out|away)\b)",
    re.I,
)


def stay_length_of(text: Optional[str]) -> Optional[str]:
    """How long the client stays, in plain words ("2-3 weeks", "10 nights", "a month"); None when not said."""
    for m in STAY_LENGTH_RE.finditer(text or ""):
        if re.search(r"\bin\s+(?:about\s+|around\s+|roughly\s+)?$", (text or "")[:m.start(1)], re.I):
            continue
        n = " ".join(m.group(1).lower().split())
        n = re.sub(r"\s*(?:–|-|to)\s*", "-", n) if any(ch.isdigit() for ch in n) else n
        if n in ("an", "one"):
            n = "a"
        return f"{n} {m.group(2).lower()}"
    return None


# A rough time said with no date (29 Nov 2026, the answers to "What month or dates should we check? A rough idea is
# fine."): "June", "early March 2027", "March or April", "the summer", "next spring", "Christmas", "in 2027", "next
# year". "May" and "March" are words too ("we may fly", "the march"): a month that is also a word, and a month cut
# short ("Jan", "Aug"), counts said with its time words ("in May", "early March", "May 2027"), never alone.
_MONTH_NAMES = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                "november", "december")
_MONTH_SHORT = {"jan": "january", "feb": "february", "mar": "march", "apr": "april", "jun": "june",
                "jul": "july", "aug": "august", "sep": "september", "sept": "september", "oct": "october",
                "nov": "november", "dec": "december"}
_MONTH_WORDS = frozenset({"may", "march"})
_WHEN_MOD = r"early|mid|middle\s+of|late|end\s+of|beginning\s+of|start\s+of|(?:the\s+)?(?:first|second|third|last)\s+week\s+of"
_MONTH_RE = re.compile(
    r"(?P<pre>\b(?:in|during|around|about|for|by|until|till|before|after|of|next|this|sometime\s+in|(?:" + _WHEN_MOD
    + r"))\s+)?\b(?P<month>" + "|".join(_MONTH_NAMES) + "|" + "|".join(sorted(_MONTH_SHORT, key=len, reverse=True))
    + r")\b\.?(?:\s*(?:,\s*)?(?P<year>20\d\d)\b)?",
    re.I,
)
_MODIFIER_RE = re.compile(r"\b(" + _WHEN_MOD + r")\s+$", re.I)
_ANY_MONTH = "|".join((*_MONTH_NAMES, *sorted(_MONTH_SHORT, key=len, reverse=True)))
# A month beside another ("March or April", "May to June", "April/May"): both are months.
_NEXT_MONTH_AFTER_RE = re.compile(r"\s*(?:or|to|through|and|-|–|/)\s*(?:" + _ANY_MONTH + r")\b", re.I)
_NEXT_MONTH_BEFORE_RE = re.compile(r"\b(?:" + _ANY_MONTH + r")\.?\s*(?:or|to|through|and|-|–|/)\s*$", re.I)
_SEASON_RE = re.compile(
    r"(?P<pre>\b(?:in|during|over|for|by|until|next|this|early|late|mid)\s+(?:the\s+)?)?\b(?P<season>spring|summer|fall|"
    r"autumn|winter)\b(?:\s+(?P<year>20\d\d)\b)?",
    re.I,
)
_HOLIDAY_RE = re.compile(
    r"\b(christmas|xmas|new\s+year'?s(?:\s+eve)?|easter|thanksgiving|spring\s+break|the\s+holidays|hanukkah|diwali)\b",
    re.I,
)
# A year said as the time of the trip: "in 2027", "for 2027", or in a message of a few words ("Japan 2027"). Not any
# four digits: "flight 2027", "the 2026 trip".
_YEAR_RE = re.compile(r"(?<![\d$€£.,/-])\b(?P<pre>(?:in|by|for|during|around|sometime\s+in)\s+)?(20\d\d)\b(?![\d.,/-])", re.I)
_YEAR_ALONE_WORDS = 5
_NOT_A_YEAR_RE = re.compile(
    r"\b(?:number|flight|code|ref|reference|order|booking|confirmation|room|seat|zip|pin|account|card)\s+"
    r"(?:is\s+|was\s+|#\s*|no\.?\s*)?$", re.I)
_NEXT_YEAR_RE = re.compile(r"\bnext\s+year\b", re.I)
_NEXT_MONTH_RE = re.compile(r"\bnext\s+month\b", re.I)


def _month_said(m: "re.Match", text: str) -> Optional[str]:
    """The month a _MONTH_RE match says, with its time words ("early June", "June 2027"), or None when the word is
    the verb or a name: "may"/"march" and the short forms need a time word or a year."""
    raw = m.group("month").lower()
    month = _MONTH_SHORT.get(raw, raw)
    has_time_word = (bool(m.group("pre")) or bool(m.group("year")) or bool(_NEXT_MONTH_AFTER_RE.match(text, m.end()))
                     or bool(_NEXT_MONTH_BEFORE_RE.search(text[:m.start()])))
    if (raw in _MONTH_WORDS or raw in _MONTH_SHORT) and not has_time_word:
        return None
    if raw == "may" and re.match(r"\s+(?:i|we|you|he|she|they|be|have|need|want|not|also|still|take|get|ask)\b",
                                 text[m.end():], re.I):
        return None
    mod = _MODIFIER_RE.search(m.group("pre") or "")
    out = month.title()
    if mod:
        out = f"{' '.join(mod.group(1).lower().split())} {out}"
    if m.group("year"):
        out = f"{out} {m.group('year')}"
    return out


def travel_period(text: Optional[str], today: Optional[date] = None) -> Optional[str]:
    """When the client wants to go, as a rough time ("early June 2027", "March or April", "spring 2027",
    "Christmas", "2027"); None when the message says no such time. The caller keeps it only where no date was read:
    a date says more."""
    raw = text or ""
    today = today or date.today()
    months = [w for w in (_month_said(m, raw) for m in _MONTH_RE.finditer(raw)) if w]
    if months:
        if len(months) >= 2:
            # "March or April" is a choice; "June to July", "in June, back in July" a span.
            word = "or" if re.search(r"\bor\b", raw, re.I) else "to"
            return f"{months[0]} {word} {months[1]}"
        return months[0]
    for m in _SEASON_RE.finditer(raw):
        season = m.group("season").lower()
        short = len(raw.split()) <= 4
        if not (m.group("pre") or m.group("year") or short):
            continue
        if season == "fall" and not (m.group("pre") or m.group("year")):
            continue
        out = season
        pre = (m.group("pre") or "").lower().split()
        if pre and pre[0] in ("early", "late", "mid", "next", "this"):
            out = f"{pre[0]} {season}"
        if m.group("year"):
            out = f"{out} {m.group('year')}"
        return out
    holiday = _HOLIDAY_RE.search(raw)
    if holiday:
        word = " ".join(holiday.group(1).split())
        return {"xmas": "Christmas", "the holidays": "the holidays"}.get(word.lower(), word.title() if word.islower()
                                                                              else word)
    if _NEXT_MONTH_RE.search(raw):
        month = today.month % 12 + 1
        year = today.year + (1 if today.month == 12 else 0)
        return f"{_MONTH_NAMES[month - 1].title()} {year}"
    if _NEXT_YEAR_RE.search(raw):
        return str(today.year + 1)
    for m in _YEAR_RE.finditer(raw):
        year = int(m.group(2))
        said_as_time = bool(m.group("pre")) or len(raw.split()) <= _YEAR_ALONE_WORDS
        if _NOT_A_YEAR_RE.search(raw[:m.start()]):
            continue
        if said_as_time and today.year <= year <= today.year + 2:
            return str(year)
    return None


# An area named without a city, as where the client goes ("Japan in 2027", "somewhere in Europe"): the countries
# and regions the landing pages name (parse_landing_hints). Not after "from" ("I'm from India"), and "Turkey" and
# "China" only with their capitals (the bird, the plates).
_AREA_REGIONS: dict[str, str] = {"europe": "Europe", "asia": "Asia", "oceania": "Oceania",
                                 "south america": "South America", "middle east": "Middle East", "africa": "Africa",
                                 "the caribbean": "Caribbean", "caribbean": "Caribbean"}
_AREA_CAPITAL_ONLY = frozenset({"turkey", "china"})


_THE_BEFORE_RE = re.compile(r"\bthe\s+$", re.I)


def area_named(text: Optional[str]) -> Optional[str]:
    """The country or region a message names as where the client goes ("Japan", "UK", "Europe"), or None.

    The words before a name say its role as they do for a city (places_named): never one the client flies from
    ("from the UK", "flying out of India", "leaving Canada"), nor one turned down ("not Japan") or said of the way
    home or a person ("back to Canada", "send it to Spain"). One said after "to" is the place over one said with
    no role: "I'm flying out of India to Japan" goes to Japan (CodeRabbit #301), "Japan in 2027" too. An airline's
    name is none: "Japan Airlines please" (#3969)."""
    raw = _without_airlines(text or "")
    names = {k.replace("-", " "): v for k, v in _SLUG_COUNTRIES.items()}
    names.update(_AREA_REGIONS)
    said_to: Optional[tuple[int, str]] = None
    said: Optional[tuple[int, str]] = None
    for name, canonical in names.items():
        for m in re.finditer(r"\b" + re.escape(name) + r"\b", raw, re.I):
            if name in _AREA_CAPITAL_ONLY and not m.group(0)[0].isupper():
                continue
            before = _THE_BEFORE_RE.sub("", raw[:m.start()])
            if _ORIGIN_CUE_RE.search(before) or _TURNED_DOWN_RE.search(before):
                continue
            if _DEST_CUE_RE.search(before):
                if not _NOT_DEST_RE.search(before) and (said_to is None or m.start() < said_to[0]):
                    said_to = (m.start(), canonical)
            elif said is None or m.start() < said[0]:
                said = (m.start(), canonical)
    best = said_to or said
    return best[1] if best else None


# The destination left open: "anywhere warm", "open to suggestions", "flexible on the destination", "not sure where
# yet", "surprise us". Not "anywhere in that window": that is the dates (DATES_WINDOW_RE).
DESTINATION_OPEN_RE = re.compile(
    r"\banywhere(?=\s+(?:warm|sunny|hot|tropical|nice|beautiful|exotic|really|works|is\s+fine|is\s+ok|you\s+"
    r"(?:suggest|recommend))\b|\s*(?:[.,!]|$))"
    r"|\bopen\s+to\s+(?:suggestions|ideas|options|any\s+destination)\b"
    r"|\bflexible\s+(?:on|about|with)\s+(?:the\s+)?(?:destination|where)\b"
    r"|\b(?:not\s+sure|haven'?t\s+decided|undecided|still\s+deciding)\s+(?:yet\s+)?(?:where|on\s+(?:a|the)\s+"
    r"destination|about\s+(?:the\s+)?destination)\b"
    r"|\bno\s+destination\s+(?:yet|in\s+mind)\b|\bsurprise\s+(?:me|us)\b|\bwherever\s+is\s+(?:cheapest|best)\b",
    re.I,
)


# "max 1 stop", "maximum one stop", "no more than one layover", "1 stop max", "one connection at most", "only one
# stop", "one stop or direct", "2 stops max": the most stops the client takes, which the agent searches with. #3932
# (29 Nov 2026) said "maximum one stop" to Skye, nothing kept it, and the agent asked again; 15 client messages in
# 90 days set such a limit and none reached the lead. A direct-only wish (NONSTOP_RE) says more and wins.
_STOPS_N = r"(1|one|2|two)"
MAX_STOPS_RE = re.compile(
    r"\b(?:max(?:imum)?\.?|no\s+more\s+than|not\s+more\s+than|at\s+most|up\s+to)\s*(?:of\s+)?" + _STOPS_N
    + r"\s*(?:stops?|layovers?|connections?)\b"
    r"|\b" + _STOPS_N + r"\s*(?:stops?|layovers?|connections?)\s*(?:max(?:imum)?|at\s+most|tops"
    r"|or\s+(?:less|fewer|direct|non[- ]?stop))\b"
    r"|\bonly\s+" + _STOPS_N + r"\s+(?:stops?|layovers?|connections?)\b",
    re.I,
)


def max_stops_of(text: Optional[str]) -> Optional[int]:
    """The most stops this message allows (1 or 2), None when it sets no limit."""
    m = MAX_STOPS_RE.search(text or "")
    if not m:
        return None
    n = next(g for g in m.groups() if g)
    return 1 if n.lower() in ("1", "one") else 2


NONSTOP_RE = re.compile(
    r"\b(non[- ]?stop only|nonstop only|direct only|only direct|no layovers|"
    r"no connections|direct flights? only|non[- ]?stop flights? only)\b", re.I
)

AIRLINES = [
    "emirates", "qatar airways", "qatar", "etihad", "turkish airlines", "turkish",
    "lufthansa", "swiss", "british airways", "air france", "klm", "iberia",
    "virgin atlantic", "singapore airlines", "cathay pacific", "japan airlines",
    "delta", "united", "american airlines", "jetblue", "alaska airlines",
    "air canada", "qantas", "spirit", "frontier", "ryanair", "easyjet",
    "ita airways", "aer lingus", "finnair", "austrian",
    # Named by clients of 9 Nov - 8 Dec 2026 and missing above (0.1 of the tracking list: 62 of the month's 70 chats
    # that named an airline kept none): "Korean air", "malaysia airlines", "Copa", and the spellings typed
    # ("ethihad", "Cathy pacific"). Only the full name where the short one is a word or a place ("Hawaiian
    # Airlines", "Aegean Airlines", "Ethiopian Airlines").
    "korean air", "asiana", "eva air", "air india", "malaysia airlines", "thai airways", "vietnam airlines",
    "philippine airlines", "saudia", "oman air", "gulf air", "royal jordanian", "ethiopian airlines",
    "kenya airways", "egyptair", "royal air maroc", "aeromexico", "latam", "avianca", "copa airlines", "copa",
    "air new zealand", "hawaiian airlines", "westjet", "icelandair", "aegean airlines", "lot polish airlines",
    "air europa", "brussels airlines", "condor", "el al", "starlux", "china airlines", "air china",
    "china southern", "china eastern", "cathay", "virgin australia", "fiji airways", "air tahiti nui",
    "porter airlines", "norse atlantic", "french bee", "air premia", "ethihad", "cathy pacific",
]
# The names above of more than one word, as places never read them (_without_airlines): "China Southern", "Virgin
# Australia", "Oman Air" (CodeRabbit #321), their words on one line: "China" at the end of a line and "Southern Europe"
# on the next are two places (CodeRabbit #321). Space within a line is any white space but a line break, as the airline
# reading has it (_LINE_BREAK_RE, then _HORIZONTAL_SPACE_RE): "China Southern" with a no-break space between was the
# airline, and also a trip to China (CodeRabbit #321).
_AIRLINE_WORDS_RE = re.compile(
    r"\b(?:" + "|".join(f"{_LINE_SPACE}+".join(re.escape(w) for w in a.split())
                        for a in sorted(AIRLINES, key=len, reverse=True) if " " in a) + r")\b", re.I)
# ... blanked with the words after them that an airline's name takes (_AIRLINE_NAMED_RE): "China Southern Airlines" goes
# whole, so the suffix rule never reads the word before the blank as the name's: "From Miami China Southern Airlines"
# keeps Miami (CodeRabbit #321).
_AIRLINE_WORDS_BLANKED_RE = re.compile(
    _AIRLINE_WORDS_RE.pattern + rf"(?:{_LINE_SPACE}+(?:airways|airlines|air{_LINE_SPACE}+lines)\b)?", re.I)
# Names that are words or a person's name in any other case: only as the airline writes them ("ANA", never "Ana
# Monroy", the name a client typed; "TAP", never "tap the button").
_AIRLINES_AS_WRITTEN = ("ANA", "TAP", "SAS")
# How a name is shown on the lead when its words in title case are not how the airline writes it.
_AIRLINE_DISPLAY = {
    "klm": "KLM", "jetblue": "JetBlue", "easyjet": "easyJet", "ita airways": "ITA Airways", "eva air": "EVA Air",
    "latam": "LATAM", "el al": "EL AL", "egyptair": "EgyptAir", "westjet": "WestJet", "starlux": "STARLUX",
    "lot polish airlines": "LOT Polish Airlines", "ethihad": "Etihad", "cathy pacific": "Cathay Pacific",
    "cathay": "Cathay Pacific",
}
# "no Lufthansa", "No air Canada.": a refusal said right before the names (a plain "no" further back refuses nothing:
# "No, I need two seats on Delta").
_AIRLINE_NO_RE = re.compile(r"\bno\s*$", re.I)
# A refusal that heads the list after a colon: "Airlines to avoid: Spirit", "Never: Spirit, Frontier". It ends the
# words before the colon, so "no more than 20 hours: United, first" (ending in "hours") refuses nothing (CodeRabbit
# #321).
_AIRLINE_AVOID_HEADING_RE = re.compile(
    r"\b(?:never|avoid|not|hate|refuse|worst|exclud\w*|except|don'?t\s+want|no)\s*:\s*$", re.I)
AIRLINE_AVOID_RE = re.compile(
    r"\b(never|avoid|hate|not|no more|anything but|refuse|worst)\b", re.I
)
# "prefer", and "preferably", "preferred" (#3969: "preferably with Qatar Airways or Singapore Airlines" kept none).
# "interested in": "Yes; interested in Delta One quote shown on your website".
AIRLINE_LOVE_RE = re.compile(
    r"\b(prefer\w*|love|like|always fly|fly with|loyal|miles with|favou?rite|interested\s+in)\b", re.I
)
# "Used to" right before a word of a wish tells of a wish past, not one now: "We used to fly with Delta", "I used to
# always fly Emirates" (CodeRabbit #321); also with adverbs in a row between ("We used to almost always fly with Delta")
# or "be" or "have" ("We used to be loyal to Delta", "I used to have miles with Delta") (CodeRabbit #321), or a word of
# a wish and its "to": in "We used to prefer to fly with Delta" both "prefer" and "fly with" are of the habit past
# (CodeRabbit #321), as is the wish in "We used to want to fly with Delta" (CodeRabbit #321), and the plan in "We used
# to plan to fly with Delta", which asked for Delta, while "We plan to fly with Delta" does (CodeRabbit #321, round 49).
# So is a wish said as a noun after "have" or "be", with its article and an adjective or two: "We used to have a
# preference for Delta" asked for Delta, while "We have a preference for Delta" does (CodeRabbit #321, round 52).
_AIRLINE_WISH_BETWEEN = (r"(?:almost|nearly|always|really|just|only|usually|mostly|often|generally|normally|typically"
                         r"|basically|frequently|regularly|be|have|prefer\w*|love|like|want|plan|intend|hope|wish|to"
                         r"|a|an|the|real|strong|clear|definite|big|huge|great|slight|some)")
_AIRLINE_USED_TO_RE = re.compile(rf"\bused\s+to\s+(?:{_AIRLINE_WISH_BETWEEN}\s+){{0,4}}$", re.I)
# How far back from a word of a wish its "used to" is looked for: "used to" and four of the words above take less.
_USED_TO_REACH = 120
# "Did" and its subject, in a question ("did we") or after it, the past said with weight ("we did"): of a flight had or a
# booking held (_AIRLINE_HAD_RE), and of a word of a wish (_AIRLINE_DID_ASKED_RE) (CodeRabbit #321).
# The subject after "did" is a pronoun, or a possessive or "the" and up to three words: "Did my travel agent book
# Emirates?" asks of a booking held, as "Did my wife book Emirates?" does, where the subject read was "my travel"
# (CodeRabbit #321). None of the words joins a clause or is a verb of the flight or of a wish: "I did my research and
# like Emirates" wishes.
_AIRLINE_DID_NOUN = r"(?!(?:and|or|but|so|then|now|to|book\w*|fly\w*|reserv\w*|prefer\w*|want\w*|like|love)\b)[\w’'-]+"
_AIRLINE_DID_SUBJECT = (rf"(?:did\s+(?:we|i|you|they|he|she|(?:my|our|your|his|her|their|the)\s+{_AIRLINE_DID_NOUN}"
                        rf"(?:\s+{_AIRLINE_DID_NOUN}){{0,2}})"
                        r"|(?:we|i|you|they|he|she)\s+did)")
# The adverbs said after "did" and its subject, up to three in a row, in both: "Did you ever really fly with Emirates?"
# tells of a flight had, as "Did you ever fly with Emirates?" does (CodeRabbit #321).
_AIRLINE_DID_ADVERBS = r"(?:\s+(?:last|already|ever|actually|originally|first|just|really)){0,3}"
# ... nor a word of a wish asked with "did" and its subject, or said after them, as a flight had is (_AIRLINE_HAD_RE):
# "When did we fly with Emirates?", "Did you ever fly with Emirates?" and "We did fly with Delta" tell of a flight had,
# while "Can we fly with Emirates?" asks for one (CodeRabbit #321); also with the words "used to" takes between
# (_AIRLINE_WISH_BETWEEN): in "Did you prefer to fly with Delta?" both "prefer" and "fly with" are asked of the past,
# where "fly with" alone was read as a wish now (CodeRabbit #321).
_AIRLINE_DID_ASKED_RE = re.compile(
    rf"\b{_AIRLINE_DID_SUBJECT}{_AIRLINE_DID_ADVERBS}(?:\s+{_AIRLINE_WISH_BETWEEN}){{0,4}}\s+$", re.I)


def _wish_now(text: str, start: int, end: int) -> bool:
    """A word of a wish from `start` to `end` (AIRLINE_LOVE_RE) that no "used to" puts in the past (_AIRLINE_USED_TO_RE),
    nor a "did" asks of a flight had (_AIRLINE_DID_ASKED_RE). Both are looked for back from the word, past `start` too:
    in "We used to almost always fly business class with Delta" the words before the names that are read for a wish
    hold "always fly" but not "used to" (CodeRabbit #321)."""
    return any(not _AIRLINE_USED_TO_RE.search(text, max(0, start + m.start() - _USED_TO_REACH), start + m.start())
               and not _AIRLINE_DID_ASKED_RE.search(text, max(0, start + m.start() - _USED_TO_REACH), start + m.start())
               for m in AIRLINE_LOVE_RE.finditer(text[start:end]))


def _airline_alternative(name: str) -> str:
    """One airline's name as a pattern: its words with spaces or tabs between them, on one line, as the places read
    them (_AIRLINE_WORDS_RE): "China" at a line's end and "Southern Europe" on the next are no airline (CodeRabbit
    #321); and none of the places and words that share it ("United States", "United Arab Emirates", "the Swiss Alps")."""
    words = r"[ \t]+".join(re.escape(w) for w in name.split())
    if name == "united":
        return words + r"(?!\s+(?:states|kingdom|arab|nations))"
    if name == "emirates":
        return r"(?<!arab\s)" + words
    if name == "swiss":
        return words + r"(?!\s+(?:alps|francs?|citizens?|passports?|banks?|cheese))"
    return words


# Each airline named, by its longest name first ("Qatar Airways" before "Qatar"), as a whole word ("Ana" is no part
# of "Canada", "SAS" of "Kansas").
_AIRLINE_NAME_RE = re.compile(
    r"\b(?:" + "|".join(_airline_alternative(a) for a in sorted(AIRLINES, key=len, reverse=True))
    + "|" + "|".join(f"(?-i:{a})" for a in _AIRLINES_AS_WRITTEN) + r")\b",
    re.I,
)
# Airlines said together: "Qatar Airways or Singapore Airlines", "Emirates, Qatar", "BA/Iberia", "KLM, Turkish, Air
# Canada, or British Airways".
_AIRLINE_JOIN_RE = re.compile(
    r"\s*(?:,\s*(?:or|and)\b|,|/|&|\bor\b|\band\b)\s*(?:(?:maybe|perhaps|also)\s+)?$", re.I)
# ... also with a carrier's preposition said again after "or" or "and", when one came right before the list, the same
# word or another: "I don't want to fly on Emirates or on Qatar" and "... on Emirates or with Qatar" refuse both, "with
# Emirates or with Qatar" asks for both, while "I won't fly Spirit and please book Delta" stays two requests
# (_airline_lists) (CodeRabbit #321). "Through" is one of them, as the cues read it: "I don't want to book through
# Emirates or through Qatar" refuses both (CodeRabbit #321).
_AIRLINE_JOIN_AGAIN_RE = re.compile(
    r"\s*,?\s*\b(?:or|and)\s+(?:(?:maybe|perhaps|also)\s+)?(on|with|by|via|through)\s+$", re.I)
_AIRLINE_PREPOSITION_BEFORE_RE = re.compile(r"\b(on|with|by|via|through)\s+$", re.I)
# ... or with a flight's verb right before the list, the airline its object: "I don't want to fly Emirates or with
# Qatar" refuses both, the direct object and the preposition's alike (CodeRabbit #321).
_AIRLINE_VERB_BEFORE_RE = re.compile(r"\b(?:fly(?:ing)?|book(?:ing)?|reserv(?:e|ing)|tak(?:e|ing))\s+$", re.I)
# A wish said after the names: "Qatar Airways or Singapore Airlines preferred", "… if possible".
_AIRLINE_LOVE_AFTER_RE = re.compile(
    r"\s*(?:(?:are|is|would\s+be)\s+)?(?:preferred|preferably|ideally|if\s+possible|please"
    r"|(?:are|is)\s+(?:my|our)\s+(?:favou?rites?|preference|first\s+choice))\b",
    re.I,
)
# The airline asked for by the words right before it: "Fly Emirates", "Can I fly Alaska Airlines", "please book
# Emirates" (not "booked", a booking held), "please reserve Emirates" (not "reserved") (CodeRabbit #321), "tickets on
# Turkish Airlines from Miami", "cabin with Cathay Pacific", "via Cathay Pacific or American Airlines", "I usually fly
# through Copa", "options for United Airlines", "pricing on Qatar", "only Emirates", and "Please fly by Emirates", the
# "by" of the flight's carrier, while "I can't fly by Friday with Delta" stays neutral (CodeRabbit #321).
_AIRLINE_ASK_BEFORE_RE = re.compile(
    r"\b(?:only|fly(?:ing)?(?:\s+by)?|book(?:ing)?|reserv(?:e|ing)|on|with|via|through"
    r"|(?:options?|quotes?|pric(?:e|es|ing)|fares?)\s+(?:for|on|with))\s*$",
    re.I,
)
# A request said negated right before the names is a refusal, never the wish its cue or its word alone would say: "I
# don't want to fly Emirates", "we won't fly with Spirit", "I dont like Delta" ("like" alone is a wish), "I didn't like
# Delta", "I don't love United", "I can't stand Spirit", "can't take United", and with up to four words of the trip
# between the verb and the names (_AIRLINE_TRIP_WORD): "I don't want to fly business class on Emirates", "I don't want
# to fly to New York in business class with Delta" (CodeRabbit #321). "Do not" reads as "don't" does, never as the
# bare "not" of a refusal ("Not United", AIRLINE_AVOID_RE). The negation is read in the names' part of the sentence,
# back to a comma, a "but", a "then", or an "and" that starts a new request (_AIRLINE_NEGATION_END_RE): "I can't fly
# tomorrow and want tickets on Emirates" asks for Emirates, while "I don't want to fly business and first class on
# Emirates" refuses it: that "and" joins two parts of the same trip, as the one in "We won't book and fly Emirates"
# joins two verbs. It must head the cue there: "I don't mind flying
# Emirates" and "I don't care which airline, maybe Emirates" refuse nothing, nor does one a comma ends ("I don't want to
# fly economy, Emirates is fine").
# With a word between that is not the trip's, the airline is neither refused nor asked for, whatever cue or word of a
# wish follows (_AIRLINE_NEGATED_VERB_RE): "I don't want to fly without Emirates" asks for it, "I can't fly next week
# on Emirates" refuses the week, "I don't want to take a risk with Spirit" and "I don't like flying with kids on
# Delta" say no wish.
# A word of the trip: its cabin ("in business class"), its kind ("a direct flight", "the red-eye"), "again", or the
# place it goes to or from, in one or two words that tell no time and refuse nothing ("to New York", not "to London
# without"); up to four of them joined by "and" or "or" are one ("business and first class", "economy or premium or
# business", "to Dubai and Abu Dhabi", "to Dubai and to Abu Dhabi or Doha"). A place word is no weekday or month, in
# full or short, no part of the day (noon and midnight too) and nothing that starts with a digit: "I can't fly to
# London Friday with Delta" limits the date and refuses nothing, as "I can't fly on Friday with Delta" does, and "I
# can't fly from noon to midnight with Delta" the time (CodeRabbit #321), as "I can't fly from dawn to dusk with Delta"
# does (CodeRabbit #321). Nor is a relative time ("early", "later", "soon", "now"): "I can't fly to London early with
# Delta" limits the time and refuses nothing, while "I can't fly to London with Delta" refuses Delta (CodeRabbit #321).
# "Sun" stays a place word, for Sun Valley and Sun City.
_AIRLINE_TIME_WORD = (r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?"
                      r"|sunday|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
                      r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|morning|afternoon|evening|night"
                      r"|weekend|noon|midnight|midday|dawn|dusk|daybreak|nightfall")
_AIRLINE_PLACE_WORD = (r"(?!(?:with|on|via|through|without|except|but|unless|than|if|not|no|in|at|by|before|after"
                       rf"|until|till|during|next|this|today|tomorrow|tonight|early|earlier|late|later|soon|sooner"
                       rf"|now|and|or|{_AIRLINE_TIME_WORD})\b)(?!\d)"
                       r"[\w’'-]+")
_AIRLINE_TRIP_KIND = (
    r"(?:in\s+)?(?:a|an|the|any|my|our|business|first|economy|premium|coach|class|cabin|flights?|tickets?|seats?"
    r"|trip|one[\s-]way|round[\s-]?trip|return|direct|non-?stop|connecting|overnight|red[\s-]?eye|again|anymore)"
)
_AIRLINE_TRIP_PLACES = rf"{_AIRLINE_PLACE_WORD}(?:\s+{_AIRLINE_PLACE_WORD})?"
_AIRLINE_TRIP_TO = r"(?:to|from|into)\s+"
_AIRLINE_TRIP_WORD = (
    rf"(?:{_AIRLINE_TRIP_KIND}(?:\s+(?:and|or)\s+{_AIRLINE_TRIP_KIND}){{0,3}}"
    rf"|{_AIRLINE_TRIP_TO}{_AIRLINE_TRIP_PLACES}(?:\s+(?:and|or)\s+(?:{_AIRLINE_TRIP_TO})?{_AIRLINE_TRIP_PLACES}){{0,3}})"
)
_AIRLINE_NOT = (r"\b(?:don[’']?t|do\s+not|doesn[’']?t|does\s+not|won[’']?t|will\s+not|wouldn[’']?t|would\s+not"
                r"|can[’']?t|cannot|can\s+not)\s+")
# "Did not" refuses only a wish ("I didn't like Delta"): "I didn't fly Delta last time" tells of a flight, and is no
# request either.
_AIRLINE_DID_NOT = r"\b(?:didn[’']?t|did\s+not)\s+"
# Adverbs that keep the negation whole, any number in a row: "I do not really want to fly Emirates", "I won't ever fly
# Spirit", "I don't really ever want to fly Emirates" refuse (CodeRabbit #321).
_AIRLINE_NOT_KEPT = r"(?:(?:really|actually|even|ever|particularly|truly|honestly)\s+)*"
# ... and with them those that soften it, read only by the check that refuses nothing: "I don't necessarily want to fly
# Emirates", "I don't always fly Delta", "I don't really necessarily want to fly Emirates" neither refuse nor ask
# (CodeRabbit #321).
_AIRLINE_NOT_SOFT = (r"(?:(?:really|actually|even|ever|particularly|truly|honestly|necessarily|always|just|exactly"
                     r"|quite)\s+)*")
# "wanna" is "want to"; "be" before a verb is the future said as a plan, and "be able to" the same as "can": "I don't
# wanna fly Emirates", "We won't be flying with Spirit", "We won't be able to fly Emirates" refuse (CodeRabbit #321).
_AIRLINE_NEGATED_WISH = r"(?:want|wanna|wish|like|love|prefer|plan|stand)"
_AIRLINE_BE = r"(?:be\s+(?:able\s+to\s+)?)?"
# "Reserve" books as "book" does: "I will not reserve seats on Emirates" refuses, as "Please reserve seats on Emirates"
# asks (CodeRabbit #321).
_AIRLINE_NEGATED_FLY = r"(?:fly|flying|book|booking|reserve|reserving|take|taking|use|using)"
# A choice negated refuses as a flight negated does, with a flight verb after it or not: "I would not consider Spirit",
# "Please don't include Spirit", "We will not accept Frontier", "I do not need Delta", "I wouldn't recommend flying
# Spirit", "We won't go with Spirit" (CodeRabbit #321). "Need" before "to" says what is not required ("I don't need to
# fly Emirates"), and refuses nothing.
_AIRLINE_NEGATED_CHOICE = (r"(?:consider(?:ing)?|includ(?:e|ing)|accept(?:ing)?|need(?!\s+to\b)|trust|recommend(?:ing)?"
                           r"|choos(?:e|ing)|pick(?:ing)?|select(?:ing)?|go(?:ing)?(?:\s+for)?)")
_AIRLINE_NEGATED_DO = (rf"(?:{_AIRLINE_BE}(?:{_AIRLINE_NEGATED_CHOICE}(?:\s+{_AIRLINE_NEGATED_FLY})?"
                       rf"|{_AIRLINE_NEGATED_FLY}))")
# Two flight verbs joined by "and" or "or" are one, the negation holding for both: "We won't book and fly Emirates",
# "I don't want to fly or book Spirit" refuse, and so does "We won't book or ever fly with Spirit", with an adverb that
# keeps the negation whole before the second verb; one that softens it there refuses nothing ("We won't book or
# necessarily fly with Spirit") (CodeRabbit #321). So does "and then": "We won't book and then fly Emirates" refuses
# (CodeRabbit #321). Up to three verbs so joined are one, the middle one after a comma alone too: "We won't book or
# reserve or fly Emirates" and "We won't book, reserve or fly Emirates" refuse; on 6db7112 a third verb left the
# negation unread, and Emirates was neither refused nor asked for, or asked for (CodeRabbit #321).
_AIRLINE_JOINED_DO = rf"(?:\s*,\s*|\s+)(?:and|or)\s+(?:then\s+)?{_AIRLINE_NOT_KEPT}{_AIRLINE_NEGATED_DO}"
_AIRLINE_NEGATED_RE = re.compile(
    rf"(?:{_AIRLINE_NOT}{_AIRLINE_NOT_KEPT}(?:{_AIRLINE_NEGATED_WISH}\s+(?:to\s+)?)?"
    rf"|{_AIRLINE_DID_NOT}{_AIRLINE_NOT_KEPT}{_AIRLINE_NEGATED_WISH}\s+(?:to\s+)?)"
    rf"(?:{_AIRLINE_NEGATED_DO}(?:{_AIRLINE_JOINED_DO}"
    rf"|\s*,\s*{_AIRLINE_NOT_KEPT}{_AIRLINE_NEGATED_DO}(?={_AIRLINE_JOINED_DO})){{0,2}}"
    rf"\s+)?"
    rf"(?:{_AIRLINE_TRIP_WORD}\s+){{0,4}}?(?:(?:with|on|via|through|by)\s+)?$",
    re.I,
)
# A past dislike, "didn't like" with no "to" and verb after it: its names are refused ("I didn't like Delta"), but a
# flight verb joined after them is governed by the "didn't" alone and tells of the past, "I didn't like Delta or book
# United": United was not booked, and is not refused (CodeRabbit #321, round 48: the negation carried as a refusal of a
# flight, and United was refused). "I didn't want to fly Delta or book United" joins "book" to "fly", and refuses both
_AIRLINE_PAST_DISLIKE_RE = re.compile(
    rf"{_AIRLINE_DID_NOT}{_AIRLINE_NOT_KEPT}{_AIRLINE_NEGATED_WISH}\s+(?!to\b)"
    rf"(?:{_AIRLINE_TRIP_WORD}\s+){{0,4}}?(?:(?:with|on|via|through|by)\s+)?$",
    re.I,
)
_AIRLINE_NEGATED_VERB_RE = re.compile(
    rf"(?:{_AIRLINE_NOT}|{_AIRLINE_DID_NOT}){_AIRLINE_NOT_SOFT}(?:{_AIRLINE_NEGATED_WISH}|{_AIRLINE_NEGATED_DO})\b",
    re.I)
# ... and of those, the ones whose negation is whole, as _AIRLINE_NEGATED_RE reads it, with no adverb that softens it:
# a word not of the trip between the request and the names ("I can't fly on Friday with Delta") refuses nothing, but the
# negation goes on to a verb joined after the names, as it does past a time said after them: "I can't fly on Friday with
# Delta or book United" refuses United, as "I can't fly with Delta on Friday or book United" does, while "I won't
# necessarily fly Delta or book United" refuses nothing (CodeRabbit #321)
_AIRLINE_NEGATED_WHOLE_VERB_RE = re.compile(
    rf"(?:{_AIRLINE_NOT}{_AIRLINE_NOT_KEPT}(?:{_AIRLINE_NEGATED_WISH}|{_AIRLINE_NEGATED_DO})"
    rf"|{_AIRLINE_DID_NOT}{_AIRLINE_NOT_KEPT}{_AIRLINE_NEGATED_WISH})\b", re.I)
# The negations a negated request reads (_AIRLINE_NEGATED_RE, _AIRLINE_NEGATED_VERB_RE), "did not" with them: their
# "not" is never the bare one of a refusal (_refused_in_words). "Do not" reads as "don't" does, whatever verb follows:
# the request reads the verbs of a wish, a flight and a choice, and a negation before another verb refuses nothing, in
# either form: "It does not matter, Emirates or Qatar", "I do not have a preference, maybe Emirates", "I do not see
# Emirates on your site" (CodeRabbit #321).
_AIRLINE_NOT_RE = re.compile(rf"{_AIRLINE_NOT}|{_AIRLINE_DID_NOT}", re.I)
# The words that start a new request after an "and": a wish, with its subject or not ("and want tickets on Emirates",
# "and I am interested in Emirates", "and I wanna fly Emirates"), a choice or a flight said with its own subject or
# modal, as a plan too ("and I'd prefer Delta", "and would rather fly Qatar", "and will be flying with Emirates",
# "and I'll be booking Emirates", "and I'll be able to fly Qatar"), with its own subject and "can" or "could" ("I
# can't fly tomorrow and I can book Emirates", "and we could fly Qatar"), or
# a request made of the agent ("and please book Emirates", "and kindly find us Qatar", "and could you book Emirates",
# "and let's fly Qatar"), each after a "then" too ("and then I want Emirates", "and then please fly Emirates"). A bare
# flight verb is no new request: the negation before the "and" holds for it, as in "We won't book and fly Emirates" and
# "We won't book and then fly Emirates", and so does a bare "be flying" or "can fly" (CodeRabbit #321). A "now" before
# the wish or its subject starts one as a "then" does: "I can't fly tomorrow and now prefer Emirates", "... and now I
# prefer Emirates", "... and I now prefer Emirates" ask for Emirates, while "We won't book and now fly Emirates" asks
# for nothing: a bare flight verb starts no request (CodeRabbit #321).
_AIRLINE_REQUEST_WISH = r"(?:want|wanna|wish|like|love|prefer|need|(?:am\s+|are\s+)?interested\s+in)"
_AIRLINE_REQUEST_VERB = (rf"(?:{_AIRLINE_REQUEST_WISH}|fly|flying|book|booking|reserve|reserving|take|choose|pick|go|get"
                         r"|rather)")
_AIRLINE_REQUEST_SUBJECT = r"(?:i|we|i[’']d|we[’']d|i[’']ll|we[’']ll|i[’']m|we[’']re)"
_AIRLINE_REQUEST_AUX = r"(?:(?:would|will|do|can|could|really|also|just|rather|now)\s+)*"
_AIRLINE_REQUEST_OF_AGENT = r"(?:please|kindly|(?:can|could|would|will)\s+you|let[’']s|let\s+(?:us|me))"
_AIRLINE_NEW_REQUEST = (
    rf"(?:(?:then|now)\s+)?(?:(?:{_AIRLINE_REQUEST_SUBJECT}\s+{_AIRLINE_REQUEST_AUX}{_AIRLINE_BE}{_AIRLINE_REQUEST_VERB}"
    rf"|(?:(?:really|also|just|now)\s+)*(?:would|will|do|rather)\s+{_AIRLINE_REQUEST_AUX}{_AIRLINE_BE}"
    rf"{_AIRLINE_REQUEST_VERB}"
    rf"|(?:(?:really|also|just|now)\s+)*{_AIRLINE_REQUEST_WISH}"
    rf"|(?:(?:then|also|just|instead)\s+)?{_AIRLINE_REQUEST_OF_AGENT}))\b"
)
# A "then" right after "and" or "or" ends nothing of its own, as the negated request reads two verbs joined by either
# (_AIRLINE_NEGATED_RE): "We won't book or then fly Emirates" refuses, as "We won't book and then fly Emirates" does
# (CodeRabbit #321). Nor does a comma before such an "and" or "or" and a bare flight verb: "We won't book, or fly
# Emirates" refuses, while "We won't book, but please fly Emirates" asks (CodeRabbit #321); an adverb before that verb
# that softens the negation keeps the comma's clause too, so the negation is read and refuses nothing (the soft
# adverbs, _AIRLINE_NOT_SOFT): "We won't book, or really ever necessarily fly with Spirit" neither refuses nor asks, as
# without the comma (CodeRabbit #321). The "and" ends the
# negation only before a new request (CodeRabbit #321), and so does a "so": "I can't fly tomorrow so please book
# Emirates for Friday" asks for Emirates, while "I can't fly tomorrow on Emirates" refuses nothing and asks for nothing
# (CodeRabbit #321). A colon or a period inside a time said in figures ends nothing: "5:30", "17:30", "5.30", the first
# period of "p.m." and its last before the sentence goes on in lower case. "I can't fly at 5:30 PM with Delta" refuses
# the time and asks for nothing, as "at 5 PM" does; on 6db7112 the colon ended the negation, and "with Delta" asked
# for Delta. "Airlines to avoid: Delta" keeps its colon (CodeRabbit #321).
# A negation with its own subject after "and", "or" or "so" starts a clause of its own, and ends the one before: "I
# can't fly tomorrow and I won't necessarily book Delta or fly United" reads "I won't necessarily book" alone, which
# refuses nothing, where the "can't fly" before it went on to "or fly United", and United was refused (CodeRabbit
# #321). "We won't book and fly Emirates", with no subject after the "and", is one negated request, as before.
_AIRLINE_NEW_SUBJECT = r"(?:i|we|you|they|he|she)"
_CLOCK_MARK = (r"(?!(?<=\d)[.:]\d)(?!(?<=\d[ap])\.m)(?!(?<=\d\s[ap])\.m)"
               r"(?!(?<=\d[ap]\.m)\.\s+(?-i:[a-z]))(?!(?<=\d\s[ap]\.m)\.\s+(?-i:[a-z]))")
# ... and a comma inside a date, before its year, is the date's own: matched as such (the group "date") and passed over,
# so "I can't fly on December 20, 2027 with Delta or book United" refuses the date and asks for nothing, where the
# comma ended the negation and "with Delta" asked for Delta (CodeRabbit #321, round 46). "I can't fly tomorrow, please
# book Delta" still ends it at the comma. So is the period of a month written short before its day, "Dec. 20": it ended
# the negation, and "I can't fly on Dec. 20 with Delta or book United" asked for Delta (CodeRabbit #321, round 47); a
# period after the whole date still ends the sentence
_AIRLINE_NEGATION_END_RE = re.compile(
    rf"(?P<date>(?:\d(?:st|nd|rd|th)?|\b(?:{_MONTH_PAT})\.?),\s*(?:19|20)\d{{2}}\b"
    rf"|\b(?:{_MONTH_PAT})\.(?=\s+(?:the\s+)?\d))"
    rf"|{_CLOCK_MARK}[.:]|[!?;()\n]|,(?!\s*(?:and|or)\s+(?:then\s+)?{_AIRLINE_NOT_SOFT}{_AIRLINE_NEGATED_DO}\b)"
    rf"(?!\s*{_AIRLINE_NOT_SOFT}{_AIRLINE_NEGATED_DO}(?:\s*,\s*|\s+)(?:and|or)\s+(?:then\s+)?{_AIRLINE_NOT_SOFT}"
    rf"{_AIRLINE_NEGATED_DO}\b)"
    rf"|\s[-–—]\s|[—–]|\bbut\b|(?<!\band\s)(?<!\bor\s)\bthen\b"
    rf"|\b(?:and|so)\s+(?={_AIRLINE_NEW_REQUEST})"
    rf"|\b(?:and|or|so)\s+(?=(?:(?:then|now)\s+)?{_AIRLINE_NEW_SUBJECT}\s+(?:{_AIRLINE_NOT}|{_AIRLINE_DID_NOT}))", re.I)
# A question about the airline, not for it: "What baggage allowance comes with Emirates?", "How is the food on
# Qatar?". Asked with a question word, ended by "?" or left without one (_asks_about), with no word of a request before
# the names and no price asked after them: the cue before them ("with", "on") then names what is asked about. After the names only a price asks
# for the flight ("What does a flight on Emirates cost?"): in "What baggage allowance comes with Emirates flights?"
# the flights are the airline's, not asked for. The words of a request ask for a flight: to fly or book one, a
# ticket, a fare, a price, a quote, an option, what is available or left, "how much", "how about", a want; and the
# flights a "what" or "which" asks for ("What flights do you have on Emirates?", "Which business class flights on
# Qatar are cheapest?"). Never what a flight has or how it is: "How many seats are on Emirates?", "How long are
# flights on Emirates?", "How are the seats on Qatar?", "How much legroom is on Emirates?" ask about the airline. A
# request put as a question stays one: "Can I fly Alaska Airlines?", "What's the price on Qatar?", "How much is
# business class on Qatar?", "How about Qatar?"; and a sentence that starts with a question word but asks nothing
# ("What I want is Emirates") is read as before (CodeRabbit #321).
_AIRLINE_QUESTION_WORD_RE = re.compile(
    r"\s*(?:(?:hi|hello|hey|ok(?:ay)?|so|and|also|but|btw|please)\W+)*(?:what|which|how|why|where|when|who|whose)\b",
    re.I,
)
# A question that starts with its verb asks about the airline when it names one of its services before the names: "Do
# you get Wi-Fi with Emirates?", "Is there Wi-Fi on Qatar?", "Are there lounges with Emirates?", "Does the food on
# Emirates taste good?". Without such a word it can ask for a flight ("Can I fly Alaska Airlines?", "Do you have
# flights on Emirates?", "Could you check Qatar?"), and is read as before (CodeRabbit #321).
_AIRLINE_AUX_QUESTION_RE = re.compile(
    r"\s*(?:(?:hi|hello|hey|ok(?:ay)?|so|and|also|but|btw|please)\W+)*"
    r"(?:do|does|did|is|are|was|were|can|could|will|would|should|has|have)\b",
    re.I,
)
_AIRLINE_SERVICE_RE = re.compile(
    r"\b(?:wi[-\u2010\u2011]?fi|internet|lounges?|baggage|luggage|bags?|food|meals?|drinks?|menus?|leg\s?room|beds?"
    r"|lie[-\u2010\u2011]?flat"
    r"|entertainment|amenit(?:y|ies)|showers?|pajamas|power\s+outlets?|chargers?)\b",
    re.I,
)
# The words after an airline's name that the names do not take, "Air Lines" among them ("Delta Air Lines": the name
# read is "Delta"): every pattern that reads on past the names reads past them alike, a service, a flight, a word of
# a request or a verb of the names' own (CodeRabbit #321).
_AIRLINE_TAIL = r"(?:air\s+lines|airlines?|airways)"
# A bare flight verb after a list refused by a negated request, joined to it by "and" or "or", keeps the negation, as
# two verbs joined so do (_AIRLINE_NEGATED_RE): "I won't fly Spirit or book Delta" refuses both, as "I won't fly Spirit
# or Delta" does, while a new request ends it (_AIRLINE_NEGATION_END_RE): "I won't fly Spirit and please book Delta"
# asks for Delta. An adverb that softens the negation there refuses nothing, as before the first verb (CodeRabbit #321).
# A comma before "and" or "or" joins the verb with a space after it or none, as the negation's end reads it
# (_AIRLINE_NEGATION_END_RE): "I won't fly Spirit,or book Delta" refuses both (CodeRabbit #321). So does an "again" or
# an "anymore" after the names, which ends no negation: "I won't fly Spirit again or book Delta" refuses both, as
# "I won't fly Spirit or book Delta" does, while "I won't fly Spirit again and please book Delta" asks for Delta
# (CodeRabbit #321).
_AIRLINE_AGAIN = r"(?:(?:ever\s+)?again|any\s?more)"
_AIRLINE_COORDINATED_KEPT_RE, _AIRLINE_COORDINATED_SOFT_RE = (re.compile(
    rf"(?:\s+{_AIRLINE_TAIL})?(?:\s+{_AIRLINE_AGAIN})?(?:\s*,\s*|\s+)(?:and|or)\s+(?:then\s+)?{adverbs}"
    rf"{_AIRLINE_NEGATED_DO}\s+"
    rf"(?:{_AIRLINE_TRIP_WORD}\s+){{0,4}}?(?:(?:with|on|via|through|by)\s+)?", re.I)
    for adverbs in (_AIRLINE_NOT_KEPT, _AIRLINE_NOT_SOFT))
# ... and after a time said with the names a negated request refused, the next names joined by "and", "or" or a comma
# alone, a preposition before them or none, are the same refusal's: "I can't fly with Delta on Friday or with United"
# refuses United, and "... or with United on Saturday" refuses neither, each at its date, where the time ended the list
# and United was asked for (CodeRabbit #321, round 50). A new request still ends it: "... and please book United", and
# so do names with a verb of their own (_AIRLINE_OWN_VERB_RE): "... and United is fine".
_AIRLINE_JOINED_AFTER_TIME_RE = re.compile(
    r"(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+)(?:(?:with|on|via|through|by)\s+)?", re.I)
# A time said right after the names a negated request reads limits the trip's date, as one said before them does
# (_AIRLINE_TIME_WORD, _AIRLINE_PLACE_WORD): "I can't fly with Delta on Friday" refuses nothing, as "I can't fly on
# Friday with Delta" does, and so do "... this Friday", "... in December", "... on the 5th", "... tomorrow"; "I can't
# fly with Delta" refuses Delta, as does "I can't fly with Delta next time", which tells no date, and a refusal in
# words stays one with a time after it, "No Delta on Friday" (CodeRabbit #321). So do "early" and "later" after the
# names, as before them: "I can't fly with Delta early" refuses nothing, as "I can't fly early with Delta" does
# (_AIRLINE_PLACE_WORD) (CodeRabbit #321). The time is read whole, each of its words ("on Friday morning", "on the 5th",
# "later this week"), so the words after it are read where it ends (_extract_airline_preferences) (CodeRabbit #321).
# A range of dates is a time as well, "I can't fly with Delta from Monday to Friday", as it is before the names
# (CodeRabbit #321). A date in figures ends with its last letter or figure, never at a sentence's end: "on 12/20. Or fly
# United instead." leaves the period to end the sentence, and the negation with it (CodeRabbit #321). A day said with
# its month is read with it, either way round, "on December 20", "on Dec 20th", "on the 20th of December": read to the
# month alone, "20" was read as the next words, and "I can't fly with Delta on December 20 or book United" asked for
# United (CodeRabbit #321). A time in figures takes its "am" or "pm" ("at 5 pm", "at 5 p.m.", "at 5:30 PM"), the
# period of "p.m." left to end the sentence: read to the figure alone, "pm" was read as the next words, and "I can't fly
# with Delta at 5 pm or book United" asked for United (CodeRabbit #321). That period is the time's own when the words
# go on in lower case, as it is to the end of a negation (_CLOCK_MARK): left, ". or book United" read as a new request,
# and "I can't fly with Delta at 5 p.m. or book United" asked for United (CodeRabbit #321). A time said with "am" or
# "pm" right after its figures is read as one, before any other run of figures and letters: "5p.m." was read to
# "5p.m" as such a run, the period left, and "I can't fly with Delta at 5p.m. or book United" asked for United
# (CodeRabbit #321, round 43). A date's year is read with it, "on December 20, 2027", "in December 2027", the period
# after it left to end the sentence: read to the day, ", 2027 or book " was read as the next words, and "I can't fly
# with Delta on December 20, 2027 or book United" asked for United (CodeRabbit #321, round 45).
_AIRLINE_CLOCK = r"\d{1,2}(?:[:.]\d{2})?\s?[ap]\.?m\b(?:\.(?=\s+(?-i:[a-z])))?"
# ... a month written short with its period before the day, "Dec. 20", read to the day: read to "Dec", "20 or book"
# was read as the next words, and "I can't fly with Delta on Dec. 20 or book United" asked for United (CodeRabbit
# #321, round 47)
_AIRLINE_WHEN = (rf"(?:{_AIRLINE_TIME_WORD})\b(?:\.(?=\s+(?:the\s+)?\d))?(?:\s+(?:the\s+)?\d{{1,2}}(?:st|nd|rd|th)?\b)?"
                 r"(?:,?\s+(?:19|20)\d{2}\b)?")
# ... and "Sun", short for Sunday, after a word that heads a day ("on", "by", "before", "after", "until", "till",
# "through"), unless a name in capitals follows it ("on Sun Valley"): "I can't fly with Delta on Sun" refused Delta,
# where "on Sunday" limits the date (CodeRabbit #321, round 51). Never after "to", "from", "in" or "at", which head a
# place as often ("to sun valley"), and it stays out of the time words above, a place word for Sun Valley and Sun City
_AIRLINE_SUN = r"(?:on|by|before|after|until|till|through)\s+sun\b(?!\s+(?-i:[A-Z]))"
# A date said with "this" or "next" after the word that heads it is read whole, "until next Friday", "by this weekend",
# "before next week", as it is alone: read to "until", "next Friday or book" was taken for the words before the verb,
# and "I can't fly with Delta until next Friday or book United" refused Delta and asked for United, where "... until
# Friday or book United" refuses United (CodeRabbit #321, round 52)
_AIRLINE_RELATIVE_WHEN = rf"(?:this|next)\s+(?:{_AIRLINE_WHEN}|(?:week|month|year)\b)"
_AIRLINE_TIME_PHRASE = (
    rf"(?:{_AIRLINE_SUN}|(?:on|in|at|by|before|after|until|till|during|from|to|through)\s+(?:the\s+)?"
    rf"(?:{_AIRLINE_RELATIVE_WHEN}|{_AIRLINE_WHEN}|{_AIRLINE_CLOCK}"
    rf"|\d(?:[\w/.:’'-]*\w)?(?: ?[ap]\.?m\b(?:\.(?=\s+(?-i:[a-z])))?)?(?:\s+of\s+{_AIRLINE_WHEN})?)"
    rf"|{_AIRLINE_RELATIVE_WHEN}|(?:today|tomorrow|tonight|(?:right\s+)?now)\b"
    rf"|(?:early|earlier|late|later|soon|sooner)\b|{_AIRLINE_WHEN})")
# ... and times joined to it, by a comma, "and" or "or": "I can't fly with Delta on Friday or Saturday or book United"
# refuses United, as "... on Friday or book United" does, where the time was read to "Friday" and "or Saturday or book"
# was taken for the words before the verb, the negation lost (CodeRabbit #321, round 49). A sentence's end after them
# still ends it: "... on Friday or Saturday. Book United" asks for United.
_AIRLINE_TIME_AFTER_RE = re.compile(
    rf"(?:\s+{_AIRLINE_TAIL})?(?:\s+flights?)?(?:\s+{_AIRLINE_TIME_PHRASE})+"
    rf"(?:(?:\s*,\s*(?:(?:and|or)\s+)?|\s+(?:and|or)\s+){_AIRLINE_TIME_PHRASE}(?:\s+{_AIRLINE_TIME_PHRASE})*)*", re.I)
# The cabins' names, read before a service (_SERVICE_OF_NAMES_RE, _SERVICE_QUALIFIER_RE) and between two of them
# (_CABIN_BEFORE_AND_RE)
_CABIN_WORD = r"(?:business|first|economy|coach|premium|biz)"
# A service said right after the names, as theirs: "Emirates lounge access", "Qatar's Wi-Fi". In a question the words
# of a request before the names then ask for the service: "Can I book Emirates lounge access?" asks about lounge
# access, while "Can I book Emirates and get Wi-Fi?" asks for the flight (_asks_about) (CodeRabbit #321). So does
# "Please book Delta Air Lines lounge access" (_AIRLINE_TAIL) (CodeRabbit #321).
# ... also with a cabin, or "in-flight", between the names and the service: "Please book Emirates business class lounge
# access" books the lounge, while "Please book Emirates business class with lounge access" asks for Emirates
# (CodeRabbit #321). So does "airport": "Can I book Emirates airport lounge access?" asks about the lounge, and "I
# don't want to book Emirates airport lounge access" refuses it, not Emirates, while "Can I book Emirates with airport
# lounge access?" asks for Emirates (CodeRabbit #321, round 45).
_SERVICE_OF_NAMES_RE = re.compile(
    rf"(?:[’']s)?(?:\s+{_AIRLINE_TAIL})?"
    rf"(?:\s+(?:in[\s-]?flight|airport|{_CABIN_WORD}(?:[\s-]+{_CABIN_WORD})*(?:[\s-]+class)?))?"
    rf"\s+{_AIRLINE_SERVICE_RE.pattern}", re.I)
_AIRLINE_PRICE = r"fares?|quotes?|pric(?:e|es|ing)|costs?"
# "reserve" asks as "book" does: "How do I reserve Emirates?" asks for Emirates; "reserved" and "reservation" tell of a
# booking held, and stay out (CodeRabbit #321). So does a question whether there are flights, seats or fares: "Do you
# have flights with Wi-Fi on Emirates?" asks for Emirates, as "Do you have flights on Emirates with Wi-Fi?" does, while
# "Does the ticket include Wi-Fi on Emirates?" and "Do the flights have Wi-Fi on Emirates?" ask about the Wi-Fi
# (CodeRabbit #321, round 51)
_AIRLINE_HAVE_FLIGHTS = (r"(?:have|has|got|(?:are|is)\s+there)\s+(?:(?:any|an?|some)\s+)?"
                         r"(?:(?!(?:the|this|that|its|their|your|our|my)\b)[\w-]+\s+)?(?:flights?|seats?|fares?)")
_AIRLINE_REQUEST_WORD_RE = re.compile(
    rf"\b(?:fly|flying|book\w*|reserv(?:e|es|ing)|tickets?|{_AIRLINE_PRICE}|options?|availab\w*|left|remaining|deals?"
    rf"|offers?|{_AIRLINE_HAVE_FLIGHTS}"
    r"|(?:how|what)\s+about|want\w*|need\w*|looking|interested|prefer\w*|only"
    r"|how\s+much(?!\s+(?:leg\s?room|room|space|baggage|luggage|bags?|weight|time)\b)"
    r"|(?:what|which)\s+(?:(?!(?:is|are|was|were|do|does|did|the|an?|of|kinds?|sorts?|types?)\b)[\w’'-]+\s+){0,3}?"
    r"flights?)\b",
    re.I,
)
_AIRLINE_PRICE_RE = re.compile(rf"\b(?:{_AIRLINE_PRICE})\b", re.I)
# The words of a request that a question about a service says of that service, when it names the service before any
# flight, ticket, seat, fare or cabin: "Is Wi-Fi available on Emirates?", "Does Wi-Fi cost extra on Emirates?", "Do
# they offer Wi-Fi on Emirates?". Named after a flight or a cabin, they ask for it: "Is business class available on
# Emirates?", "Is business class with Wi-Fi available on Emirates?" (CodeRabbit #321). A cabin said right before the
# service is the service's, not a cabin asked for (_SERVICE_QUALIFIER_RE): "Is business class Wi-Fi available on
# Emirates?" asks about the Wi-Fi (CodeRabbit #321).
_AIRLINE_SERVICE_TERM_RE = re.compile(r"availab\w*|costs?|pric(?:e|es|ing)|options?|offers?|how\s+much", re.I)
_AIRLINE_FLIGHT_WORDS = r"(?:flights?|tickets?|seats?|fares?|cabins?|business|first|economy|coach|premium|biz)"
_AIRLINE_FLIGHT_WORD_RE = re.compile(rf"\b{_AIRLINE_FLIGHT_WORDS}\b", re.I)
# A service word said of the seats, a cabin or the flight right after it, as what they are: "lie-flat seats" are seats,
# so "Can I book Emirates lie-flat seats?" asks for a flight on Emirates, as "Can I book Emirates seats?" does, while
# "Can I book Emirates lounge access?" asks about the lounge (_asks_about) (CodeRabbit #321).
_SERVICE_OF_FLIGHT_RE = re.compile(rf"[\s\-\u2010\u2011]+{_AIRLINE_FLIGHT_WORDS}\b", re.I)
# ... only a service that can be what the seats or the flight are: "Emirates lounge seats" are the lounge's seats, so
# "Can I book Emirates lounge seats?" asks about the lounge, while "Can I book Emirates Wi-Fi flights?" asks for a
# flight (CodeRabbit #321).
_FLIGHT_SERVICE_RE = re.compile(
    r"\b(?:wi[-\u2010\u2011]?fi|internet|leg\s?room|beds?|lie[-\u2010\u2011]?flat|power\s+outlets?)$", re.I)
# A flight asked for right after the service, joined to it, with up to three words between: the service's own ("lounge
# access", "baggage allowance"), or another service joined to it ("lounge access and Wi-Fi and a flight"): "Can I book
# Emirates lounge access and a flight?" asks for the flight on Emirates, as "Can I book lounge access and a flight on
# Emirates?" does, while "Can I book Emirates lounge access?" and "... lounge access and Wi-Fi?" ask about the services
# (_service_of_names) (CodeRabbit #321).
_FLIGHT_AFTER_SERVICE_RE = re.compile(
    rf"(?:\s+[\w\u2019'-]+){{0,3}}?(?:\s*,)?\s+(?:and|plus|&)\s+(?:also\s+)?"
    rf"(?:(?:a|an|the|my|our|some|one|two|round[\s-]?trip|one[\s-]way|return|direct|non-?stop)\s+){{0,3}}"
    rf"{_AIRLINE_FLIGHT_WORDS}\b", re.I)
# ... and the carrier that flight is said on, right after it: "Can I book Emirates lounge access and a flight on Qatar?"
# books the lounge on Emirates and asks for the flight on Qatar; on 79e910e the joined flight was Emirates's, and the
# first wish stood (_service_of_names) (CodeRabbit #321). The name itself is read by _AIRLINE_NAME_RE.
_FLIGHT_CARRIER_RE = re.compile(r"(?:\s+[\w\u2019'-]+){0,2}?\s+(?:on|with|via|through|by)\s+(?:the\s+)?", re.I)
# A flight, ticket, seat, fare or cabin said as what holds a service, before "include", "come with", "have", "offer" or
# "provide" and the service: "Does the ticket include Wi-Fi on Emirates?" asks what the ticket includes, not for a
# ticket, while "Do you have tickets on Emirates with Wi-Fi?" asks for tickets (_service_own) (CodeRabbit #321).
_AIRLINE_HOLDS = r"(?:includes?|included|including|comes?\s+with|has|have|offers?|provides?)"
# ... also with an adverb before the verb: "Does the ticket on Emirates also include Wi-Fi?" (CodeRabbit #321)
_HOLDS_ADVERB = r"(?:\s+(?:also|still|really|actually|even|usually|always|typically|normally|generally|already))?"
_SERVICE_HOLDER_RE = re.compile(
    rf"\b{_AIRLINE_FLIGHT_WORDS}(?:[\s-]+(?:{_AIRLINE_FLIGHT_WORDS}|class))*{_HOLDS_ADVERB}\s+{_AIRLINE_HOLDS}\b"
    rf"(?=(?:\s+[\w’'-]+){{0,2}}?\s+{_AIRLINE_SERVICE_RE.pattern})", re.I)
# ... read as _service_own reads it: the run of flight words once, then the words that hold the service after it; the
# pattern above stays as what the two give together (tests/test_airline_wishes.py compares them) (CodeRabbit #321)
_SERVICE_HOLDER_RUN_RE = re.compile(rf"\b{_AIRLINE_FLIGHT_WORDS}\b(?:[\s-]+(?:{_AIRLINE_FLIGHT_WORDS}|class)\b)*", re.I)
_SERVICE_HOLDER_TAIL_RE = re.compile(
    rf"{_HOLDS_ADVERB}\s+{_AIRLINE_HOLDS}\b(?=(?:\s+[\w’'-]+){{0,2}}?\s+{_AIRLINE_SERVICE_RE.pattern})", re.I)
# ... and a flight said after "for", as what a service, or anything booked, is for: "Can I book lounge access for my
# flight on Emirates?" books the lounge for a flight the client has, and asks for no flight, while "Can I book lounge
# access and a flight on Emirates?" asks for one; on 79e910e the flight after "for" dropped the lounge's booking, and
# Emirates was asked for (_service_own, _booked_services) (CodeRabbit #321). Up to two words come before the flight's,
# none of them "and", "or" or "plus", which join another thing booked. A "for" that a verb of a search governs is that
# verb's, not the service's: "Can I book lounge access and look for a flight on Emirates?" asks for the flight, where
# its "for a flight" was read as the lounge's, and Emirates was asked for nothing (CodeRabbit #321). So is one "ask"
# governs: "Please book lounge access and ask for a flight on Emirates" asks for the flight (CodeRabbit #321, round
# 44). A month written short with its period is one word of the two: "for my Dec. 20 flight" is a flight the lounge is
# for, as "for my Dec 20 flight" is (CodeRabbit #321, round 48: the period ended the words, and Emirates was asked for).
# So is a time with its periods, "5 p.m.": "for my 5 p.m. flight" is a flight the lounge is for, as "for my 5 pm
# flight" is, where Emirates was asked for (CodeRabbit #321, round 51)
_SERVICE_FOR_FLIGHT_RE = re.compile(
    r"(?<!\blook\s)(?<!\blooks\s)(?<!\blooking\s)(?<!\bsearch\s)(?<!\bsearching\s)(?<!\bshop\s)(?<!\bshopping\s)"
    r"(?<!\bhunt\s)(?<!\bhunting\s)(?<!\bask\s)(?<!\basks\s)(?<!\basking\s)"
    r"\bfor\s+(?:(?:a|an|the|my|our|your|his|her|their|this|that|each|every)\s+)?"
    rf"(?:(?!(?:and|or|plus)\b)(?:\b(?:{_MONTH_PAT})\.(?=\s+(?:the\s+)?\d)|\d{{1,2}}(?:[:.]\d\d)?\s?[ap]\.m\."
    rf"|[\w’'-]+)\s+){{0,2}}?"
    rf"{_AIRLINE_FLIGHT_WORDS}\b"
    rf"(?:[\s-]+(?:{_AIRLINE_FLIGHT_WORDS}|class)\b)*", re.I)
# ... and when the airline's names stand between the two, the words that hold the service follow the names: "Does the
# ticket on Emirates include Wi-Fi?", "Does a business class seat on Qatar come with lounge access?" ask what the
# ticket and the seat include (_asks_about) (CodeRabbit #321).
_HOLDS_AFTER_NAMES_RE = re.compile(
    rf"(?:\s+{_AIRLINE_TAIL})?{_HOLDS_ADVERB}\s+{_AIRLINE_HOLDS}\b"
    rf"(?=(?:\s+[\w’'-]+){{0,2}}?\s+{_AIRLINE_SERVICE_RE.pattern})", re.I)
# ... unless the words before the ticket, seat or flight ask to get it, by "can I get" and the like or by a request made
# now (_AIRLINE_REQUEST_NOW_RE): "Can I get a ticket on Emirates including Wi-Fi?" asks for Emirates, while "Does the
# ticket on Emirates include Wi-Fi?" and "Do I get a ticket on Emirates including Wi-Fi?" ask what the ticket includes
# (_gets_flight) (CodeRabbit #321).
_AIRLINE_GET_RE = re.compile(
    r"\b(?:can|could|may)\s+(?:i|we)\s+(?:(?:please|also|just|still)\s+)?(?:get|book|buy|have|reserve|purchase)\b",
    re.I)
# The flight a question about a service is asked of, not one asked for: "Does Wi-Fi work when flying on Emirates?", "Is
# the food good while we're flying with Qatar?" (_asks_about), while "Can I fly on Emirates and get Wi-Fi?" asks for the
# flight (CodeRabbit #321).
_WHEN_FLYING_RE = re.compile(
    r"\b(?:when|while|whilst)\s+(?:(?:i|we|you|they)(?:[’']re|[’']m|\s+are|\s+am)?\s+)?(?:fly|flying|travell?ing)\b",
    re.I)
# A booking whose object is the service, in a question about it: "Can I book lounge access on Emirates?", "Do we need
# to book extra baggage on Qatar?", "Can I book the lounge with Emirates?" book the service, not a flight on the
# airline, when no flight, ticket, seat, fare or cabin comes after the service (_asks_about); "Can I book Emirates with
# lounge access?" and "Can I book lounge access and a flight on Emirates?" ask for the flight (CodeRabbit #321). So does
# a booking of checked baggage: "Can I book checked baggage on Emirates?" books the bags, "Can I book checked baggage
# and a flight on Emirates?" the flight too (CodeRabbit #321). "Reserve" books as "book" does: "Can I reserve lounge
# access on Emirates?" reserves the lounge (CodeRabbit #321). "Prefer to" before the booking is its, as "want to" is:
# "I'd prefer to book lounge access on Emirates" books the lounge, where "prefer" alone was read as a request of its
# own (CodeRabbit #321). A cabin of two words before the service is read whole, as the names' service reads it
# (_SERVICE_OF_NAMES_RE): "Can I book premium economy lounge access on Emirates?" books the lounge, where it asked for
# Emirates as "Can I book business lounge access on Emirates?" did not (CodeRabbit #321, round 49). So are "airport" and
# "in-flight", as there: "Can I book airport lounge access on Emirates?" books the lounge, where "book" was read as a
# request for a flight on Emirates (CodeRabbit #321, round 50).
_BOOKS_SERVICE_RE = re.compile(
    r"\b(?:(?:want\w*|need\w*|like|prefer\w*)\s+to\s+)?(?:book\w*|reserv(?:e|es|ing))\s+"
    r"(?:(?:a|an|the|some|extra|additional|more|our|my|checked|excess|hold|carry[\s-]?on)\s+)*"
    rf"(?:(?:in[\s-]?flight|airport|{_CABIN_WORD}(?:[\s-]+{_CABIN_WORD})*(?:[\s-]+class)?)\s+)?"
    rf"(?={_AIRLINE_SERVICE_RE.pattern})", re.I)
# A preference whose object is the service, in a question about it: "Do you prefer the food on Qatar?" asks which
# food is liked, not for a flight on Qatar, as "Do you like the food on Qatar?" does (CodeRabbit #321).
_PREFERS_SERVICE_RE = re.compile(
    r"\bprefer(?:s|red|ring)?\s+(?:(?:a|an|the|some|their|its|your)\s+)*"
    rf"(?={_AIRLINE_SERVICE_RE.pattern})", re.I)


# A flight asked of the agent for the client beside the booking, "put me on", "get us on": "Please book lounge access
# and put me on Emirates" asks for Emirates, as "... and book Emirates" does, while "Please book lounge access on
# Emirates" books the lounge (_books_service) (CodeRabbit #321).
_AIRLINE_PUT_ON_RE = re.compile(r"\b(?:put|get|switch|move)\s+(?:me|us|them|him|her)\s+(?:on|onto|with|to)\b", re.I)


# A booking of something that is no flight, a hotel or a car: its "book" asks for no flight. "Please book a hotel and
# book lounge access on Emirates" books the lounge, where that "book" was read as a request beside it, and Emirates
# was asked for (_books_service) (CodeRabbit #321)
_BOOKS_NON_FLIGHT_RE = re.compile(
    r"\b(?:book\w*|reserv(?:e|es|ing))\s+(?:(?:a|an|the|some|our|my|two|three|four|nice|cheap|good)\s+)*"
    r"(?:hotels?|rooms?|(?:rental\s+)?cars?|car\s+rentals?|transfers?|taxis?|cabs?|shuttles?|tours?|excursions?"
    r"|cruises?|trains?|villas?|apartments?|(?:travel\s+)?insurance|visas?|restaurants?|tables?)\b", re.I)


def _books_service(text: str, start: int) -> bool:
    """Whether the words of a request before the airlines named at `start`, back to the sentence's start, all book a
    service, no flight, ticket, seat, fare or cabin after it (_BOOKS_SERVICE_RE), as the question's do (_asks_about):
    "Please book lounge access on Emirates" and "I'd like to book lounge access on Emirates" book the lounge, while
    "Please book lounge access and a flight on Emirates" and "Please book lounge access and book Emirates" ask for the
    airline too (CodeRabbit #321). The words of a request are read beside the bookings once each (_outside), the
    bookings found with one scan of the services (_booked_services) (CodeRabbit #321), and so is a flight asked of the
    agent for the client (_AIRLINE_PUT_ON_RE): "Please book lounge access and put me on Emirates" asks for Emirates; on
    89099c1 it asked for nothing (CodeRabbit #321). A booking of what is no flight holds its words too
    (_BOOKS_NON_FLIGHT_RE): "Please book a hotel and book lounge access on Emirates" books the two, no flight
    (CodeRabbit #321). Only the words of a request after the last booking of a service govern the airline named after
    it: "Please book a flight to Paris and book lounge access on Emirates" books the lounge on Emirates, the flight
    to Paris an earlier request of its own; its "book" asked for Emirates (CodeRabbit #321, round 47). The period of a
    month written short before its day is no sentence's end (_month_period): "Please book lounge access for my Dec. 20
    flight on Emirates" books the lounge, where the sentence read from "20" lost the booking and asked for Emirates
    (CodeRabbit #321, round 48)."""
    starts = _sentence_starts(text, 0, start)
    before = text[starts[-1] if starts else 0:start]
    own = _booked_services(before, (_BOOKS_SERVICE_RE,))
    if not own:
        return False
    held = own + [m.span() for m in _BOOKS_NON_FLIGHT_RE.finditer(before)]
    last = max(a for a, _ in own)
    return (next((m for m in _outside(_AIRLINE_REQUEST_WORD_RE.finditer(before), held) if m.start() > last), None)
            is None and next((m for m in _outside(_AIRLINE_PUT_ON_RE.finditer(before), held) if m.start() > last),
                             None) is None)


_DAY_AFTER_RE = re.compile(r"\s+(?:the\s+)?\d")


def _month_period(text: str, at: int) -> bool:
    """Whether the period at `at` is that of a month written short before its day, "Dec. 20", "Sept. the 5th": the
    abbreviation's, not a sentence's end. The word before it is a month's name (MONTH_NAMES), whole."""
    word = at
    while word > 0 and text[word - 1].isalpha():
        word -= 1
    return (word == 0 or not text[word - 1].isalnum()) and text[word:at].lower() in MONTH_NAMES and bool(
        _DAY_AFTER_RE.match(text, at + 1))


# The marks of a time in figures that end no sentence, as they end no negation (_CLOCK_MARK): the period between its
# figures ("5.30"), those of "a.m." and "p.m." ("5 p.m.", "5p.m."), and the last of them when the words go on in lower
# case: "We flew at 5 p.m. with Delta" told of a flight, where the sentence read from "with" asked for Delta. A period
# after it with a new sentence in capitals still ends it: "We flew at 5 p.m. Please book Delta" (CodeRabbit #321,
# round 50)
_CLOCK_PERIOD_RE = re.compile(r"(?<=\d)\.\d|(?<=\d[ap])\.m|(?<=\d\s[ap])\.m"
                              r"|(?<=\d[ap]\.m)\.\s+(?-i:[a-z])|(?<=\d\s[ap]\.m)\.\s+(?-i:[a-z])", re.I)


def _no_sentence_end(text: str, mark) -> bool:
    """Whether the sentence's end `mark` (_SENTENCE_END_RE) is a period that ends none: a month's before its day
    (_month_period), or a time's (_CLOCK_PERIOD_RE)."""
    return mark.group() == "." and (_month_period(text, mark.start())
                                    or _CLOCK_PERIOD_RE.match(text, mark.start()) is not None)


def _sentence_starts(text: str, start: int, end: int) -> list:
    """Where the sentences from `start` to `end` start: after each sentence's end (_SENTENCE_END_RE), save the period of
    a month written short before its day (_month_period), which ends none. Read so by the booking of a service
    (_books_service), the question about the names and its service (_asks_about, _asks_about_service) and the words
    before the names (_extract_airline_preferences): "Does the ticket for Dec. 20 on Emirates include Wi-Fi?" asked for
    Emirates, its question read from "20", while "... for Dec 20 ..." asked about the ticket; and "I flew on Dec. 20
    with Emirates" asked for Emirates, its "flew" left behind (CodeRabbit #321, round 49). Nor does a time's period
    (_CLOCK_PERIOD_RE): "We flew at 5 p.m. with Delta" (CodeRabbit #321, round 50)."""
    return [m.end() for m in _SENTENCE_END_RE.finditer(text, start, end) if not _no_sentence_end(text, m)]


def _sentence_end(text: str, at: int):
    """The first sentence's end from `at` (_SENTENCE_END_RE), save a month's period before its day (_sentence_starts);
    None when the sentence runs to the text's end. A period after the whole date still ends it: "Dec. 20. On
    Emirates"."""
    return next((m for m in _SENTENCE_END_RE.finditer(text, at) if not _no_sentence_end(text, m)), None)


def _booked_services(before: str, patterns) -> list:
    """The spans in `before` where one of `patterns` books (or prefers) a service with no flight, ticket, seat, fare or
    cabin after it, save one that belongs to a service (_flight_word): those that end after the last such word. That
    word is found once for the whole of `before`, the services' spans read once (_service_own): read from each match's
    end, as _flight_word read them, they cost a scan of the rest of the question per match, the square of their number
    in a question of many separate bookings of a lounge (CodeRabbit #321). The spans read from a match's end are those
    read from the start that start there or after: none starts before it and reaches past it, as a match ends with the
    words of a booking ("book", "a", "extra" and the like) right before the service, none of which is a cabin or flight
    word, nor a verb that holds a service (tests/test_airline_wishes.py compares the two)."""
    last = None
    for m in _outside(_AIRLINE_FLIGHT_WORD_RE.finditer(before), _service_own(before, 0, len(before))):
        last = m.start()
    return [m.span() for pattern in patterns for m in pattern.finditer(before) if last is None or last < m.end()]


def _service_own(text: str, start: int, end: int) -> list:
    """The spans from `start` to `end` that belong to a service: a cabin said as its own (_SERVICE_QUALIFIER_RE), a
    flight, ticket, seat, fare or cabin said as what holds it (_SERVICE_HOLDER_RE), or a flight said as what it is for
    (_SERVICE_FOR_FLIGHT_RE). Each run of cabin words, or of
    flight words, is read once whole, then what follows it (_SERVICE_QUALIFIER_RUN_RE, _SERVICE_HOLDER_RUN_RE): the
    patterns read from each word of a run to its end, so a long run cost a pass per word (CodeRabbit #321). The spans
    are those the patterns give: a word inside a run ends it no sooner, since no service word, verb or adverb that
    follows one is a cabin or a flight word, and "business class Wi-Fi" is the service's, "business class with Wi-Fi"
    not."""
    return [(m.start(), tail.end()) for runs, after in ((_SERVICE_QUALIFIER_RUN_RE, _SERVICE_QUALIFIER_TAIL_RE),
                                                       (_SERVICE_HOLDER_RUN_RE, _SERVICE_HOLDER_TAIL_RE))
            for m in runs.finditer(text, start, end) for tail in [after.match(text, m.end(), end)] if tail] \
        + [m.span() for m in _SERVICE_FOR_FLIGHT_RE.finditer(text, start, end)]


def _outside(words, spans):
    """The words of `words` (matches, in the order of their starts) that start in none of `spans` ((start, end)
    pairs), one at a time: the spans in the order of their starts, each read once, beside the words, the furthest end of
    those that start at or before a word telling whether one holds it. Read for each word, the spans cost the number of
    words times theirs: a question of many separate phrases of what a ticket includes (CodeRabbit #321), or of many
    separate bookings of a lounge (CodeRabbit #321)."""
    ordered = iter(sorted(spans))
    reach, upcoming = -1, next(ordered, None)
    for m in words:
        while upcoming is not None and upcoming[0] <= m.start():
            reach = max(reach, upcoming[1])
            upcoming = next(ordered, None)
        if m.start() >= reach:
            yield m


def _first_outside(words, spans):
    """The first of `words` that starts in none of `spans` (_outside); None when every one does."""
    return next(_outside(words, spans), None)


def _flight_word(text: str, start: int, end: int):
    """The first word of a flight, a ticket, a seat, a fare or a cabin (_AIRLINE_FLIGHT_WORD_RE) from `start` to `end`,
    save one that belongs to a service (_service_own)."""
    return _first_outside(_AIRLINE_FLIGHT_WORD_RE.finditer(text, start, end), _service_own(text, start, end))


# A request whose verb checks the flight rather than gets it: "check", "see", "look" (_gets_flight).
_AIRLINE_CHECKS_RE = re.compile(r"\b(?:check|see|look)$", re.I)


def _gets_flight(before: str) -> bool:
    """Whether the words before the airlines ask to get the flight, ticket, seat, fare or cabin they name (_flight_word),
    before it: "can I get" and the like (_AIRLINE_GET_RE), or a request made now (_AIRLINE_REQUEST_NOW_RE) whose verb
    gets it. One whose verb checks it (_AIRLINE_CHECKS_RE) asks what it holds, as "Does the ticket on Emirates include
    Wi-Fi?" does: "Could you check the ticket on Emirates includes Wi-Fi?", while "Could you get me a ticket on
    Emirates including Wi-Fi?" asks for the ticket (CodeRabbit #321)."""
    flight = _flight_word(before, 0, len(before))
    return flight is not None and bool(
        _AIRLINE_GET_RE.search(before, 0, flight.start())
        or any(not _AIRLINE_CHECKS_RE.search(m.group())
               for m in _AIRLINE_REQUEST_NOW_RE.finditer(before, 0, flight.start())))


def _of_service(before: str) -> bool:
    """Whether the words before the airlines name a service (_AIRLINE_SERVICE_RE) before any flight, ticket, seat,
    fare or cabin that is not the service's own (_flight_word): the question's words of availability and price are
    then said of the service (_AIRLINE_SERVICE_TERM_RE)."""
    service = _AIRLINE_SERVICE_RE.search(before)
    if service is None:
        return False
    flight = _flight_word(before, 0, len(before))
    return flight is None or service.start() < flight.start()


# The word after a question word that makes its sentence a clause, not a question, when no "?" ends it: a subject or a
# determiner of one ("When we travel...", "Where our family goes...", "What a flight with Emirates.") (_asks_about).
_AIRLINE_UNASKED_RE = re.compile(
    r"\s+(?:a|an|i|we|you|he|she|they|it|my|our|your|his|her|their|this|that|these|those)\b", re.I)
# ... unless the words around the names tell of a flight had or a booking held: "we flew with Delta last time", "I
# booked on Lufthansa and need to change it", "We flew with Delta One last time". Before the names, back to an "and",
# "but" or "then"; after them, to the clause's end, and through a clause hung on them ("Delta One, which we flew last
# time, was great"; "Delta One (we flew it last time)"): "We flew with Delta One last time and want United Polaris
# now" asks for United. "Was", "were" and "had" tell of the past, but not as the help of a wish: "I was wondering
# about flights on Delta", "we were hoping to fly Emirates", "had been looking at Qatar", "what I had in mind" ask
# for the airline. "Going" is that help only before "to": "we were going to fly Emirates" asks, "we were going on
# Delta One when the engine failed" tells of the flight (CodeRabbit #321). "Used to" tells of a habit past: "We used to
# book Emirates", "Delta One, which we used to fly, was great" (CodeRabbit #321). A "did" before its subject and the verb
# of a booking or a flight asks about one made: "When did we book Emirates?", "Did you book Emirates for us?", while
# "How do I book Emirates?" asks for the airline and "Why didn't you book Emirates?" says no "did" so (CodeRabbit #321);
# and so does a "did" after its subject, the past said with weight: "I did book Emirates", "We did fly with Delta",
# while "Please book Emirates" asks (CodeRabbit #321).
# For every airline only inferred to be asked for (CodeRabbit #321); a wish said in words ("prefer") stands.
_AIRLINE_WISH_ING = (r"(?:wondering|hoping|thinking|looking|planning|going\s+to|considering|interested|curious|told"
                     r"|trying|searching|checking|asking|wanting|wishing|leaning|about\s+to)")
# A cancellation or a refund made tells of a flight had ("our flight was cancelled", "Delta refunded us"); the words of
# a fare's terms do not: "refundable", "non-refundable", "cancellable", "cancelable", "free cancellation", "flexible
# cancellation", "the refund policy", "a cancellation fee". "Please book a refundable business class ticket on Emirates"
# asks for Emirates (CodeRabbit #321).
_AIRLINE_UNDONE = (r"(?<!\bfree\s)(?<!\bflexible\s)(?:cancel(?!l?ab)\w*|refund(?!ab)\w*)"
                   r"(?!\s+(?:polic(?:y|ies)|fees?|terms|rules|conditions|options?|protection|insurance"
                   r"|cover(?:age)?)\b)")
# "Reserved" tells of a booking held as "booked" does: "I reserved a ticket on Emirates" asks for nothing; after "a",
# "an" or "the" it is the seat's: "Can I get a reserved seat on Emirates?" asks (CodeRabbit #321), and so it is after a
# number, in figures or words, or "more", "extra" or "some": "Can I get two reserved seats on Emirates?" asks, while "I
# reserved two seats on Emirates" asks for nothing (CodeRabbit #321); "one" too: "Can I get one reserved seat on
# Emirates?" asks, while "I reserved one seat on Emirates" asks for nothing (CodeRabbit #321).
_AIRLINE_RESERVED = (r"(?<!\ba\s)(?<!\ban\s)(?<!\bthe\s)(?<!\d\s)(?<!\bone\s)(?<!\btwo\s)(?<!\bthree\s)(?<!\bfour\s)"
                     r"(?<!\bfive\s)(?<!\bsix\s)(?<!\bseven\s)(?<!\beight\s)(?<!\bnine\s)(?<!\bten\s)"
                     r"(?<!\bmore\s)(?<!\bextra\s)(?<!\bsome\s)reserved")
# A flight asked of the past with "did" is so with a word of a wish and its "to" before the verb too
# (_AIRLINE_WISH_BETWEEN): "Did you prefer to fly with Delta?" asks which airline was flown, as "Did you fly with
# Delta?" does, where the request read in "fly with" asked for Delta (CodeRabbit #321).
_AIRLINE_HAD_RE = re.compile(
    rf"\b(?:flew|flown|booked|ticketed|{_AIRLINE_RESERVED}|last\s+time|previously|{_AIRLINE_UNDONE}|delayed|lost|used\s+to"
    rf"|{_AIRLINE_DID_SUBJECT}{_AIRLINE_DID_ADVERBS}(?:\s+{_AIRLINE_WISH_BETWEEN}){{0,4}}"
    r"\s+(?:book|fly|take|reserve|travel|use|choose|pick)"
    rf"|(?:was|were)(?!\s+{_AIRLINE_WISH_ING}\b)|had(?!\s+(?:been\s+{_AIRLINE_WISH_ING}|in\s+mind)\b))\b",
    re.I)
_AIRLINE_HAD_BEFORE_END_RE = re.compile(r"\b(?:and|but|then)\b", re.I)
_AIRLINE_HAD_AFTER_END_RE = re.compile(r"[.!?;:,()\n]|\s[-–—]\s|[—–]|\b(?:and|but|then)\b", re.I)
# An "and" between two cabins' names joins them, as one flight's cabins: it ends no clause of a flight had, so "We flew
# business and first class with Delta" tells of a flight, while "We flew economy and now want business on Delta" asks
# (CodeRabbit #321).
_CABIN_BEFORE_AND_RE = re.compile(rf"\b{_CABIN_WORD}(?:[\s-]+class)?\s+$", re.I)
_CABIN_AFTER_AND_RE = re.compile(rf"and\s+{_CABIN_WORD}\b", re.I)
# So does an "and" between two places of the trip, after "to", "from" or "into", in one or two words each
# (_AIRLINE_TRIP_PLACES), the second followed by a word that joins it to the flight or by the clause's end: "We flew to
# Dubai and Abu Dhabi with Emirates" tells of a flight, while "We flew to Dubai and want to fly with Emirates" asks, a
# request after the "and" (_AIRLINE_NEW_REQUEST) being no place (CodeRabbit #321). Nor is an adverb, a verb, a modal
# or a subject, which starts a clause of its own: "We flew to Dubai and now fly on Emirates" asks (CodeRabbit #321).
# The second place may be followed by another of the route's words: "We flew to Paris and London from New York with
# Delta" tells of a flight (CodeRabbit #321).
_NOT_A_JOINED_PLACE = (r"(?:now|then|also|just|still|again|already|instead|currently|usually|always|never|often"
                       r"|only|really|fly|flies|flying|flew|flown|book\w*|travel\w*|go|goes|going|went|take|takes"
                       r"|taking|took|use|uses|using|want\w*|need\w*|prefer\w*|like|likes|love|loves|plan\w*|will"
                       r"|would|can|could|should|must|might|do|does|did|am|is|are|was|were|be|been|have|has|had|get"
                       r"|gets|got|i|we|you|they|he|she|it)")
_JOINED_PLACE_WORD = rf"(?!{_NOT_A_JOINED_PLACE}\b){_AIRLINE_PLACE_WORD}"
_PLACES_BEFORE_AND_RE = re.compile(rf"\b{_AIRLINE_TRIP_TO}{_AIRLINE_TRIP_PLACES}\s+$", re.I)
_PLACES_AFTER_AND_RE = re.compile(
    rf"and\s+(?!{_AIRLINE_NEW_REQUEST})(?:{_AIRLINE_TRIP_TO})?{_JOINED_PLACE_WORD}(?:\s+{_JOINED_PLACE_WORD})?"
    r"(?=\s+(?:with|on|via|through|in|by|and|or|to|from|into)\b|\s*(?:[.!?;:,()\n]|$))", re.I)
# A cabin, or "in-flight", said right before a service is the service's: "business class Wi-Fi", "premium economy
# meals", "the first-class lounge", "in-flight Wi-Fi" (_of_service) (CodeRabbit #321).
_SERVICE_QUALIFIER_RE = re.compile(
    rf"\b(?:in[\s-]?flight|{_CABIN_WORD}(?:[\s-]+{_CABIN_WORD})*(?:[\s-]+class)?)[\s-]+"
    rf"(?={_AIRLINE_SERVICE_RE.pattern})", re.I)
# ... read as _service_own reads it: the run of cabin words once, then the service right after it; the pattern above
# stays as what the two give together (tests/test_airline_wishes.py compares them) (CodeRabbit #321)
_SERVICE_QUALIFIER_RUN_RE = re.compile(
    rf"\b(?:in[\s-]?flight|{_CABIN_WORD}\b(?:[\s-]+{_CABIN_WORD}\b)*(?:[\s-]+class\b)?)", re.I)
_SERVICE_QUALIFIER_TAIL_RE = re.compile(rf"[\s-]+(?={_AIRLINE_SERVICE_RE.pattern})", re.I)


def _joins_cabins(text: str, at: int) -> bool:
    """Whether the "and" at `at` stands between two cabins' names ("business and first class")."""
    return bool(_CABIN_AFTER_AND_RE.match(text, at) and _CABIN_BEFORE_AND_RE.search(text[max(0, at - 40):at]))


def _joins_places(text: str, at: int, end: int) -> bool:
    """Whether the "and" at `at` stands between two places of the trip ("to Dubai and Abu Dhabi"), the second ending
    by `end`."""
    return bool(_PLACES_AFTER_AND_RE.match(text, at, end) and _PLACES_BEFORE_AND_RE.search(text[max(0, at - 60):at]))


def _clause_ends(pattern, text: str, start: int = 0, end: int | None = None):
    """The ends of clauses `pattern` finds from `start` to `end`, one at a time (a caller that needs the first stops
    there), save an "and" between two cabins' names or two places of the trip (CodeRabbit #321), and a period that ends
    no sentence (_no_sentence_end): "We flew on Dec. 20 from New York to London in business class with Delta" told of a
    flight, where its clause read from "20" lost "flew" and asked for Delta, while "We flew on Dec. 20. Please book
    Delta" still asks (CodeRabbit #321, round 51). Nor does an "and" that joins a second thing booked, a flight, a
    ticket, a seat or a fare (_AIRLINE_AND_OBJECT_RE): "Please book lounge access and a flight on Emirates for the same
    route we flew last time" asks for Emirates, its request read across the "and", and "We booked lounge access and a
    flight on Emirates" tells of a booking held (CodeRabbit #321, round 52)."""
    stop = len(text) if end is None else end
    return (m for m in pattern.finditer(text, start, stop)
            if not (_joins_cabins(text, m.start()) or _joins_places(text, m.start(), stop)
                    or _no_sentence_end(text, m) or _AIRLINE_AND_OBJECT_RE.match(text, m.start(), stop)))


# Where a request made now starts before the names: a flight or a booking asked of the agent ("please book", "could you
# find", "let's fly") or a wish said with its subject ("I want", "we'd like", "I'm looking for"). What is told before it
# says why the request is made, not of the flight asked for, so the words of a flight had are read from there on: "My
# flight was cancelled so please book a new business class ticket on Emirates" asks for Emirates, while "I'm looking at
# the flight we booked with Delta" still tells of a booking held (CodeRabbit #321). A "please" that asks no flight
# ("We flew, please note, with Delta") starts no request (CodeRabbit #321), nor does a check whether or if: "Please
# check whether Delta One was delayed" tells of a flight had (CodeRabbit #321). A question in the first person with
# "can", "could" or "may" asks as "please" does: "Can I book Emirates for the same route we flew last time?" asks for
# Emirates, while "We flew Emirates on the same route last time" tells of a flight (CodeRabbit #321). So does a question
# of how to, with "do" or "should": "How do I book Emirates for the same route we flew last time?" asks for Emirates,
# while "When did we book Emirates?" and "How did we book Emirates?" ask nothing (CodeRabbit #321, round 46).
_AIRLINE_REQUEST_OF_AGENT_VERB = (r"(?:book|find|get|reserve|search|look|check(?!\s+(?:whether|if)\b)|quote|price|show"
                                  r"|send|arrange|switch"
                                  r"|change|put|fly|go|choose|pick|take|see|help|give|add|use)")
_AIRLINE_REQUEST_NOW_RE = re.compile(
    rf"\b(?:(?:{_AIRLINE_REQUEST_OF_AGENT}|(?:can|could|may|how\s+(?:do|should))\s+(?:i|we))\s+"
    rf"(?:(?:also|just|then|now)\s+)?"
    rf"{_AIRLINE_REQUEST_OF_AGENT_VERB}"
    rf"|{_AIRLINE_REQUEST_SUBJECT}\s+(?:(?:would|will|do|really|also|just|am|are)\s+)*"
    rf"(?:{_AIRLINE_REQUEST_WISH}|looking|hoping|planning))\b", re.I)
# An "and" that joins a second thing the request books, a flight, a ticket, a seat or a fare, with its article and up to
# two words before it: "book lounge access and a flight on Emirates" (the request's scope, _extract_airline_preferences)
_AIRLINE_AND_OBJECT_RE = re.compile(
    rf"and\s+(?:a|an|the|another|some|our|my|two|three|four)\s+(?:[\w’'-]+\s+){{0,2}}?{_AIRLINE_FLIGHT_WORDS}\b", re.I)
# A clause hung on the names where the after part ends: ", which ...", ", that ...", "(...".
_AIRLINE_HUNG_RE = re.compile(r"(?:,\s*(?:which|that|who|where|when)\b|\()", re.I)
# In that clause only the words of a flight or a booking tell of the past: "which we flew last time", "(we were on it
# last month)", "which we were flying on when the engine failed". A "was" there tells of the airline, not of a flight:
# "Delta One, which was advertised on your site, is what I want" asks for Delta (CodeRabbit #321).
_AIRLINE_HUNG_HAD_RE = re.compile(
    rf"\b(?:flew|flown|booked|ticketed|{_AIRLINE_RESERVED}|last\s+time|previously|{_AIRLINE_UNDONE}|delayed|lost|used\s+to"
    r"|(?:we|i|they|he|she)\s+(?:was|were|had\s+been)\s+(?:on|aboard|flying|travell?ing|riding|sitting))\b", re.I)
# The airline asked for by the words right after it: "Turkish airlines only", "UNITED ONLY", "United, first then
# open to other airlines", "Delta One", "United Polaris", "Air France direct", "Air Canada is one option", "Turkish
# will be good", "TAP seems to be the frontrunner", "Delta would work".
_AIRLINE_ASK_AFTER_RE = re.compile(
    rf"(?:\s+{_AIRLINE_TAIL})?(?:"
    r"\s+only\b"
    r"|,?\s+first\b(?!\s+class)"
    r"|\s+(?:polaris|qsuites?)\b|\s+one\b(?!\s+(?:way|stop|of|or|ticket|adult|passenger|person|seat))"
    r"|\s+(?:direct|non-?stop)\b"
    r"|\s+(?:is|are|would\s+be|will\s+be|seems?\s+to\s+be)\s+(?:good|great|fine|ideal|nice|perfect|best|the\s+best"
    r"|my\s+choice|our\s+choice|one\s+option|an?\s+option|the\s+frontrunner)\b"
    # ... and "would work", "will work", as "would be fine" (CodeRabbit #321)
    r"|\s+(?:would|will)\s+work\b)",
    re.I,
)
# A booking of a flight on the airline with an article before the names: "Please book an Emirates flight", "book a
# Delta ticket", the flight, ticket, seat or fare right after the names (_AIRLINE_FLIGHT_AFTER_RE), while "Please book an
# Emirates lounge pass" books the pass (CodeRabbit #321); a cabin may come between, "Please book an Emirates business
# class ticket", "a Delta premium economy seat", while "an Emirates business class lounge pass" books the pass
# (CodeRabbit #321). So does a service the flight has, said between: "Can I book an Emirates Wi-Fi flight?" asks for the
# flight on Emirates, as "Can I book Emirates Wi-Fi flights?" does (_service_of_names), where "Wi-Fi" was read as what
# the booking named, and "I don't want to book an Emirates Wi-Fi flight" lost its refusal (CodeRabbit #321, round 50).
_AIRLINE_BOOK_A_RE = re.compile(r"\b(?:book(?:ing)?|reserv(?:e|ing))\s+(?:a|an|the)\s+$", re.I)
# A booking whose object is the names, an article or none between: "I'd like to book Emirates lounge access" books what
# the words after the names say, the lounge (_service_of_names) (CodeRabbit #321).
_AIRLINE_BOOKS_NAMES_RE = re.compile(r"\b(?:book\w*|reserv(?:e|es|ing))\s+(?:(?:a|an|the)\s+)?$", re.I)
# ... with the kind of flight said before it too, "direct", "nonstop", "one-way", "round-trip": "I don't want to book an
# Emirates direct flight" refuses Emirates, as "... an Emirates flight" does, where "direct" was read as what the
# booking named, and the refusal was lost; "an Emirates Palace suite" stays the suite's (CodeRabbit #321, round 52)
_AIRLINE_FLIGHT_AFTER_RE = re.compile(
    rf"(?:\s+{_AIRLINE_TAIL})?(?:\s+{_CABIN_WORD}(?:\s+{_CABIN_WORD})?(?:[\s-]+class)?)?"
    r"(?:\s+(?:direct|non[\s\-\u2010\u2011]?stop|one[\s\-\u2010\u2011]way|round[\s\-\u2010\u2011]trip))?"
    r"(?:\s+(?:wi[-\u2010\u2011]?fi|internet|leg\s?room|beds?|lie[-\u2010\u2011]?flat|power\s+outlets?)"
    r"[\s\-\u2010\u2011]+|\s+)(?:flights?|tickets?|seats?|fares?)\b", re.I)
# ... and a word right after the names, or after their cabin, that can be what the booking names instead: a word not
# of those that end the names' part or go on with the trip (_books_other) (CodeRabbit #321)
_AIRLINE_OBJECT_AFTER_RE = re.compile(
    rf"(?:\s+{_AIRLINE_TAIL})?(?:\s+{_CABIN_WORD}(?:\s+{_CABIN_WORD})?(?:[\s-]+class)?)?"
    r"\s+(?!(?:or|and|but|nor|again|any\s?more|ever|either|neither|please|this|next|last|on|in|at|for|with|to|from|by"
    r"|via|through|because|since|as|if|when|unless|until|till|before|after|so|then|too|instead|now|today|tomorrow"
    r"|tonight|anyway|though|is|are|was|were|be|it|i|we|you|they|which|that|who)\b)[^\W\d_]", re.I)
_SENTENCE_END_RE = re.compile(r"[.!?;\n]")
# Spaces and tabs in a row, read as one space by the airline reading (_extract_airline_preferences); a line's end stays.
_HORIZONTAL_SPACE_RE = re.compile(r"[^\S\n]+")
# ... every line break a message can hold read as "\n" first, as str.splitlines() reads them: CRLF, a lone CR, the
# Unicode line and paragraph separators; read as a space, "China\rSouthern Europe" gave the name China Southern
# (CodeRabbit #321)
_LINE_BREAK_RE = re.compile(r"\r\n?|[\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
# ... and any of them, "\n" among them (the carried negation, CodeRabbit #321)
_LINE_ANY_BREAK_RE = re.compile(r"[\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")


def _line_end(text: str, end: int) -> int:
    """Where the line of the names that end at `end` ends: the words after them that ask for them ("Delta only", "Delta
    preferred", "a Delta flight") are read up to there, as _books_other reads them. "I saw Delta", then "Only direct
    flights on Emirates" on a line of its own, asked for Delta, its "Only" read as said of Delta (CodeRabbit #321, round
    49)."""
    brk = _LINE_ANY_BREAK_RE.search(text, end)
    return brk.start() if brk else len(text)


def _time_after(text: str, end: int):
    """The time said right after the names that end at `end` (_AIRLINE_TIME_AFTER_RE), read on their line alone: a
    word of time on the next line starts something new there: "I won't fly Delta", then "Tomorrow please book United"
    on a line of its own, refuses Delta, where "Tomorrow" was read as the time of the refusal and Delta was refused at
    that time alone (CodeRabbit #321, round 43). "I won't fly Delta tomorrow" still refuses nothing."""
    brk = _LINE_ANY_BREAK_RE.search(text, end)
    return _AIRLINE_TIME_AFTER_RE.match(text, end, brk.start() if brk else len(text))
# A client names a few lists of airlines. Past these, a message says no preference worth reading, and reading each list
# in its sentence costs the square of the message's length: a 20,000-character Messenger message naming Delta 2,850
# times took 4.9 s (CodeRabbit #321).
_AIRLINE_LISTS_READ = 20
# ... and a few names in all: a list joined to its last name for the whole message ("Delta, Delta, Delta, ...") is
# read no further than these (CodeRabbit #321).
_AIRLINE_NAMES_READ = 60
# Where a clause ends inside a sentence. A refusal holds only to the next dash, colon or semicolon: "no more than 20
# hours - United, first then open to other airlines" refuses no airline.
_REFUSAL_END_RE = re.compile(r"[;:]|\s[-–—]\s|[—–]")
_CLAUSE_END_RE = re.compile(r"[.!?;:,()\n]|\s[-–—]\s|[—–]|\bbut\b", re.I)
# The words that leave a clause about the airlines alone: "United airline", "Air France direct", "Delta please".
_AIRLINE_CLAUSE_FILLER_RE = re.compile(
    r"\b(?:airlines?|airways|air\s+lines|please|pls|thanks?|thank\s+you|ok(?:ay)?|yes|yeah|yep|sure|maybe|perhaps"
    r"|ideally|direct|non-?stop|flights?|the|and|or|also|too)\b",
    re.I,
)

BUDGET_RE = re.compile(
    r"\b(?:budget|max|maximum|up to|no more than|around|about)\s*(?:is\s*)?"
    r"\$?\s*(\d[\d,]*(?:\.\d+)?)\s*(k\b)?", re.I
)
PRICE_SEEN_RE = re.compile(
    r"\b(?:saw|seen|found|quoted|quote of|priced at|listed at)\b[^.\n]{0,25}?"
    r"\$\s*(\d[\d,]*(?:\.\d+)?)\s*(k\b)?", re.I
)
CALL_TIME_RE = re.compile(
    r"\b(?:call|reach|phone|ring)\s+me\s+((?:after|before|around|at|in the|during)"
    r"\s+[\w:\. ]{1,20})", re.I
)
# How the client wants to be reached. In 3,255 chats the clients who said no
# were refusing calls, not contact: "text only", "email me the quotes",
# "I'll chat, don't want to talk". A consultant who calls anyway loses them.
# "I don't want" / "don't send me" in Spanish and Portuguese, before a channel: a withdrawal, never the wish.
_NO_WANT = (r"(?:no\s+(?:quiero|me\s+(?:manden|env[ií]en|mandes|escriban))|"
            r"n[aã]o\s+(?:quero|me\s+(?:mande|mandem|envie|enviem)))")

CONTACT_CHANNEL_RES: tuple[tuple[str, re.Pattern], ...] = (
    ("text", re.compile(
        r"\b(?:text(?:ing)?\s+only|only\s+(?:by\s+)?text|text\s+me|txt\s+me|sms\s+only"
        r"|only\s+sms|prefer\s+(?:a\s+)?text(?:ing|s)?|text\s+message\s+chats?"
        # "Best to text" answered to the email question (27 Nov), "text is best", "texting works better".
        r"|best\s+(?:to|by|via)\s+text|(?:a\s+)?text(?:ing)?\s+(?:is|works)\s+(?:best|better|easier)"
        r"|rather\s+(?:get\s+a\s+)?text"
        # Spanish, French, Portuguese (#3325: "mensaje de texto")
        r"|mensajes?\s+de\s+texto|(?:por|solo|s[oó]lo\s+por)\s+mensajes?|prefiero\s+(?:un\s+)?mensajes?"
        r"|escr[ií]b(?:eme|ame|anme)|m[aá]nd(?:ame|eme)\s+un\s+mensaje"
        r"|par\s+(?:message|sms|texto)|[ée]crivez[- ]moi|envoyez[- ]moi\s+un\s+(?:message|sms)"
        r"|mensage(?:m|ns)\s+de\s+texto|(?:por|s[oó]\s+por)\s+mensage(?:m|ns)|me\s+mande\s+(?:uma\s+)?mensagem)\b",
        re.I)),
    # WhatsApp, said in words ("on WhatsApp please", "por WhatsApp"); the button after the card says it
    # too (app.pipeline.card_buttons). A message app, not a call: turns_down_calls reads it so.
    ("whatsapp", re.compile(r"\bwhats\s*app\b", re.I)),
    ("email", re.compile(
        r"\b(?:e-?mail\s+only|only\s+(?:by\s+)?e-?mail|e-?mail\s+me|just\s+e-?mail"
        r"|best\s+(?:to|by|via)\s+e-?mail|(?:an\s+)?e-?mail\s+(?:is|works)\s+(?:best|better|easier)"
        r"|prefer\s+(?:an\s+)?e-?mail|(?:quotes?|options|fares|prices?)\s+(?:on|to|via|by)\s+(?:my\s+)?e-?mail"
        r"|(?:por|al)\s+correo(?:\s+electr[oó]nico)?|par\s+(?:e-?mail|courriel)|(?:por|pelo)\s+e-?mail)\b",
        re.I)),
    ("no calls", re.compile(
        r"\b(?:no\s+(?:phone\s+)?calls?|don'?t\s+call|do\s+not\s+call|please\s+don'?t\s+call"
        r"|can'?t\s+talk|cannot\s+talk|don'?t\s+want\s+to\s+talk|no\s+talking|stop\s+calling"
        r"|(?:don'?t|do\s+not|never)\s+(?:text|txt|sms)\s+(?:or|and|nor)\s+call"
        r"|no\s+me\s+llam(?:en|e|es)|(?:sin|no)\s+llamadas|no\s+puedo\s+hablar"
        r"|pas\s+d'appels?|ne\s+m'appelez\s+pas|n[aã]o\s+(?:me\s+)?ligue|sem\s+liga[cç](?:[aã]o|[oõ]es)"
        r"|n[aã]o\s+posso\s+falar)\b", re.I)),
    # A channel withdrawn: "Please don't text me", "stop texting me". It is a
    # wish of its own, not silence: the consultant must not text a client who
    # said so, and an earlier "text only" gives way to it (merge_contact_channel).
    # "don't text me", "don't text." — not "I don't text much". The bare "no
    # texts" / "no email" too, like "no calls" ("No calls, no texts, no email."),
    # but not "no texts from you yet": that is news, not a wish (CodeRabbit #255).
    ("no texts", re.compile(
        r"\b(?:(?:don'?t|do\s+not|never)\s+(?:(?:call|phone|ring)\s+(?:or|and|nor)\s+)?(?:text|txt|sms)"
        r"(?:\s+me\b|(?=\s*(?:[.,!?;]|$))|(?=\s+(?:or|and|nor)\s+(?:call|phone|ring)))"
        r"|stop\s+(?:texting|txting|sending\s+(?:me\s+)?(?:texts?|sms))|no\s+more\s+(?:texts?|sms)"
        r"|no\s+(?:texts?|txts?|sms|text\s+messages?)(?!\s+(?:from|yet)\b)"
        # Spanish, French, Portuguese: "No quiero mensajes de texto", "sin SMS", "pas de SMS",
        # "ne m'envoyez pas de message", "não quero mensagens", "sem SMS" (CodeRabbit #270).
        rf"|{_NO_WANT}\s+(?:mensajes?(?:\s+de\s+texto)?|sms|mensage(?:m|ns)(?:\s+de\s+texto)?)"
        r"|(?:sin|sem)\s+(?:mensajes?|sms|mensage(?:m|ns))|pas\s+de\s+(?:sms|messages?|textos?)"
        r"|ne\s+m'envoyez\s+pas\s+de\s+(?:sms|messages?))\b", re.I)),
    ("no email", re.compile(
        r"\b(?:(?:don'?t|do\s+not|never)\s+e-?mail(?:\s+me\b|(?=\s*(?:[.,!?;]|$)))"
        r"|stop\s+e-?mailing|no\s+more\s+e-?mails?|no\s+e-?mails?(?!\s+(?:from|yet)\b)"
        rf"|{_NO_WANT}\s+(?:correos?|e-?mails?)|(?:sin|sem)\s+(?:correos?|e-?mails?)"
        r"|pas\s+(?:d'e-?mails?|de\s+(?:courriels?|mails?|e-?mails?)))\b", re.I)),
)

# A wish and its withdrawal: the later one wins (merge_contact_channel).
_CHANNEL_OPPOSITES = {"text": "no texts", "no texts": "text", "email": "no email", "no email": "email"}

# "don't text me", "never email me", "don't call or text me", "not only text":
# what follows is no wish for that channel.
_NEGATED_BEFORE = re.compile(
    r"\b(?:don'?t|do\s+not|never|not|no"
    # "No quiero mensajes de texto", "sin correo", "não quero mensagens", "sem e-mail" (CodeRabbit #270)
    rf"|{_NO_WANT}|sin|sem)\s*(?:(?:call|phone|ring)\s+(?:or|and|nor)\s+)?$", re.I
)


def contact_channel_of(text: str) -> Optional[str]:
    """'text', 'email', 'no calls', 'no texts', 'no email' or a comma-joined
    mix — None when the message says nothing about it.

    "Please don't text me" is no wish for texts: a text or email phrase right
    after a negation does not count as the wish; the withdrawal is read by its
    own phrases ("no texts"), so it can replace an earlier "text only". "Not
    only text" withdraws nothing and says nothing.

    A wish and its withdrawal in the same message ("Email me the options.
    Actually, don't email me") keep only the later one: the client's last word.

    A phone types "don’t" (U+2019) by default: "don’t call me" is the same
    refusal as "don't call me" (17 Nov: "I can’t always take a call").
    """
    text = (text or "").replace("’", "'").replace("‘", "'")
    last_at: dict[str, int] = {}
    for label, rx in CONTACT_CHANNEL_RES:
        for m in rx.finditer(text):
            if label in ("text", "email", "whatsapp") and _NEGATED_BEFORE.search(text[max(0, m.start() - 24):m.start()]):
                continue
            last_at[label] = max(m.start(), last_at.get(label, -1))
    for label, opposite in _CHANNEL_OPPOSITES.items():
        if label in last_at and opposite in last_at:
            last_at.pop(label if last_at[label] < last_at[opposite] else opposite)
    found = list(dict.fromkeys(label for label, _ in CONTACT_CHANNEL_RES if label in last_at))
    return ", ".join(found) or None


# A message to the phone is one of the two: SMS chosen after WhatsApp is SMS, and the other way round
# (CodeRabbit #272: "whatsapp, text" kept the older WhatsApp first for the next bare number).
_ONE_PHONE_MESSAGE = {"text": "whatsapp", "whatsapp": "text"}


def merge_contact_channel(stored: Optional[str], new: str) -> str:
    """The channel wishes so far, with this message's: a later withdrawal
    replaces the wish ("text only", then "please don't text me" → "no texts"),
    a later wish replaces the withdrawal, a later SMS replaces an earlier
    WhatsApp (and the other way round), and unrelated wishes stay ("no calls",
    then "no texts" → "no calls, no texts"). Both said in one message stay both."""
    new_parts = [p.strip() for p in (new or "").split(",") if p.strip()]
    old_parts = [p.strip() for p in stored.split(",") if p.strip()] if isinstance(stored, str) else []
    kept = [p for p in old_parts if p not in new_parts and _CHANNEL_OPPOSITES.get(p) not in new_parts
            and _ONE_PHONE_MESSAGE.get(p) not in new_parts]
    return ", ".join(kept + new_parts)


# What the client needs on the trip, said at any turn: a seat, help at the airport, a lie-flat bed, the
# TSA PreCheck / Known Traveler number, a loyalty account, travel insurance. Until 23 Nov 2026 a need
# reached the lead only in the one turn after the summary (#3579 asked for trip insurance and named a
# loyalty account; the lead kept neither). Kept as LABELS only: never the number a client types (a KTN
# or a loyalty number is not stored), never a reason or a condition ("needs a wheelchair", not why).
_NEEDS: tuple[tuple[str, re.Pattern], ...] = (
    ("aisle seat", re.compile(
        r"\baisle\s+seats?\b|\b(?:prefers?|wants?|needs?|likes?|loves?|get|book)\s+(?:an?\s+|the\s+)?aisle\b"
        r"|\baisle\s+(?:please|pls|for\s+me)\b|\bon\s+the\s+aisle\b", re.I)),
    ("window seat", re.compile(
        r"\bwindow\s+seats?\b|\b(?:prefers?|wants?|needs?|likes?|loves?|get|book)\s+(?:an?\s+|the\s+)?window\b"
        r"|\bwindow\s+(?:please|pls|for\s+me)\b|\bby\s+the\s+window\b", re.I)),
    # A seat that lies down into a bed, said the way clients say it: "lay down seats for bed" (the cruise chat,
    # 29 Nov 2026), "a seat that lays down", "seats that turn into a bed".
    ("lie-flat seat", re.compile(
        r"\b(?:lie|lay)[\s-]?flat\b|\bflat[\s-]?beds?\b|\bfully\s+flat\b"
        r"|\b(?:lie|lay|lays|lies)[\s-]?down\s+seats?\b"
        r"|\bseats?\s+(?:that|which)\s+(?:lie|lies|lay|lays|go|goes|recline|reclines)\s+(?:all\s+the\s+way\s+)?(?:down|flat)\b"
        r"|\bseats?\s+(?:that|which)\s+(?:turn|turns|convert|converts|become|becomes)\s+into\s+(?:a\s+)?beds?\b"
        r"|\bseats?\s+(?:for|as)\s+(?:a\s+)?beds?\b"
        # "I want to lay down flat", "lie down flat", "lying fully flat", "sleep flat" (27 Nov: the client who chose
        # texts wrote it after the card; the agent's card kept nothing, while Skye said lie-flat back).
        r"|\b(?:lie|lay|lying|laying)\s+(?:down\s+)?(?:(?:fully|completely|totally)\s+)?flat\b"
        r"|\bsleep(?:ing)?\s+(?:(?:fully|completely)\s+)?flat\b", re.I)),
    # A flight at night, a preference: never applied to a leg the client did not name ("overnight" alone says no
    # leg). Not a night's stay: "overnight layover", "stay overnight in Dubai", "we are staying overnight"
    # (CodeRabbit #298).
    ("overnight flight", re.compile(
        r"\bovernight\b(?!\s+(?:stays?|layovers?|stopovers?|hotels?|connections?|in|at)\b)"
        r"(?<!stay\sovernight)(?<!stays\sovernight)(?<!staying\sovernight)(?<!stayed\sovernight)"
        r"(?<!stop\sovernight)(?<!stops\sovernight)(?<!stopping\sovernight)(?<!remain\sovernight)"
        r"|\bnight\s+flights?\b|\bred[\s-]?eyes?\b|\b(?:fly(?:ing)?|flights?)\s+(?:at|by)\s+night\b", re.I)),
    ("wheelchair / airport assistance", re.compile(
        r"\bwheel\s?chairs?\b|\b(?:special|airport|mobility|wheelchair)\s+assistance\b"
        r"|\bassistance\s+(?:at|through|in)\s+the\s+airports?\b|\bmeet\s+(?:and|&)\s+assist\b", re.I)),
    ("TSA PreCheck / KTN", re.compile(
        r"\bpre[\s-]?check\b|\bknown\s+travell?er\b|\bktn\b|\bglobal\s+entry\b|\bredress\s+number\b",
        re.I)),
    ("loyalty number / miles", re.compile(
        r"\bfrequent\s+fl[yi]er\b|\bloyalty\s+(?:number|program(?:me)?|account|card|status)\b"
        r"|\b(?:skymiles|aadvantage|mileageplus|avios|flying\s+blue|miles\s*(?:&|and)\s*more)\b"
        r"|\b(?:miles|points|mileage|rewards?)\s+(?:number|account|#)"
        r"|number\s+for\s+(?:points|miles)\b"
        r"|\b(?:use|redeem|book\s+with|pay\s+with)\s+(?:my\s+|our\s+)?(?:points|miles)\b", re.I)),
    ("travel insurance", re.compile(
        r"\b(?:travel|trip|cancell?ation)\s+insurance\b|\binsurance\s+for\s+(?:the|our|my)\s+trip\b"
        r"|\binsure\s+(?:the|our|my)\s+trip\b", re.I)),
)
# "no travel insurance", "I don't need a wheelchair", "without TSA": the need said away. Only within its
# clause: "No window seat but aisle seat please" says the aisle seat (CodeRabbit #279).
_NEED_SAID_AWAY = re.compile(
    r"\b(?:no|not|don'?t|do\s+not|doesn'?t|does\s+not|without|never|nor|skip)\b"
    r"(?:(?!\b(?:but|however|though|although|instead|rather|except|yet|whereas|while)\b)[^.,;!?]){0,24}$",
    re.I,
)


def needs_of(text: Optional[str]) -> Optional[str]:
    """The trip needs this message names, as labels joined by "; " ("aisle seat; travel insurance").
    None when it names none, or only says them away ("no travel insurance")."""
    text = (text or "").replace("’", "'")
    found = []
    for label, rx in _NEEDS:
        for m in rx.finditer(text):
            if not _NEED_SAID_AWAY.search(text[max(0, m.start() - 30):m.start()]):
                found.append(label)
                break
    return "; ".join(found) or None


# "No flat bed", answered to "an airline you prefer, or anything else?" (30 Nov): "no, a flat bed" or "no flat bed".
# The words say both; the reply said "Flat bed is a must". Only a bare "no" in front of the need, and nothing else:
# "No, flat bed please" asks for it, "I don't need a flat bed" says it away (needs_of reads both as before).
_BARE_NO_RE = re.compile(r"^[\s\"'(]*no\s+", re.I)
_TRAILING_RE = re.compile(r"(?:[\s.!]|\b(?:please|pls|thanks|thank\s+you)\b)+$", re.I)
_UNCLEAR_MAX = 40


def unclear_need(text: Optional[str]) -> Optional[str]:
    """The need a message both asks for and says away: "no" alone in front of it, and nothing after it but
    "please" ("No flat bed", "no travel insurance"). None for anything else. Asked about, never guessed: needs_of
    keeps nothing for it until the client says which."""
    t = (text or "").replace("’", "'").strip()
    if len(t) > _UNCLEAR_MAX:
        return None
    m = _BARE_NO_RE.match(t)
    if not m:
        return None
    rest = _TRAILING_RE.sub("", t[m.end():])
    for label, rx in _NEEDS:
        if rx.fullmatch(rest):
            return label
    return None


def merge_must_haves(stored: Optional[str], new: Optional[str], limit: int = 200) -> Optional[str]:
    """Every need said so far: the lead's, then this turn's that it does not already name (a need
    said twice is kept once, a label the client's own words already hold is not added). Never more
    than `limit` characters: a part that would not fit is left out, never cut."""
    parts = [p.strip() for p in stored.split(";") if p.strip()] if isinstance(stored, str) else []
    held = "; ".join(parts).lower()
    for p in (x.strip() for x in (new or "").split(";")):
        if p and p.lower() not in held and len("; ".join([*parts, p])) <= limit:
            parts.append(p)
            held = "; ".join(parts).lower()
    return "; ".join(parts) or None


# A call wanted before any other way (#4002, 1 Dec 2026): "preferred is call. but i also like to have whatsapp chat",
# then "I prefer to have call first". The WhatsApp in the first message turned the call down (turns_down_calls), the
# number she sent was noted "ASKED FOR WHATSAPP, NOT CALLS" and she was told her consultant would write on WhatsApp.
# Not "call me" (a call asked for now: callback_intent), and not a call turned down ("I'd rather not have a call").
_CALL_FIRST_RE = re.compile(
    r"\b(?:"
    r"prefer(?:red|s)?\s+(?:is\s+|would\s+be\s+)?(?:to\s+(?:have|get|receive|be)\s+|having\s+|getting\s+|being\s+)?"
    r"(?:an?\s+|the\s+)?(?:phone\s+|quick\s+|voice\s+)?call(?:ed|s)?"
    r"|preference\s+is\s+(?:an?\s+)?(?:phone\s+)?call"
    r"|(?:an?\s+|the\s+)?(?:phone\s+)?call\s+(?:me\s+|us\s+)?first"
    r"|first\s+an?\s+(?:phone\s+|quick\s+)?call"
    r"|(?:an?\s+)?(?:phone\s+)?call\s+(?:is|would\s+be|works)\s+(?:best|better|preferred|easier)"
    r"|rather\s+(?:have\s+|get\s+|take\s+)?an?\s+(?:phone\s+|quick\s+)?call"
    # Spanish, French, Portuguese
    r"|prefiero\s+(?:una\s+)?llamada|llamada\s+primero|pr[ée]f[èe]re\s+(?:un\s+)?appel|appel\s+d'abord"
    r"|prefiro\s+(?:uma\s+)?liga[çc][ãa]o|liga[çc][ãa]o\s+primeiro"
    r")\b",
    re.I,
)
# A "not" that governs the call itself: "please don't call first", never one an "and" or a "but" leaves behind ("I
# don't use WhatsApp and prefer a phone call", CodeRabbit #305).
_CALL_FIRST_NEGATED_RE = re.compile(
    r"\b(?:not|no|don'?t|do\s+not|never|without|n[ãa]o|pas)\b"
    r"(?:(?!\b(?:and|but|or|y|pero|et|mais|e|mas)\b)[^.,;!?\n])*$",
    re.I,
)
# A "not" before a wish whose object is the call: "I don't want you or your team to call first", also with an aside's
# commas ("I don't want you, or your team, to call first"). The "or" there joins who would call, and the wish is
# turned down whoever calls (CodeRabbit #305). Never across a wish or a request said again after it, a word that starts
# one: "I don't need a long email but would like you to call first", "I don't need emails, get your agent to call
# first", "..., can you arrange for your agent to call first?" want the call. The same word in an infinitive the wish
# turned down governs goes on with it, also with an adverb before it: "I don't want you to get your agent to call
# first", "... to kindly ask your agent to call first", "... to always ask ..." (CodeRabbit #305, rounds 7 to 9).
# Between "to" and the verb: "please", up to two adverbs known as such ("kindly", "always"), and one more word of any
# kind ("go ask"), never a comma. After that word, up to two of what joins a verb of motion to the request: an -ly
# adverb, "and", "ahead" or "back" ("go politely ask", "go ahead and ask"; CodeRabbit #305, round 10). The adverbs a
# new request starts with ("just", "then") do not go there. Two unknown words do not make an infinitive: "I don't need
# you to email me ask your agent to call first" stays a request. One does, so a request run on after a one-word
# infinitive with no comma ("I don't want to wait ask your agent to call first", "... to wait and ask ...") reads as
# the refusal and records nothing (None): the side that loses a wish, where ending the refusal at every such word would
# record a call the client turned down ("I don't want you to go ask your agent to call first").
_NOT_WANTED_ENDS = (r"but|though|although|however|yet|so|instead|rather|would|could|can|will|shall|please|get|tell"
                    r"|arrange|love|'d|(?:want|need|like|wish|ask|expect|prefer)(?:s|ed)?")
_REFUSAL_ADVERBS = r"\w+ly|always|often|usually|sometimes|ever|even|just|also|then|now|still|actually|again|first"
_AFTER_THE_WORD = r"\w+ly|and|ahead|back"
_NOT_WANTED_INFINITIVE = (rf"\bto\s+(?:please\s+)?(?:(?:{_REFUSAL_ADVERBS})\s+){{0,2}}"
                          rf"(?:(?!(?:{_NOT_WANTED_ENDS})\b)\w+\s+(?:(?:{_AFTER_THE_WORD})\s+){{0,2}})?"
                          rf"(?:{_NOT_WANTED_ENDS})\b")
_CALL_FIRST_NOT_WANTED_RE = re.compile(
    r"\b(?:not|don'?t|do\s+not|never)\s+(?:really\s+)?(?:want|need|like|wish|ask|expect)\b"
    rf"(?:{_NOT_WANTED_INFINITIVE}|(?!\b(?:{_NOT_WANTED_ENDS})\b)[^.;!?\n])*\bto\s*$",
    re.I,
)


def _word_start(text: str, i: int) -> int:
    """`i`, moved back to the start of the word it falls in: never a word cut in two, "don't" read as "n't"."""
    i = max(0, i)
    while i > 0 and (text[i - 1].isalnum() or text[i - 1] == "'"):
        i -= 1
    return i


def call_first_of(text: Optional[str]) -> Optional[bool]:
    """True when the message wants a call before any other way to be reached; None when it says nothing of it.

    "preferred is call. but i also like to have whatsapp chat" and "I prefer to have call first" say it; "I'd rather
    not have a call", "please don't call first" and "I'll call you first" do not."""
    text = (text or "").replace("’", "'").replace("‘", "'")
    for m in _CALL_FIRST_RE.finditer(text):
        # Both windows start at a word's start (CodeRabbit #305).
        near, far = _word_start(text, m.start() - 30), _word_start(text, m.start() - 120)
        if not _CALL_FIRST_NEGATED_RE.search(text[near:m.start()]) and not _CALL_FIRST_NOT_WANTED_RE.search(
                text[far:m.start()]):
            return True
    return None


def turns_down_calls(channel: Optional[str]) -> bool:
    """These channel words turn a call down: the client chose texts or WhatsApp,
    or said no calls. A call they asked for earlier is no longer owed — the newest wish
    wins, as a later "call me" wins over an older "text only" (CodeRabbit #262)."""
    parts = {p.strip() for p in (channel or "").split(",")}
    return "text" in parts or "whatsapp" in parts or "no calls" in parts


def current_contact_channel(lead: Optional[dict], entities: Optional[dict] = None) -> Optional[str]:
    """Every channel wish so far, this message's included. The lead holds the
    merged wishes; this turn's go on top, so a refusal said now counts even when
    the lead refresh failed and the lead is a turn behind (merging again is a
    no-op when it is current)."""
    signals = (lead or {}).get("intent_signals")
    stored = signals.get("contact_channel") if isinstance(signals, dict) else None
    stored = stored if isinstance(stored, str) and stored else None
    now = (entities or {}).get("contact_channel")
    if isinstance(now, str) and now:
        return merge_contact_channel(stored, now)
    return stored


def refused_contact_fields(channel: Optional[str]) -> set[str]:
    """The missing-field labels (models.lead.get_missing_fields) the client's own
    words rule out: the phone once calls AND texts are refused, the email once
    email is. Nobody is asked again for a channel they turned down — not in the
    prompt's "Still needed", not in the queue reply (CodeRabbit #255)."""
    parts = {p.strip() for p in (channel or "").split(",")}
    refused: set[str] = set()
    if {"no calls", "no texts"} <= parts:
        refused.add("phone number")
    if "no email" in parts:
        refused.add("email")
    return refused

# Reverse of CITY_TO_CODE for the landing-page hint. Short keys ("la", "sf")
# match too much inside a slug, so only real city names are used.
_SLUG_CITIES: dict[str, str] = {
    name: name.title() for name in CITY_TO_CODE if len(name) >= 4
}

# Country landing pages (/flight/country/india/410). Slug → display name.
_SLUG_COUNTRIES: dict[str, str] = {
    "india": "India",
    "japan": "Japan",
    "thailand": "Thailand",
    "italy": "Italy",
    "france": "France",
    "spain": "Spain",
    "greece": "Greece",
    "uk": "UK",
    "united-kingdom": "UK",
    "germany": "Germany",
    "australia": "Australia",
    "new-zealand": "New Zealand",
    "uae": "UAE",
    "united-arab-emirates": "UAE",
    "singapore": "Singapore",
    "china": "China",
    "vietnam": "Vietnam",
    "philippines": "Philippines",
    "brazil": "Brazil",
    "argentina": "Argentina",
    "south-africa": "South Africa",
    "turkey": "Turkey",
    "portugal": "Portugal",
    "indonesia": "Indonesia",
    "malaysia": "Malaysia",
    "south-korea": "South Korea",
    "korea": "South Korea",
    "egypt": "Egypt",
    "mexico": "Mexico",
    "pakistan": "Pakistan",
    "bangladesh": "Bangladesh",
}

# Country → gateway cities offered in the refinement opener.
_COUNTRY_GATEWAYS: dict[str, list[str]] = {
    "India": ["Delhi", "Mumbai", "Bangalore"],
    "Japan": ["Tokyo", "Osaka"],
    "Thailand": ["Bangkok", "Phuket"],
    "Italy": ["Rome", "Milan"],
    "France": ["Paris", "Nice"],
    "Spain": ["Madrid", "Barcelona"],
    # Heraklion: Greece's second airport, where #3932 was going after "Athens or Santorini?" (29 Nov 2026).
    "Greece": ["Athens", "Heraklion", "Santorini"],
    "UK": ["London", "Manchester"],
    "Germany": ["Frankfurt", "Munich", "Berlin"],
    "Australia": ["Sydney", "Melbourne"],
    "New Zealand": ["Auckland", "Queenstown"],
    "UAE": ["Dubai", "Abu Dhabi"],
    "Singapore": ["Singapore"],
    "China": ["Beijing", "Shanghai"],
    "Vietnam": ["Ho Chi Minh City", "Hanoi"],
    "Philippines": ["Manila", "Cebu"],
    "Brazil": ["Sao Paulo", "Rio de Janeiro"],
    "Argentina": ["Buenos Aires"],
    "South Africa": ["Johannesburg", "Cape Town"],
    "Turkey": ["Istanbul"],
    "Portugal": ["Lisbon"],
    "Indonesia": ["Jakarta", "Bali"],
    "Malaysia": ["Kuala Lumpur"],
    "South Korea": ["Seoul"],
    "Egypt": ["Cairo"],
    "Mexico": ["Mexico City", "Cancun"],
    "Pakistan": ["Karachi", "Islamabad"],
    "Bangladesh": ["Dhaka"],
}

# Region landing pages (/flight/region/oceania/693) → countries to offer first.
_REGION_GATEWAYS: dict[str, list[str]] = {
    "oceania": ["Australia", "New Zealand"],
    "europe": ["UK", "France", "Italy"],
    "asia": ["Japan", "Thailand", "India"],
    "south-america": ["Brazil", "Argentina"],
    "middle-east": ["UAE", "Turkey"],
}

# Diaspora corridors where phone-country == destination + IP differs → needs_based prior.
_DIASPORA_CORRIDORS = {
    "india", "philippines", "vietnam", "pakistan", "bangladesh", "mexico",
}

_FREE_MAIL = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com",
    "aol.com", "mail.com", "protonmail.com", "live.com", "msn.com",
}

_VALUE_KW_RE = re.compile(
    r"\b(cheap|cheapest|deal|deals|discount|discounts|bargain|affordable|"
    r"budget|save|savings|price|prices|low[- ]?cost)\b", re.I
)
_FIRST_CLASS_KW_RE = re.compile(r"\bfirst\s+class\b", re.I)
_FAMILY_KW_RE = re.compile(
    r"\b(for\s+parents|for\s+my\s+parents|family\s+visit|visiting\s+family)\b", re.I
)
_USA_CORRIDOR_RE = re.compile(r"^usa[-_]", re.I)
_NUMERIC_ID_RE = re.compile(r"^\d+$")
_MOBILE_UA_RE = re.compile(
    r"Mobile|Android|iPhone|iPod|webOS|BlackBerry|IEMobile|Opera Mini", re.I
)
_OWN_DOMAINS = (
    "buybusinessclass.com",
    "buybusinesstravel.com",
    "businessclass.com",
)


def _normalize_amount(raw: str, k_suffix: Optional[str]) -> str:
    """'3,200' → '$3,200'; '5' + 'k' → '$5,000'."""
    value = raw.replace(",", "")
    try:
        number = float(value)
    except ValueError:
        return f"${raw}"
    if k_suffix:
        number *= 1000
    if number.is_integer():
        return f"${int(number):,}"
    return f"${number:,.2f}"


def _extract_occasion(text: str) -> Optional[str]:
    for label, pattern in OCCASION_PATTERNS:
        if pattern.search(text):
            return label
    m = OCCASION_PHRASE_RE.search(text)
    if m:
        phrase = m.group(1).strip().rstrip(".!,")
        # "for my boss" is who travels, not why — BOOKING_FOR_RE owns that.
        if phrase and not BOOKING_FOR_RE.search(m.group(0)) and len(phrase) <= 40:
            return phrase
    return None


# The words after an airline's name that the names do not take ("Delta Air Lines": the name read is "Delta"): what
# follows them joins the list as it would right after the name (_joined) (CodeRabbit #321).
_AIRLINE_NAME_TAIL_RE = re.compile(rf"\s+{_AIRLINE_TAIL}\b", re.I)


def _joined(text: str, list_start: int, list_end: int, name_start: int) -> bool:
    """Whether the name at `name_start` is said in the list from `list_start` to `list_end`: the words between join them
    (_AIRLINE_JOIN_RE), or say a carrier's preposition again after "or" or "and", when one came right before the list,
    or a flight's verb (_AIRLINE_VERB_BEFORE_RE): "on Emirates or on Qatar", "on Emirates or with Qatar" (CodeRabbit
    #321), "fly Emirates or with Qatar" (CodeRabbit #321), also after the
    words of the airline's name the names do not take: "on Delta Air Lines or on Qatar" (CodeRabbit #321). Never across
    a line break: "I won't fly with Spirit" and a line "Or on Delta instead" below it are two lists, the break read as
    the space of a join carried the refusal to Delta (CodeRabbit #321, round 46). Nor across one before the words of the
    name the names do not take: "I won't fly Spirit" and a line "Airlines or Delta instead" refused Delta, the break
    taken with "Airlines" before the gap was looked at (CodeRabbit #321, round 47)."""
    if _LINE_ANY_BREAK_RE.search(text, list_end, name_start):
        return False
    tail = _AIRLINE_NAME_TAIL_RE.match(text, list_end, name_start)
    between = text[tail.end() if tail else list_end:name_start]
    if _AIRLINE_JOIN_RE.match(between):
        return True
    again = _AIRLINE_JOIN_AGAIN_RE.match(between)
    before = again and (_AIRLINE_PREPOSITION_BEFORE_RE.search(text, max(0, list_start - 12), list_start)
                        or _AIRLINE_VERB_BEFORE_RE.search(text, max(0, list_start - 12), list_start))
    return bool(before)


# A name after a comma or an "and" with a verb of its own right after it starts a clause of its own, not one more name
# of the list before: "I won't fly Spirit, and Delta is fine" refuses Spirit alone, as "I won't fly Spirit, Delta is
# fine" does, while "I won't fly Spirit and Delta" refuses both; after an "or" the verb is the list's: "Emirates or
# Qatar is fine" (CodeRabbit #321). A verb of having or doing heads one too: "I won't fly Spirit, and Delta has better
# times" refuses Spirit alone (CodeRabbit #321), and so does "are": "I won't fly Spirit, and Emirates are fine" asks for
# Emirates (CodeRabbit #321). So does a modal before "work", as before "be": "I won't fly Spirit, and Delta would work"
# refuses Spirit alone (CodeRabbit #321).
_AIRLINE_AND_JOIN_RE = re.compile(r"\s*(?:,\s*and\b|,|\band\b)\s*(?:(?:maybe|perhaps|also)\s+)?$", re.I)
_AIRLINE_OWN_VERB_RE = re.compile(
    rf"(?:\s+{_AIRLINE_TAIL})?\s+(?:is|are|was|were|works|worked|seems|sounds|looks|has|have|had"
    r"|offers|flies|does|(?:would|will|should|could|might)\s+(?:be|work))\b", re.I)


def _own_clause(text: str, list_end: int, name) -> bool:
    """Whether the airline's name `name` (a match), after the list that ends at `list_end`, heads a clause of its own
    (_AIRLINE_OWN_VERB_RE) after a comma or an "and" (_AIRLINE_AND_JOIN_RE), read past the words of the list's last
    name the names do not take, as _joined reads it: "I won't fly Spirit Airlines, and Delta is fine" refuses Spirit
    alone (CodeRabbit #321). The verb is read on the name's own line: "I won't fly Spirit and Delta" and a line "Is
    there another option?" below it took "Is" for Delta's verb, and asked for Delta (CodeRabbit #321, round 48)."""
    tail = _AIRLINE_NAME_TAIL_RE.match(text, list_end, name.start())
    gap = tail.end() if tail else list_end
    line_end = _LINE_ANY_BREAK_RE.search(text, name.end())
    return bool(_AIRLINE_AND_JOIN_RE.match(text, gap, name.start())
                and _AIRLINE_OWN_VERB_RE.match(text, name.end(), line_end.start() if line_end else len(text)))


def _airline_lists(text: str, limit: int) -> list[tuple[int, int, list[str]]]:
    """The first `limit` lists of airlines named, as they are said: (start, end, names), "Qatar Airways or Singapore
    Airlines" one list of two. The scan stops at the first name of the list after them, so a message that names more
    is not read to its end (CodeRabbit #321), and after _AIRLINE_NAMES_READ names in all, also inside one long list
    (CodeRabbit #321)."""
    lists: list[tuple[int, int, list[str]]] = []
    for i, m in enumerate(_AIRLINE_NAME_RE.finditer(text)):
        if i >= _AIRLINE_NAMES_READ:
            break
        if lists and _joined(text, lists[-1][0], lists[-1][1], m.start()) and not _own_clause(text, lists[-1][1], m):
            start, _end, names = lists[-1]
            name = _airline_display(m.group(0))
            lists[-1] = (start, m.end(), names + ([name] if name not in names else []))
        elif len(lists) >= limit:
            break
        else:
            lists.append((m.start(), m.end(), [_airline_display(m.group(0))]))
    return lists


def _airline_display(matched: str) -> str:
    """The airline as the lead shows it: "Korean Air", "KLM", "Cathay Pacific" for "Cathy pacific"."""
    key = " ".join(matched.lower().split())
    if matched in _AIRLINES_AS_WRITTEN:
        return matched
    return _AIRLINE_DISPLAY.get(key) or key.title()


def _airline_words(name: str) -> list:
    """The words of an airline's name, lower case, without those after the airline's own ("Airways", "Air Lines",
    "International"): "Qatar Airways" and "Qatar", "Delta Air Lines" and "Delta", "Korean Air" and "Korean"; "Air France"
    keeps its words."""
    words = name.lower().split()
    while len(words) > 1 and words[-1] in ("airways", "airlines", "airline", "lines", "air", "international"):
        words.pop()
    return words


def _airline_key(name: str) -> str:
    """One airline however its name is said: "Qatar Airways" and "Qatar", "Delta Air Lines" and "Delta", "Korean Air"
    and "Korean", "Swiss International Air Lines" and "Swiss"; "Air France" stays itself (CodeRabbit #321). A name the
    reader shows as another is that one: "Cathay" and "Cathy pacific" are "Cathay Pacific", "Ethihad" is "Etihad"
    (_AIRLINE_DISPLAY), so a name stored through the lead's API in either form meets the reader's (CodeRabbit #321),
    also said with the words after it: "Ethihad Airways" is "Etihad", "Cathy Pacific Airways" and "Cathay Airways" are
    "Cathay Pacific" (CodeRabbit #321)."""
    said = " ".join(name.lower().split())
    words = _airline_words(_AIRLINE_DISPLAY.get(said) or said)
    shown = _AIRLINE_DISPLAY.get(" ".join(words))
    return " ".join(_airline_words(shown) if shown else words)


# The names in airline_preference ("Qatar Airways or Singapore Airlines") and in airline_avoid ("Spirit, Frontier"),
# an "or" in any case: a preference stored through the lead's API as "Delta OR Emirates" is two names (CodeRabbit #321),
# and so is one stored as "Delta / Emirates": a later refusal of Delta leaves "Emirates" (CodeRabbit #321). A comma
# and the "and" or "or" after it are one separator: "Delta, and Emirates" is two names, where the comma alone left
# "and Emirates", which no refusal of Emirates took (CodeRabbit #321).
_AIRLINE_LIST_SPLIT_RE = re.compile(r"\s*,\s*(?:(?:and|or)\s+)?|\s+or\s+|\s*/\s*", re.I)
# ... and an "and" or a "&" beside an airline the reader knows: "Delta and Emirates" stored through the lead's API is
# two names, and a later refusal of Delta leaves "Emirates". A name of the API's own with "and" in it, none of whose
# parts the reader knows ("Trinidad and Tobago Airways"), stays one name, also beside one the reader knows
# (_and_names); no airline the reader knows has "and" or "&" in its name (CodeRabbit #321).
_AIRLINE_AND_SPLIT_RE = re.compile(r"\s+and\s+|\s*&\s*", re.I)
# The names a chat message gives only as their airline writes them (_AIRLINES_AS_WRITTEN), in any case: in a stored
# field they name the airline however they are written, "ana airlines" saved by the staff being ANA, while a chat's
# "Ana" stays a person (CodeRabbit #321)
_AS_WRITTEN_ANY_CASE_RE = re.compile(r"\b(" + "|".join(_AIRLINES_AS_WRITTEN) + r")\b", re.I)


# The one name _airline_key gives each airline the reader knows: a part of a stored list said as that name alone is one
# too, "Korean" in "Korean and Acme Air", where the reader reads "Korean Air" only, and the two stayed one name, which a
# refusal of Korean Air left whole (CodeRabbit #321). The names read only as written ("ANA") are read in any case by the
# one name they give already (_AS_WRITTEN_ANY_CASE_RE, _known_airline)
_KNOWN_AIRLINE_KEYS = frozenset(_airline_key(a) for a in AIRLINES)


def _known_airline(name: str) -> bool:
    """Whether `name`, a part of a stored list, is an airline the reader knows (_AIRLINE_NAME_RE), whole, or with the
    words after an airline's name the names do not take ("Delta Air Lines"), or by the one name _airline_key gives it:
    "Swiss International Air Lines" is Swiss, which the split of a stored list then reads as an airline (CodeRabbit
    #321). A name the chat reads only in capitals is read in any case here, by that one name, which _airline_key gives
    in lower case: "ana airlines" and "ANA International Airlines" are ANA (CodeRabbit #321). So is a name by the one
    name _airline_key gives an airline the reader knows (_KNOWN_AIRLINE_KEYS): "Korean" is Korean Air (CodeRabbit
    #321)."""
    said = " ".join(name.split())
    m = _AIRLINE_NAME_RE.match(said)
    if m is not None and (m.end() == len(said) or _AIRLINE_NAME_TAIL_RE.fullmatch(said, m.end()) is not None):
        return True
    key = _AS_WRITTEN_ANY_CASE_RE.sub(lambda a: a.group(1).upper(), _airline_key(said))
    k = _AIRLINE_NAME_RE.match(key)
    return (k is not None and k.end() == len(key)) or _airline_key(said) in _KNOWN_AIRLINE_KEYS


def _and_names(piece: str) -> list:
    """The names of one piece of a stored list joined by "and" or "&" (_AIRLINE_AND_SPLIT_RE): each airline the reader
    knows is a name, and the words between two of them, or before or after one, are one name, their own "and" kept:
    "Trinidad and Tobago Airways and Delta" is "Trinidad and Tobago Airways" and "Delta", where a split at every "and"
    gave "Trinidad" and "Tobago Airways", and a later refusal of Delta left "Trinidad or Tobago Airways"; "Delta and
    Emirates" is two names (CodeRabbit #321)."""
    joins = list(_AIRLINE_AND_SPLIT_RE.finditer(piece))
    spans = list(zip([0] + [m.end() for m in joins], [m.start() for m in joins] + [len(piece)]))
    names, run = [], None   # run: where the words since the last airline the reader knows begin
    for i, (a, b) in enumerate(spans):
        if _known_airline(piece[a:b]):
            if run is not None:
                names.append(piece[run:spans[i - 1][1]])
                run = None
            names.append(piece[a:b])
        elif run is None:
            run = a
    if run is not None:
        names.append(piece[run:])
    return names


def _airline_names(listed: Optional[str]) -> list:
    """The names a stored list holds (_AIRLINE_LIST_SPLIT_RE, _and_names), each as it is written."""
    names = []
    for piece in _AIRLINE_LIST_SPLIT_RE.split(listed or ""):
        names += _and_names(piece)
    return [n.strip() for n in names if n.strip()]


def without_airlines(listed: Optional[str], taken: Optional[str], sep: str) -> Optional[str]:
    """The names of `listed` (airline_preference or airline_avoid) that are not the airlines `taken` names, joined by
    `sep` (" or " for a preference, ", " for a refusal, as the reader writes them); None when none is left: an airline
    is never both preferred and avoided (CodeRabbit #321). A list `taken` takes nothing from stays as it is written, its
    "and" kept: "Swiss International Air Lines and Acme Air" beside a refusal of Delta (CodeRabbit #321)."""
    gone = {_airline_key(n) for n in _airline_names(taken)}
    names = _airline_names(listed)
    left = [n for n in names if _airline_key(n) not in gone]
    if len(left) == len(names):
        return listed
    return sep.join(left) or None


def settle_airlines(merged: dict, newer: dict) -> None:
    """In a lead's merged signals (`merged`, the newer message's `newer` laid over the older ones), an airline the newer
    message prefers leaves the older refusals, and one it refuses leaves the older preference: the newer word on an
    airline stands, so the notes, the summary and the card never show it both preferred and avoided. Within one message
    the reader already keeps a refusal over a wish (_extract_airline_preferences) (CodeRabbit #321). A value that is no
    text (a list stored through the lead's API, which takes intent_signals as they come, or one a caller passes in the
    turn's entities, which signals_from_entities keeps as it comes) names no airline here and is left as it is: it
    never stops the turn's other fields from being saved (CodeRabbit #321)."""
    for older, said, sep in (("airline_preference", "airline_avoid", " or "),
                             ("airline_avoid", "airline_preference", ", ")):
        if (isinstance(newer.get(said), str) and newer[said] and older not in newer
                and isinstance(merged.get(older), str) and merged[older]):
            left = without_airlines(merged[older], newer[said], sep)
            if left:
                merged[older] = left
            else:
                merged.pop(older, None)


def _alone_in_its_clause(text: str, start: int, end: int) -> bool:
    """The list of airlines is all its clause says, but for words such as "airlines", "please" or "direct": "Delta",
    "Emirates or Qatar airways", "Direct, Air France, business class", "Delta or United but I am open to the best
    quote". The answer to "any airline in mind?", or a choice said on its own."""
    starts = [m.end() for m in _CLAUSE_END_RE.finditer(text, 0, start)]
    after = _CLAUSE_END_RE.search(text, end)
    rest = text[starts[-1] if starts else 0:start] + " " + text[end:after.start() if after else len(text)]
    return not re.search(r"[^\W\d_]", _AIRLINE_CLAUSE_FILLER_RE.sub(" ", rest))


def _service_of_names(text: str, end: int) -> bool:
    """The words right after the names, ending at `end`, say a service of theirs (_SERVICE_OF_NAMES_RE): "Emirates
    lounge access", "Qatar's Wi-Fi"; not one the seats or the flight right after it are (_FLIGHT_SERVICE_RE,
    _SERVICE_OF_FLIGHT_RE): "Emirates lie-flat seats", "Emirates Wi-Fi flights". A request then asks for the service,
    not the airline, in a question (_asks_about) and in a command alike: "Please book Emirates lounge access" asks for
    the lounge, while "Please book Emirates with lounge access" asks for Emirates (CodeRabbit #321). Nor one a flight
    is asked for with, joined right after it (_FLIGHT_AFTER_SERVICE_RE): "Can I book Emirates lounge access and a
    flight?" asks for the flight on Emirates; on df267a5 it asked about the lounge alone (CodeRabbit #321)."""
    after = _SENTENCE_END_RE.search(text, end)
    stop = after.start() if after else len(text)
    service = _SERVICE_OF_NAMES_RE.match(text, end, stop)
    if service is None or (_FLIGHT_SERVICE_RE.search(service.group())
                           and _SERVICE_OF_FLIGHT_RE.match(text, service.end(), stop)):
        return False
    joined = _FLIGHT_AFTER_SERVICE_RE.match(text, service.end(), stop)
    if joined is None:
        return True
    # ... unless that flight is said on a carrier: the carrier's, read as its own list, and the names keep the service
    # alone (_FLIGHT_CARRIER_RE) (CodeRabbit #321)
    on = _FLIGHT_CARRIER_RE.match(text, joined.end(), stop)
    return on is not None and _AIRLINE_NAME_RE.match(text, on.end(), stop) is not None


def _books_other(text: str, window: str, end: int) -> bool:
    """A booking with an article before the names books what the word right after them names, as the request reads it
    (_AIRLINE_BOOK_A_RE, _AIRLINE_FLIGHT_AFTER_RE): "I don't want to book an Emirates Palace suite" refuses the suite,
    not Emirates, as "Can I book an Emirates Palace suite?" asks for no airline, while "I don't want to book an Emirates
    flight" and "I don't want to book Emirates" refuse it (_AIRLINE_OBJECT_AFTER_RE) (CodeRabbit #321). The word after
    them is read on their own line: "My" on the next line, "I don't want to book an Emirates" then "My dates are
    flexible", was read as what was booked, and the refusal was lost (CodeRabbit #321, round 44)."""
    brk = _LINE_ANY_BREAK_RE.search(text, end)
    stop = brk.start() if brk else len(text)
    return (_AIRLINE_BOOK_A_RE.search(window) is not None and _AIRLINE_FLIGHT_AFTER_RE.match(text, end, stop) is None
            and _AIRLINE_OBJECT_AFTER_RE.match(text, end, stop) is not None)


def _asks_about(text: str, start: int, end: int) -> bool:
    """The airlines named from `start` to `end` are in a question about them, not for them
    (_AIRLINE_QUESTION_WORD_RE): its sentence starts with a question word, says no word of a request before the names
    (_AIRLINE_REQUEST_WORD_RE) and asks no price after them (_AIRLINE_PRICE_RE). It ends with "?", or, as chat often
    has it, without one: at the end of the message or of a line, or with "." or ";" (not "!"). Without the "?", a
    question word right before its subject or "a" (_AIRLINE_UNASKED_RE) starts a clause, not a question, and the
    sentence is read as before: "When we travel we always go with Emirates" asks for Emirates (CodeRabbit #321). A
    question that starts with its verb ("Do you get Wi-Fi with Emirates?") asks about the airline when it names one of
    its services before the names (_AIRLINE_AUX_QUESTION_RE, _AIRLINE_SERVICE_RE) (CodeRabbit #321). A question that
    names a service before any flight or cabin says its words of availability and price of the service, before the
    names and after them: "Is Wi-Fi available on Emirates?", "Is Wi-Fi on Emirates free or does it cost extra?"; the
    other words of a request still ask for the airline: "Can we get lounge access and book Emirates?" (_of_service)
    (CodeRabbit #321). A question that starts with its verb and names a service only after the names asks about it
    too, when it names no flight or cabin before the service: "Does everyone on Emirates get Wi-Fi?"; "Do you have
    flights on Emirates with Wi-Fi?" asks for the flights (CodeRabbit #321). A flight, ticket, seat, fare or cabin
    before the names is the service's when the words right after the names say it holds the service
    (_HOLDS_AFTER_NAMES_RE): "Does the ticket on Emirates include Wi-Fi?" asks what the ticket includes (CodeRabbit
    #321), but not when the words before it ask to get it: "Can I get a ticket on Emirates including Wi-Fi?" asks for
    the ticket (_gets_flight) (CodeRabbit #321). In a question about a service, the flight it is asked of says no
    request: "Does Wi-Fi work when flying on Emirates?" (_WHEN_FLYING_RE) (CodeRabbit #321), nor does a booking of the
    service itself: "Can I book lounge access on Emirates?" (_BOOKS_SERVICE_RE) (CodeRabbit #321)."""
    starts = _sentence_starts(text, 0, start)
    after = _sentence_end(text, end)
    mark = after.group() if after else ""
    if mark == "!":
        return False
    stop = after.start() if after else len(text)
    before = text[starts[-1] if starts else 0:start]
    service_after = False
    holds = _HOLDS_AFTER_NAMES_RE.match(text, end, stop) is not None and not _gets_flight(before)
    word = _AIRLINE_QUESTION_WORD_RE.match(before)
    if word is None:
        verb = _AIRLINE_AUX_QUESTION_RE.match(before)
        if verb is None:
            return False
        if not _AIRLINE_SERVICE_RE.search(before, verb.end()):
            service = _AIRLINE_SERVICE_RE.search(text, end, stop)
            if (service is None or (_flight_word(before, verb.end(), len(before)) is not None and not holds)
                    or _flight_word(text, end, service.end()) is not None):
                return False
            service_after = True
    elif mark != "?" and _AIRLINE_UNASKED_RE.match(before, word.end()):
        return False
    # the words of a request ask for the service said as the names' (_service_of_names), in a question that starts
    # with its verb or with a question word: "How do I book Emirates lounge access?" (CodeRabbit #321), also one that
    # names another service before: "Can I get lounge access and book Emirates Wi-Fi?" asks for the Wi-Fi, while "Can I
    # get lounge access and book Emirates?" asks for Emirates (CodeRabbit #321)
    if _service_of_names(text, end):
        return True
    of_service = service_after or _of_service(before)
    # a booking of the service itself, no flight after it: "Can I book lounge access on Emirates?" (_BOOKS_SERVICE_RE)
    # ... and a preference of the service itself: "Do you prefer the food on Qatar?" (_PREFERS_SERVICE_RE); found with
    # one scan of the services, and the words of a request read beside every span once (_booked_services, _outside)
    # (CodeRabbit #321)
    books_service = _booked_services(before, (_BOOKS_SERVICE_RE, _PREFERS_SERVICE_RE)) if of_service else []
    own = (_service_own(before, 0, len(before))
           + ([m.span() for m in _AIRLINE_FLIGHT_WORD_RE.finditer(before)] if holds else [])
           + ([m.span() for m in _WHEN_FLYING_RE.finditer(before)] if of_service else [])
           + books_service)
    if any(not (of_service and _AIRLINE_SERVICE_TERM_RE.fullmatch(m.group()))
           for m in _outside(_AIRLINE_REQUEST_WORD_RE.finditer(before), own)):
        return False
    # ... and so does a flight asked of the agent for the client beside them: "Can you book lounge access and get me on
    # Emirates?" asks for Emirates, as the command does (_AIRLINE_PUT_ON_RE) (CodeRabbit #321)
    if next(_outside(_AIRLINE_PUT_ON_RE.finditer(before), own), None) is not None:
        return False
    return of_service or not _AIRLINE_PRICE_RE.search(text, end, stop)


def _asks_about_service(text: str, start: int, end: int) -> bool:
    """A question about one of the airlines' services: about the airlines (_asks_about), with a service named in its
    sentence (_AIRLINE_SERVICE_RE). The airlines said alone after it answer it, and ask for nothing: "What is the
    baggage allowance for this airline: Emirates?", while "Which is better, Emirates or Qatar?" still names the
    airlines asked for (_alone_in_its_clause) (CodeRabbit #321)."""
    starts = _sentence_starts(text, 0, start)
    after = _sentence_end(text, end)
    named = (_AIRLINE_SERVICE_RE.search(text, starts[-1] if starts else 0, start)
             or _AIRLINE_SERVICE_RE.search(text, end, after.start() if after else len(text)))
    return named is not None and _asks_about(text, start, end)


def _refused_in_words(text: str, start: int, end: int) -> bool:
    """A word of refusal (AIRLINE_AVOID_RE) from `start` to `end`, save the "not" of "do not", "will not" and the like
    (_AIRLINE_NOT_RE): that one heads a negated request, read as "don't" is (_AIRLINE_NEGATED_RE) (CodeRabbit #321)."""
    negations = [m.span() for m in _AIRLINE_NOT_RE.finditer(text, max(0, start - 8), end)]
    return any(not any(a <= m.start() < b for a, b in negations) for m in AIRLINE_AVOID_RE.finditer(text, start, end))


def _flight_had(text: str, window: str, end: int, asked: bool = False) -> bool:
    """Whether the words around the airlines named, up to `end`, tell of a flight had or a booking held
    (_AIRLINE_HAD_RE): in the window before them back to an "and", "but" or "then", after them to the clause's end,
    and in a clause hung on them there (_AIRLINE_HUNG_RE) to its own end, by its words of a flight or a booking
    (_AIRLINE_HUNG_HAD_RE). An "and" between two cabins' names or two places of the trip ends none of these
    (_clause_ends). After a request made now before the names, in their clause (`asked`, _AIRLINE_REQUEST_NOW_RE), the
    words after them and the clause hung on them tell which flight is asked for, and are not read: "Please book Delta
    One, which we flew last time" and "Please book Emirates for the same route we flew last time" ask for the airline,
    while "Delta One, which we flew last time, was great" and "Delta One last time was great" tell of a flight, and so
    does "Please book a hotel, Delta One, which we flew last time, was great", its request the hotel's (CodeRabbit
    #321)."""
    ends = [m.end() for m in _clause_ends(_AIRLINE_HAD_BEFORE_END_RE, window)]
    if _AIRLINE_HAD_RE.search(window[ends[-1] if ends else 0:]):
        return True
    after = next(_clause_ends(_AIRLINE_HAD_AFTER_END_RE, text, end), None)
    stop = after.start() if after else len(text)
    if not asked and _AIRLINE_HAD_RE.search(text, end, stop):
        return True
    hung = None if asked else _AIRLINE_HUNG_RE.match(text, stop)
    if not hung:
        return False
    hung_end = next(_clause_ends(_AIRLINE_HAD_AFTER_END_RE, text, hung.end()), None)
    return bool(_AIRLINE_HUNG_HAD_RE.search(text, hung.end(), hung_end.start() if hung_end else len(text)))


def _extract_airline_preferences(text: str) -> tuple[Optional[str], Optional[str]]:
    """(preferred, avoided) airlines, each said with a wish or a refusal: "I prefer Emirates", "preferably with Qatar
    Airways or Singapore Airlines" (both, as said: "Qatar Airways or Singapore Airlines"), "Qatar Airways or Singapore
    Airlines preferred", "never again Spirit". The words looked at are the sentence's, back to the list before: a
    refusal of one airline is no refusal of the next one named.

    The airline asked for is a wish too (0.1 of the tracking list, 8 Dec 2026: of the 70 chats of the month that named
    an airline, 62 kept none): said alone ("Delta", "Emirates or Qatar airways": the answer to "any airline in mind?"),
    with "only" ("Turkish airlines only"), as the way to fly ("Fly Emirates", "tickets on Turkish Airlines", "via
    Cathay Pacific or American Airlines"), or by its cabin's name ("United Polaris", "Delta One"). Not a flight had or
    a booking held ("we flew with Delta last time"), a question about it ("why united doesnt list first class on paris
    flights", "What baggage allowance comes with Emirates?"), a person's name ("Ana Monroy") or a place ("United
    States"). A request said negated is a refusal ("I don't want to fly Emirates").

    A refusal stands over a wish for the same airline in one message, whichever is said first: "Please book Delta.
    Actually, no Delta." keeps no preference, so the notes, the summary and the card never show an airline both
    preferred and avoided (CodeRabbit #321); the first wish with an airline left stands, and every airline refused is
    kept, in the order said. Any run of spaces or tabs is read as one space: the patterns' lookbehinds hold one ("and
    then", "Arab Emirates"), so "and  then" ends no negation that "and then" does not (CodeRabbit #321), and every
    line break, a lone CR too, is read as a line's end (_LINE_BREAK_RE) (CodeRabbit #321); the names come back as
    the lead shows them, never as typed. Only the first _AIRLINE_LISTS_READ lists of airlines are read
    (CodeRabbit #321)."""
    text = _HORIZONTAL_SPACE_RE.sub(" ", _LINE_BREAK_RE.sub("\n", text))
    wished: list[list[str]] = []
    refused: list[str] = []
    previous_end = 0
    previous_negated = False   # the list before was refused by a negated request, which a verb joined to it keeps
    previous_neutral = False   # ... or read under a softened one, which a verb joined to it keeps neutral (below)
    # ... its time refused with it, its date said after the names (_AIRLINE_JOINED_AFTER_TIME_RE)
    previous_timed = False
    for start, end, names in _airline_lists(text, _AIRLINE_LISTS_READ):
        last_end = previous_end
        timed, previous_timed = previous_timed, False
        head_from = max(previous_end, start - 40)
        ends = _sentence_starts(text, head_from, start)   # a month's period before its day ends no sentence
        window_from = ends[-1] if ends else head_from
        window = text[window_from:start]
        # The words that can tell of a flight had (_flight_had): the names' clause, back to a comma, an "and", a "but"
        # or the list before, however long, or the short window when it reaches further back; the cues of a request
        # are read in the short window alone. "We flew from New York to London in business class with Delta" tells of
        # a flight, while "We booked the hotel already, now looking for seats with Emirates" asks (CodeRabbit #321).
        # Neither reaches back past a request made now (_AIRLINE_REQUEST_NOW_RE) that governs the names: "My flight was
        # cancelled so please book a new business class ticket on Emirates" asks, while in "We flew, please book a hotel,
        # with Delta" the request is the hotel's, and "flew" is read (CodeRabbit #321).
        clause_ends = [m.end() for m in _clause_ends(_AIRLINE_HAD_AFTER_END_RE, text, previous_end, start)]
        had_from = min(window_from, clause_ends[-1] if clause_ends else previous_end)
        asked_now = [m.start() for m in _AIRLINE_REQUEST_NOW_RE.finditer(text, had_from, start)]
        # The request governs the names when no clause ends between the two: "Please book Delta One, which we flew last
        # time" asks for Delta, while in "Please book a hotel, Delta One, which we flew last time, was great" the
        # request is the hotel's, and the clause hung on Delta One is read (_flight_had) (CodeRabbit #321).
        governs = bool(asked_now) and next(
            _clause_ends(_AIRLINE_HAD_AFTER_END_RE, text, asked_now[-1], start), None) is None
        had_window = text[asked_now[-1] if governs else had_from:start]
        # The names' part of the sentence, back to a comma, an "and", a "but" or the list before, however long: where
        # a negated request is read (_AIRLINE_NEGATED_RE, _AIRLINE_NEGATED_VERB_RE).
        negation_ends = [m.end() for m in _AIRLINE_NEGATION_END_RE.finditer(text, previous_end, start)
                         if not m.group("date")]
        said_from = negation_ends[-1] if negation_ends else previous_end
        previous_end = end
        refusal_ends = [m.end() for m in _REFUSAL_END_RE.finditer(text, window_from, start)]
        clause_from = refusal_ends[-1] if refusal_ends else window_from
        negated = bool(_AIRLINE_NEGATED_RE.search(text, said_from, start))
        # ... a past dislike's negation refuses its names alone, and carries to no flight verb after them: that verb,
        # governed by the "didn't", tells of the past, and neither refuses nor asks for its names (previous_neutral)
        carried = negated and not _AIRLINE_PAST_DISLIKE_RE.search(text, said_from, start)
        # a bare verb joined after names a softened negated request read refuses nothing and asks for nothing, as the
        # first verb does: "I won't necessarily fly Delta or book United" leaves both neutral, while "I won't
        # necessarily fly Delta, but please book United" asks for United; on 79e910e "or book" asked for United
        # (_AIRLINE_NEGATED_WHOLE_VERB_RE) (CodeRabbit #321)
        # ... on one line: a verb on a line of its own after them is no verb joined to them, and "I won't fly
        # Spirit\n\nOr book Delta instead." refuses Spirit alone, where the joined verb read past the line break
        # refused Delta too (_LINE_ANY_BREAK_RE) (CodeRabbit #321)
        joined_here = _LINE_ANY_BREAK_RE.search(text, last_end, start) is None
        if previous_neutral and joined_here and (_AIRLINE_COORDINATED_KEPT_RE.fullmatch(text, last_end, start)
                                                 or _AIRLINE_COORDINATED_SOFT_RE.fullmatch(text, last_end, start)):
            time_after = _time_after(text, end)
            if time_after:
                previous_end = time_after.end()
            continue
        previous_neutral = False
        coordinated = (previous_negated and joined_here
                       and bool(_AIRLINE_COORDINATED_KEPT_RE.fullmatch(text, last_end, start)
                                or (timed and _AIRLINE_JOINED_AFTER_TIME_RE.fullmatch(text, last_end, start)
                                    and not _AIRLINE_OWN_VERB_RE.match(text, end, _line_end(text, end)))))
        softened = (previous_negated and joined_here and not coordinated
                    and bool(_AIRLINE_COORDINATED_SOFT_RE.fullmatch(text, last_end, start)))
        # a softened verb refuses nothing and asks for nothing, and the negation goes on past it: "I won't fly Spirit
        # or necessarily book Delta or fly United" refuses United too (CodeRabbit #321)
        previous_negated = softened
        if softened:
            # "I won't fly Spirit or necessarily book Delta": Delta neither refused nor asked for. A time after the
            # names is read whole here too (below), and the negation goes on from where it ends: "I won't fly Spirit or
            # necessarily book Delta on Friday or fly United" refuses United, as "... book Delta or fly United" does;
            # on 89099c1 it asked for United (CodeRabbit #321)
            time_after = _time_after(text, end)
            if time_after:
                previous_end = time_after.end()
            continue
        time_after = _time_after(text, end) if negated or coordinated else None
        if time_after and not (_refused_in_words(text, clause_from, start) or _AIRLINE_NO_RE.search(window)
                               or _AIRLINE_AVOID_HEADING_RE.search(window)):
            # "I can't fly with Delta on Friday": the date refused (_AIRLINE_TIME_AFTER_RE). The negation goes on past
            # the time, and a verb joined after it is read from where the time ends: "I won't fly Spirit or book Delta
            # on Friday or fly United" refuses United, while "... and please fly United" asks for it. On df267a5 the
            # negation ended at the time, and United was asked for (CodeRabbit #321).
            previous_negated = carried or coordinated
            previous_neutral = negated and not carried
            previous_end = time_after.end()
            previous_timed = previous_negated
            continue
        if (coordinated or _refused_in_words(text, clause_from, start) or _AIRLINE_NO_RE.search(window)
                or _AIRLINE_AVOID_HEADING_RE.search(window) or negated):
            # names joined after a refused time go on as its list: "I can't fly with Delta on Friday, United or with
            # KLM" refuses KLM too, where the time joined the next names alone (CodeRabbit #321, round 50)
            previous_timed = timed and coordinated
            previous_negated = carried or coordinated
            previous_neutral = negated and not carried
            # a refusal of a service the names have refuses the service, not the airline: "I don't want to book Emirates
            # lounge access" and "No Emirates Wi-Fi" decline the service, and say nothing of Emirates, while "I don't
            # want to book Emirates" and "I don't want to book Emirates with lounge access" refuse it (_service_of_names)
            # (CodeRabbit #321)
            if _service_of_names(text, end) or _books_other(text, window, end):
                continue
            # each airline once, by its first name in the list too: "No Qatar Airways or Qatar" refuses Qatar Airways
            # (CodeRabbit #321)
            seen = {_airline_key(r) for r in refused}
            for n in names:
                if _airline_key(n) not in seen:
                    seen.add(_airline_key(n))
                    refused.append(n)
        elif _AIRLINE_NEGATED_VERB_RE.search(text, said_from, start):
            # a negated request with a word between that is not the trip's: neither refused nor asked for, its
            # negation kept for a verb joined after the names, or, softened, neither refusing nor asking for the names
            # such a verb reads (_AIRLINE_NEGATED_WHOLE_VERB_RE, previous_neutral) (CodeRabbit #321); a time after
            # the names is read whole, and the verb from where it ends, as after a negated list (below)
            previous_negated = bool(_AIRLINE_NEGATED_WHOLE_VERB_RE.search(text, said_from, start))
            previous_neutral = not previous_negated
            time_after = _time_after(text, end)
            if time_after:
                previous_end = time_after.end()
            continue
        elif _wish_now(text, window_from, start) or _AIRLINE_LOVE_AFTER_RE.match(text, end, _line_end(text, end)):
            # a word of a wish in a question about a service asks about the service, not for the airline: "Do you like
            # the food on Qatar?", while "I like Qatar" wishes (CodeRabbit #321); and a wish to book a service of the
            # airline's asks for the service: "I'd like to book lounge access on Emirates" (_books_service)
            # (CodeRabbit #321), also said after the names: "I'd like to book Emirates lounge access", while "I'd like
            # to book Emirates with lounge access" asks for Emirates (_AIRLINE_BOOKS_NAMES_RE, _service_of_names)
            # (CodeRabbit #321); and a wish to book what the word after the names says: "I'd like to book an Emirates
            # Palace suite" asks for the suite, while "I'd like to book an Emirates flight" asks for Emirates
            # (_books_other) (CodeRabbit #321)
            if (not _asks_about_service(text, start, end) and not _books_service(text, start)
                    and not (_AIRLINE_BOOKS_NAMES_RE.search(window) and _service_of_names(text, end))
                    and not _books_other(text, window, end)):
                wished.append(names)
        elif not _flight_had(text, had_window, end, governs) and (
                # a request of a service the names have asks for the service, asked or not (CodeRabbit #321), as does
                # a booking of a service before them, in a command as in a question: "Please book lounge access on
                # Emirates" (_books_service) (CodeRabbit #321); "Please book an Emirates flight" asks for the airline
                # (_AIRLINE_BOOK_A_RE) (CodeRabbit #321)
                # ... the words after the names read on their own line (_line_end) (CodeRabbit #321, round 49)
                ((_AIRLINE_ASK_BEFORE_RE.search(window) or _AIRLINE_ASK_AFTER_RE.match(text, end, _line_end(text, end))
                  or (_AIRLINE_BOOK_A_RE.search(window)
                      and _AIRLINE_FLIGHT_AFTER_RE.match(text, end, _line_end(text, end))))
                 and not _asks_about(text, start, end) and not _service_of_names(text, end)
                 and not _books_service(text, start))
                or (_alone_in_its_clause(text, start, end) and not _asks_about_service(text, start, end))):
            wished.append(names)
    avoided = ", ".join(refused) or None
    preferred = next((left for left in (without_airlines(" or ".join(names), avoided, " or ") for names in wished)
                      if left), None)
    return preferred, avoided


def is_comparison_origin(
    utm_source: Optional[str] = None, click_ids: Optional[dict] = None
) -> bool:
    """Did this visitor arrive from a fare-comparison site / kayak network?"""
    source = (utm_source or "").strip().lower()
    if source in COMPARISON_SOURCES:
        return True
    if click_ids:
        if any(click_ids.get(key) for key in COMPARISON_CLICK_IDS):
            return True
        # R2: kayak click id with empty utm_source still counts.
        if not source and (click_ids.get("kayak_click_id") or click_ids.get("kclid")):
            return True
    return False


def infer_paid_source(metadata: Optional[dict]) -> Optional[str]:
    """Click-id fallback when utm_source is empty: gclid→google, fbclid→fb, msclkid→bing."""
    if not metadata:
        return None
    if metadata.get("gclid"):
        return "google"
    if metadata.get("fbclid"):
        return "fb"
    if metadata.get("msclkid"):
        return "bing"
    if metadata.get("kayak_click_id") or metadata.get("kclid"):
        return "kayak"
    return None


def is_numeric_utm(value: Optional[str]) -> bool:
    """fb-style numeric campaign/term ids must never enter the prompt."""
    return bool(value and _NUMERIC_ID_RE.match(str(value).strip()))


def is_own_domain_referrer(referrer: Optional[str]) -> bool:
    if not referrer:
        return False
    lowered = referrer.lower()
    return any(domain in lowered for domain in _OWN_DOMAINS)


def is_mobile_ua(user_agent: Optional[str]) -> bool:
    return bool(user_agent and _MOBILE_UA_RE.search(user_agent))


def is_paid_social(utm_source: Optional[str], metadata: Optional[dict] = None) -> bool:
    source = (utm_source or "").strip().lower()
    if source in ("fb", "facebook", "instagram", "ig"):
        return True
    if metadata and metadata.get("fbclid") and not source:
        return True
    medium = ((metadata or {}).get("utm_medium") or "").strip().lower()
    return source in ("fb", "facebook") and medium in ("paid", "cpc", "cpm", "paidsocial")


def priors_from_keyword(utm_term: Optional[str]) -> dict:
    """Deterministic scan of the search keyword. Hint-only — never a lead field."""
    if not utm_term or is_numeric_utm(utm_term):
        return {}
    text = utm_term.strip().lower()
    if not text:
        return {}
    out: dict = {}

    # Country / city / airport destination hint (longest country slug first).
    padded = f" {re.sub(r'[^a-z0-9]+', ' ', text)} "
    for slug in sorted(_SLUG_COUNTRIES, key=len, reverse=True):
        key = slug.replace("-", " ")
        if f" {key} " in padded:
            out["destination_hint"] = _SLUG_COUNTRIES[slug]
            break
    if "destination_hint" not in out:
        for name in sorted(_SLUG_CITIES, key=len, reverse=True):
            if f" {name} " in padded:
                out["destination_hint"] = _SLUG_CITIES[name]
                break

    if _FIRST_CLASS_KW_RE.search(text):
        out["cabin_interest"] = "first"
        out["persona_prior"] = "experience_seeker"
        out["persona_source"] = "keyword_first_class"
    elif _VALUE_KW_RE.search(text):
        out["persona_prior"] = "value_driven"
        out["persona_source"] = "keyword_value"
    elif _FAMILY_KW_RE.search(text):
        out["persona_prior"] = "needs_based"
        out["persona_source"] = "keyword_family"
        out["confidence"] = "tint"

    return out


def parse_landing_hints(page_path: Optional[str]) -> dict:
    """Name-first landing parse. City beats country beats region (R1).

    The URL type segment lies (amsterdam under /country/) — resolve the slug
    NAME against maps regardless of path type. Hint-only.
    """
    if not page_path:
        return {}
    # Strip trailing numeric ids (/410, /8).
    cleaned = re.sub(r"/\d+/?$", "", page_path.strip())
    slug = re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()
    if not slug:
        return {}

    # Prefer the name after city|country|region when present.
    m = re.search(r"\b(?:city|country|region)\s+(.+)$", slug)
    name_part = (m.group(1) if m else slug).strip()
    padded = f" {name_part} "

    # City first (more specific) — amsterdam under /country/ resolves as city.
    city_matches = [(padded.rfind(f" {name} "), name) for name in _SLUG_CITIES]
    city_matches = [(pos, name) for pos, name in city_matches if pos != -1]
    if city_matches:
        _pos, name = max(city_matches, key=lambda item: (item[0], len(item[1])))
        return {"destination_city": _SLUG_CITIES[name], "landing_kind": "city"}

    # Airport codes in the slug.
    codes = [t.upper() for t in name_part.split() if len(t) == 3 and t.upper() in AIRPORTS]
    if codes:
        code = codes[-1]
        for name, mapped in CITY_TO_CODE.items():
            if mapped == code and len(name) >= 4:
                return {"destination_city": name.title(), "landing_kind": "city"}
        return {"destination_city": code, "landing_kind": "city"}

    # Country.
    for slug_key in sorted(_SLUG_COUNTRIES, key=len, reverse=True):
        key = slug_key.replace("-", " ")
        if f" {key} " in padded or name_part == key:
            country = _SLUG_COUNTRIES[slug_key]
            return {
                "destination_country": country,
                "gateways": _COUNTRY_GATEWAYS.get(country, []),
                "landing_kind": "country",
            }

    # Region.
    for region, countries in _REGION_GATEWAYS.items():
        key = region.replace("-", " ")
        if f" {key} " in padded or name_part == key:
            return {
                "destination_region": region.replace("-", " ").title(),
                "region_countries": countries,
                "landing_kind": "region",
            }

    return {}


def destination_from_path(page_path: Optional[str]) -> Optional[str]:
    """City the landing page was about, or None. A hint only — never a lead field."""
    hints = parse_landing_hints(page_path)
    return hints.get("destination_city")


def destination_country_from_path(page_path: Optional[str]) -> Optional[str]:
    """Country the landing page was about, or None. Separate from the city hint."""
    hints = parse_landing_hints(page_path)
    return hints.get("destination_country")


def campaign_origin_hint(utm_campaign: Optional[str]) -> Optional[str]:
    """R6: campaign 'USA-{X}' → origin hint US."""
    if not utm_campaign or is_numeric_utm(utm_campaign):
        return None
    if _USA_CORRIDOR_RE.search(utm_campaign.strip()):
        return "US"
    return None


def diaspora_triangulation(
    *,
    ip_country: Optional[str],
    phone_country: Optional[str],
    destination_country: Optional[str],
) -> bool:
    """J2: phone ≠ IP AND destination == phone AND corridor in the known set."""
    if not (ip_country and phone_country and destination_country):
        return False
    ip_c = ip_country.strip().upper()
    phone_c = phone_country.strip().upper()
    dest = destination_country.strip().lower()
    if ip_c == phone_c:
        return False
    # Map common ISO / names loosely for the corridor check.
    dest_slug = dest.replace(" ", "-")
    phone_as_dest = {
        "IN": "india", "PH": "philippines", "VN": "vietnam",
        "PK": "pakistan", "BD": "bangladesh", "MX": "mexico",
    }.get(phone_c)
    if not phone_as_dest:
        return False
    if dest_slug != phone_as_dest and dest != phone_as_dest:
        return False
    return phone_as_dest in _DIASPORA_CORRIDORS


def concordance_tier(metadata: Optional[dict], landing: Optional[dict] = None) -> str:
    """R3: HIGH when campaign + keyword + landing agree; MEDIUM one signal; else NONE."""
    meta = metadata or {}
    landing = landing or parse_landing_hints(
        meta.get("page_url") or meta.get("landing_page")
    )
    keyword = priors_from_keyword(meta.get("utm_term"))
    campaign = (meta.get("utm_campaign") or "").strip().lower()

    signals = 0
    if landing.get("destination_country") or landing.get("destination_city") or landing.get("destination_region"):
        signals += 1
    if keyword.get("destination_hint"):
        signals += 1
    if campaign and not is_numeric_utm(campaign):
        signals += 1

    if signals >= 3:
        # Check agreement when we have keyword + landing.
        kw_dest = (keyword.get("destination_hint") or "").lower()
        land_dest = (
            landing.get("destination_country")
            or landing.get("destination_city")
            or landing.get("destination_region")
            or ""
        ).lower()
        if kw_dest and land_dest and (kw_dest in land_dest or land_dest in kw_dest):
            return "high"
        if "oceania" in campaign and landing.get("landing_kind") == "region":
            return "high"
        return "medium"
    if signals == 1:
        return "medium"
    if signals == 2:
        return "medium"
    return "none"


def derive_t0_persona(
    metadata: Optional[dict] = None,
    *,
    occasion: Optional[str] = None,
    message_text: Optional[str] = None,
    visitor_email: Optional[str] = None,
    history_persona: Optional[str] = None,
) -> tuple[Optional[str], Optional[str], str]:
    """t0→type map. Returns (persona, persona_source, confidence).

    confidence is 'frame' (full playbook) or 'tint' (one colored word) or 'none'.
    Occasion ALWAYS overrides. Forbidden: destination alone, product keywords,
    paid-social, device, time of day.
    """
    # LIVE occasion override — silent, always wins.
    if occasion:
        key = occasion.strip().lower()
        if key == "business":
            return "time_is_money", "occasion", "frame"
        if key == "celebration":
            return "experience_seeker", "occasion", "frame"
        if key == "medical":
            return "needs_based", "occasion", "frame"
        if key == "family":
            if message_text and FREQUENT_TRAVEL_RE.search(message_text):
                return "value_driven", "occasion_family_frequent", "frame"
            return "needs_based", "occasion_family", "frame"

    # 1. Returning visitor with confirmed persona.
    if history_persona in (
        "time_is_money", "experience_seeker", "needs_based", "value_driven"
    ):
        return history_persona, "history", "frame"

    meta = metadata or {}
    source = (meta.get("utm_source") or "").strip().lower() or infer_paid_source(meta) or ""
    keyword = priors_from_keyword(meta.get("utm_term"))
    landing = parse_landing_hints(meta.get("page_url") or meta.get("landing_page"))

    # 2. first class in keyword.
    if keyword.get("persona_source") == "keyword_first_class":
        return "experience_seeker", "keyword_first_class", "frame"

    # 3. cheap|deal|price in keyword.
    if keyword.get("persona_source") == "keyword_value":
        return "value_driven", "keyword_value", "frame"

    # 4. comparison network.
    if is_comparison_origin(source or meta.get("utm_source"), meta):
        return "value_driven", "utm_prior", "frame"

    # 5. Full diaspora triangulation only (all three conditions).
    dest_country = landing.get("destination_country") or keyword.get("destination_hint")
    if diaspora_triangulation(
        ip_country=meta.get("ip_country") or meta.get("origin_country_hint"),
        phone_country=meta.get("phone_country") or meta.get("country_code"),
        destination_country=dest_country,
    ):
        return "needs_based", "diaspora_prior", "frame"

    # 6. Corporate email → tint only.
    if visitor_email and "@" in visitor_email:
        domain = visitor_email.rsplit("@", 1)[-1].lower()
        if domain and domain not in _FREE_MAIL:
            return "time_is_money", "corporate_email", "tint"

    # 7. Family words in keyword → tint.
    if keyword.get("persona_source") == "keyword_family":
        return "needs_based", "keyword_family", "tint"

    # 8. Everything else → neutral (including paid-social, device, destination alone).
    return None, None, "none"


def derive_persona(
    occasion: Optional[str] = None,
    message_text: Optional[str] = None,
    utm_source: Optional[str] = None,
    click_ids: Optional[dict] = None,
    metadata: Optional[dict] = None,
    visitor_email: Optional[str] = None,
    history_persona: Optional[str] = None,
) -> tuple[Optional[str], Optional[str]]:
    """(persona, persona_source). Occasion wins; else the t0 map.

    Back-compat: callers that only pass utm_source/click_ids still work — we
    assemble a minimal metadata dict for derive_t0_persona.
    """
    meta = dict(metadata or {})
    if utm_source and "utm_source" not in meta:
        meta["utm_source"] = utm_source
    if click_ids:
        for key, value in click_ids.items():
            meta.setdefault(key, value)

    persona, source, _confidence = derive_t0_persona(
        meta,
        occasion=occasion,
        message_text=message_text,
        visitor_email=visitor_email,
        history_persona=history_persona,
    )
    return persona, source


DREAM_OUTCOMES = {
    "time_is_money": "rested",
    "experience_seeker": "experience",
    "needs_based": "comfort",
    "value_driven": "deal",
}


# ── Correction-path day-only dates (Deborah, TPA→SJU) ────────────────────
# "No returning on the 17th am if possible" burned a client turn: no parser
# handled a day without a month. With the summary's departure as context the
# month/year is resolvable deterministically.
_DAY_ONLY_RETURN_RE = re.compile(
    r"returning\s+(?:on\s+)?(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\b", re.IGNORECASE
)
# Bare form REQUIRES the ordinal suffix — "the 3 of us" must never read as a date.
_DAY_ONLY_BARE_RE = re.compile(r"\bthe\s+(\d{1,2})(?:st|nd|rd|th)\b", re.IGNORECASE)
# Collision guard (Ravi): a number that belongs to a passenger phrase is not a day.
_PAX_PHRASE_RE = re.compile(
    r"\b(\d{1,2}|one|two|three|four|five|six|seven|eight|nine)\s*"
    r"(?:of\s+us|people|passengers|travelers|travellers|pax)\b",
    re.IGNORECASE,
)
_TIME_PREF_MORNING_RE = re.compile(r"\b(?:am|morning)\b", re.IGNORECASE)
_TIME_PREF_EVENING_RE = re.compile(r"\b(?:pm|evening|night)\b", re.IGNORECASE)

# POST-SUMMARY ONLY. "Return", "Returning", "Return glight" (Alistair's
# typo) mean round trip once a summary is on the table — but ONLY in a
# short, return-centric message. Inside a sentence the word means many
# other things ("what is your return policy", "a returning customer",
# "I'll return to you later"), and reading those as a round trip rewrites
# a lead the client never touched.
_CORRECTION_RETURN_RE = re.compile(r"\breturn(?:ing)?\b", re.IGNORECASE)
_RETURN_MAX_WORDS = 4
# The same word with a NEGATION is the opposite instruction: the client is
# cancelling the return, which is a ONE-WAY correction (KAZUO: "Drop the
# return", "no return needed").
_RETURN_CANCEL_RE = re.compile(
    r"\b(?:no|not|dont|don't|do\s+not|without|cancel|drop|remove|skip|forget)\b"
    r"[^.?!]{0,24}\breturn(?:ing)?\b"
    r"|\breturn(?:ing)?\b[^.?!]{0,16}\b(?:not\s+needed|isn'?t\s+needed|cancelled|canceled)\b",
    re.IGNORECASE,
)
# Figures of speech that must never delete a booking field.
_RETURN_IDIOM_RE = re.compile(r"point\s+of\s+no\s+return", re.IGNORECASE)
# Nouns that are not a flight leg.
_RETURN_NOUN_RE = re.compile(
    r"\breturn(?:ing)?\s+(?:the\s+|my\s+|your\s+|a\s+)?"
    r"(?:call|policy|ticket|customer|item|order|favou?r|email|message)\b",
    re.IGNORECASE,
)
# "Oct 1 or Oct 8" / "Oct 1 or the 8th" — alternatives, never a range.
# The word half MUST be a real month: an unconstrained \w+ turned
# "Terminal 5 or Terminal 2" and "gate 5 or gate 6" into date questions.
_ALT_SIDE = (
    rf"(?:(?:{_MONTH_PAT})\s+\d{{1,2}}(?:st|nd|rd|th)?"
    rf"|\d{{1,2}}(?:st|nd|rd|th)\s+(?:of\s+)?(?:{_MONTH_PAT})"
    rf"|the\s+\d{{1,2}}(?:st|nd|rd|th)"
    rf"|\d{{1,2}}(?:st|nd|rd|th)"
    rf"|\d{{4}}-\d{{2}}-\d{{2}})"
)
_ALT_JOIN_RE = re.compile(
    rf"({_ALT_SIDE})\s+or\s+({_ALT_SIDE})", re.IGNORECASE
)


def _date_alternatives(text: str) -> Optional[list[str]]:
    """The two options a client offered, verbatim — the pipeline asks
    which one instead of silently picking the first."""
    m = _ALT_JOIN_RE.search(text)
    if not m:
        return None
    a, b = m.group(1).strip(), m.group(2).strip()
    return [a, b] if a.lower() != b.lower() else None


def _resolve_day_only_return(entities: ExtractedEntities, text: str, departure_iso: str) -> None:
    """Resolve "returning on the 17th" against the summary's departure.

    Guards: a full date with a month already parsed from THIS message wins
    (skip); numbers inside passenger phrases are never days; day must be
    1-31 and produce a real calendar date — nonsense stays unset (the
    re-ask is then correct)."""
    # Time preference survives regardless of whether a date resolves.
    if _TIME_PREF_MORNING_RE.search(text):
        entities.time_preference = "morning"
    elif _TIME_PREF_EVENING_RE.search(text):
        entities.time_preference = "evening"

    # The full-date parsers already spoke — their answer wins.
    if entities.return_date or entities.departure_date:
        return

    pax_spans = [m.span(1) for m in _PAX_PHRASE_RE.finditer(text)]

    def _in_pax_phrase(start: int, end: int) -> bool:
        return any(ps <= start and end <= pe for ps, pe in pax_spans)

    m = _DAY_ONLY_RETURN_RE.search(text)
    if not m:
        m = _DAY_ONLY_BARE_RE.search(text)
    if not m or _in_pax_phrase(*m.span(1)):
        return
    day = int(m.group(1))
    if not 1 <= day <= 31:
        return

    from datetime import date as _date

    try:
        dep = _date.fromisoformat(departure_iso[:10])
    except ValueError:
        return
    # Same month as departure when the day falls after it; else next month.
    year, month = dep.year, dep.month
    if day <= dep.day:
        month += 1
        if month == 13:
            month, year = 1, year + 1
    try:
        resolved = _date(year, month, day)
    except ValueError:
        return  # e.g. Feb 31 — no entity; the re-ask is the right answer
    entities.return_date = resolved.isoformat()
    if entities.trip_type != "multi_city":
        entities.trip_type = "round_trip"


def extract_entities(
    message: str, *, context: dict | None = None, country: str | None = None
) -> ExtractedEntities:
    """Extract structured entities from a visitor chat message.

    context (correction path ONLY — the post-summary probe passes it):
    {"departure_date": "YYYY-MM-DD"} lets day-only return mentions
    ("returning on the 17th") resolve their month/year from the summary's
    departure. Default None — every other call site is unchanged.

    country (the visit's, app.services.phone_country.country_hint): a number
    typed the national way with no trunk 0 ("912345678" from Portugal) is
    taken when its length is that country's (CodeRabbit #270)."""
    entities = ExtractedEntities()
    text = message.strip()

    # 1. Email
    entities.email = email_in(text)

    # 2. Phone (never a date written in digits, nor a booking reference: "ref 2105550100")
    from app.pipeline.callback_intent import follows_reference

    for m in PHONE_RE.finditer(text):
        if not _DATE_LIKE.match(m.group(0).strip()) and not follows_reference(text, m.start()):
            entities.phone = m.group(0).strip()
            break
    if not entities.phone and country:
        # As typed, like every number above: it is placed with the same country where it is saved.
        from app.pipeline.callback_intent import national_candidate

        entities.phone = national_candidate(text, country)

    # 3. Name
    for pattern in NAME_PATTERNS:
        m = pattern.search(text)
        if m:
            entities.name = m.group(1).strip()
            break

    # 4. Airport codes (direct in message)
    codes = [c.group(1) for c in AIRPORT_RE.finditer(text) if c.group(1) in AIRPORTS]
    _unique_codes = list(dict.fromkeys(codes))
    if len(_unique_codes) > 2:
        # Multi-city (conv #1244 "Ali": JFK→CMN→CAI→DEL→JFK became "JFK↔CMN
        # round trip", middle legs lost). Route fields carry the FIRST leg;
        # the full chain rides `itinerary` into the lead notes; return_date
        # is never guessed from a middle leg.
        entities.origin_code = codes[0]
        entities.destination_code = codes[1]
        entities.trip_type = "multi_city"
        # Collapse consecutive repeats: "JFK CMN, CMN CAI, CAI DEL, DEL JFK"
        # reads as the chain JFK→CMN→CAI→DEL→JFK.
        _chain = [codes[0]]
        for _c in codes[1:]:
            if _c != _chain[-1]:
                _chain.append(_c)
        entities.itinerary = "→".join(_chain)
    elif len(codes) >= 2:
        _from_iata = None
        _to_iata = None
        for code in codes:
            if re.search(r'\bfrom\s+' + re.escape(code) + r'\b', text, re.I):
                _from_iata = code
            if re.search(r'\bto\s+' + re.escape(code) + r'\b', text, re.I):
                _to_iata = code
        if _from_iata and _to_iata and _from_iata != _to_iata:
            entities.origin_code = _from_iata
            entities.destination_code = _to_iata
        else:
            entities.origin_code = codes[0]
            entities.destination_code = codes[1]
    elif len(codes) == 1:
        # Context-aware: determine if code is origin or destination
        code = codes[0]
        code_lower = code.lower()
        lower_text = text.lower()
        from_match = re.search(
            r'(?:from|departing|leaving)\s+' + re.escape(code_lower),
            lower_text,
        )
        to_match = re.search(
            r'(?:to|arriving|going\s+to|bound\s+for|heading\s+to)\s+' + re.escape(code_lower),
            lower_text,
        )
        if from_match and not to_match:
            entities.origin_code = code
        elif to_match and not from_match:
            entities.destination_code = code
        # Both or neither matched? Don't assign — let ROUTE_RE / Claude handle it

    # 5. City names → airport codes (fallback if either endpoint still missing)
    if not entities.origin_code or not entities.destination_code:
        m = ROUTE_RE.search(text)
        if m:
            origin = m.group(1).strip().lower()
            origin_iata = CITY_TO_CODE.get(origin) or (
                origin.upper() if origin.upper() in AIRPORTS else None
            )
            dest_iata = _place_at(text, m.start(2))
            if origin_iata and not entities.origin_code:
                entities.origin_code = origin_iata
            if dest_iata and not entities.destination_code:
                entities.destination_code = dest_iata
        if not entities.origin_code or not entities.destination_code:
            m2 = ROUTE_FROM_TO_RE.search(text)
            if m2:
                origin = m2.group(1).strip().lower()
                origin_iata = CITY_TO_CODE.get(origin) or (
                    origin.upper() if origin.upper() in AIRPORTS else None
                )
                dest_iata = _place_at(text, m2.start(2))
                if origin_iata and not entities.origin_code:
                    entities.origin_code = origin_iata
                if dest_iata and not entities.destination_code:
                    entities.destination_code = dest_iata

    # 6. Passengers
    _pax_v2 = flag("PAX_REGEX_V2", True)
    # True when the count names adults only ("2 adults", "my wife and I"), so a
    # child named by age is added to it rather than already inside it.
    _pax_adults_only = False
    # True when "me and my" names the minor as the companion: the count is
    # then one adult plus the minors the ages name, not two adults plus them.
    _pax_minor_companion = False
    m = (PAX_RE_V2 if _pax_v2 else PAX_RE).search(text)
    if m:
        _pax_adults_only = bool(re.search(r'adults?', m.group(0), re.I))
        n = int(m.group(1))
        if 1 <= n <= 9:
            entities.passengers = n
        elif n > 9:
            entities.passengers = 9
    elif SOLO_PAX_RE.search(text) and not SOLO_VETO_RE.search(text):
        entities.passengers = 1
    elif _pax_v2 and SOLO_ONE_ME_RE.search(text) and not SOLO_VETO_RE.search(text):
        entities.passengers = 1
    elif re.search(r'\btwo of us\b|\bme and my\b', text, re.I):
        entities.passengers = 2
        _pax_adults_only = bool(re.search(r'\bme and my\b', text, re.I))
        _pax_minor_companion = _pax_v2 and bool(ME_AND_MY_MINOR_RE.search(text))
    elif _pax_v2 and MY_X_AND_I_RE.search(text):
        entities.passengers = 2
        _pax_adults_only = True

    # Word numbers: "one" as a short answer, "two travelers" anywhere.
    # Bare word-numbers only count in short answers, and never "one way".
    if not entities.passengers:
        wm = (PAX_WORD_RE_V2 if _pax_v2 else PAX_WORD_RE).search(text)
        if wm:
            _has_unit = bool(
                _PAX_WORD_UNIT_V2.search(wm.group(0)) if _pax_v2 else re.search(
                    r'travell?er|passenger|person|people|pax', wm.group(0), re.I
                )
            )
            _short_answer = len(text.split()) <= 3
            _trip_phrase = re.search(r'\bone[\s-]?way\b', text, re.I)
            if _has_unit or (_short_answer and not _trip_phrase):
                entities.passengers = WORD_NUMBERS[wm.group(1).lower()]
                # "one adult and a child": the count names the adults, the child is added to it.
                _pax_adults_only = _pax_v2 and bool(re.search(r'adults?', wm.group(0), re.I))

    # Children/infants — add to adult count if both present
    child_m = CHILD_RE.search(text)
    infant_m = INFANT_RE.search(text)
    children_count = int(child_m.group(1)) if child_m else 0
    infant_count = int(infant_m.group(1)) if infant_m else 0
    # v2: a minor counted in words after the adults ("and a child", "with one baby"). Only on top of a
    # count that names the adults, or of none: "3 passengers with a child" is three, not four.
    child_words = None
    infant_words = None
    if _pax_v2 and (not entities.passengers or _pax_adults_only):
        child_words = None if child_m else CHILD_WORD_RE.search(text)
        infant_words = None if infant_m else INFANT_WORD_RE.search(text)
        if child_words:
            children_count = _WORD_COUNT[child_words.group(1).lower()]
        if infant_words:
            infant_count = _WORD_COUNT[infant_words.group(1).lower()]
    if _pax_v2 and (not child_m or not infant_m) and (not entities.passengers or _pax_adults_only):
        # "2 adults + a 9-year-old": the child is named by an age, not a count.
        # 2–11 is a child fare, under 2 an infant; 12+ is already an adult. A kind counted in words or in digits
        # keeps its count (the age then names that minor); the other kind still comes from the ages: "2 adults
        # and a child plus a 1-year-old" is a child and an infant (CodeRabbit #279). Beside a kind counted, only
        # an age that names a person is one more minor: "2 kids and a 1-year-old" is two children and an infant,
        # "2 kids (5 and 1 years old)" two children (CodeRabbit #279, round 2), "a baby, she'll be 2 years old"
        # one infant. Kids may be babies, so a baby's age set off right after them names one of them.
        _kids = child_m or child_words
        _counted = _kids or infant_m or infant_words
        _ages = [(int(m.group(1)), m.start()) for m in (ADDED_AGE_RE if _counted else AGE_RE).finditer(text)]
        _named = KIDS_NAMED_RE.match(text, _kids.end()) if _kids else None
        # Only the ages inside that span name the kids counted; an age outside it is one more minor.
        _named_from, _named_to = _kids_named_span(text, _named) if _named else (0, 0)
        if not child_m and not child_words:
            children_count = sum(1 for a, _ in _ages if 2 <= a <= 11)
        if not infant_m and not infant_words:
            infant_count = sum(1 for a, at in _ages if a < 2 and not _named_from <= at < _named_to)

    if children_count or infant_count:
        adult_count = entities.passengers or 0
        if _pax_minor_companion:
            adult_count = 1  # "me": the companion is one of the minors
        if not adult_count and (children_count or infant_count):
            adult_count = 1
        entities.passengers = adult_count + children_count + infant_count
        entities.children_count = children_count
        entities.infant_count = infant_count

    # Extended patterns: family, group, couple, solo
    if not entities.passengers:
        fm = FAMILY_RE.search(text)
        if fm:
            entities.passengers = min(9, max(1, int(fm.group(1))))
    if not entities.passengers and _pax_v2:
        fwm = FAMILY_WORD_RE.search(text)
        if fwm:
            entities.passengers = WORD_NUMBERS[fwm.group(1).lower()]
    if not entities.passengers and _pax_v2 and SOLO_SHORT_RE.fullmatch(text):
        entities.passengers = 1
    if not entities.passengers:
        gm = GROUP_RE.search(text)
        if gm:
            entities.passengers = min(9, max(1, int(gm.group(1))))
    if not entities.passengers:
        if COUPLE_RE.search(text):
            entities.passengers = 2
    if not entities.passengers:
        if SOLO_RE.search(text) and not SOLO_VETO_RE.search(text):
            entities.passengers = 1

    # Cap passengers at 9 (CRM API max)
    if entities.passengers and entities.passengers > 9:
        entities.passengers = 9

    # Leading digit + punctuation: "2. Both over 65", "3, all adults"
    if not entities.passengers:
        _lead_match = PAX_LEADING_RE.match(text)
        if _lead_match:
            _val = int(_lead_match.group(1))
            if 1 <= _val <= 9:
                entities.passengers = _val

    # Standalone single digit (1-9) — likely answering "how many passengers?"
    if not entities.passengers:
        standalone_m = re.match(r'^(\d)$', text.strip())
        if standalone_m:
            n = int(standalone_m.group(1))
            if 1 <= n <= 9:
                entities.passengers = n

    # 7. Cabin class: the one the client means, one they would also take, the ones to price to compare, and cabins by
    # traveller or by leg in the client's words (read_cabins).
    _cabins = read_cabins(text)
    if _cabins.cabin:
        entities.cabin_class = _cabins.cabin
    if _cabins.also:
        entities.cabin_alternative = CABIN_NAMES.get(_cabins.also, _cabins.also)
    if _cabins.compare:
        entities.cabin_compare = list(_cabins.compare)
    if _cabins.mix:
        entities.cabin_mix = _cabins.mix

    # 7b. Trip type (one-way vs round-trip) — never demote a detected multi-city
    if entities.trip_type != "multi_city":
        if ONE_WAY_RE.search(text):
            entities.trip_type = "one_way"
        elif ROUND_TRIP_RE.search(text):
            entities.trip_type = "round_trip"

    # 8. Dates
    dep, ret = _extract_dates(text)
    if dep:
        entities.departure_date = dep
    if ret:
        entities.return_date = ret

    # Multi-city: the second date in the message is a MIDDLE-LEG date, not a
    # return (conv #1244 mislabeled CMN→CAI's date as return_date). Leave NULL —
    # the consultant confirms the real final leg on the call.
    if entities.trip_type == "multi_city":
        entities.return_date = None

    # Infer trip_type from return_date if not explicitly stated
    if entities.return_date and not entities.trip_type:
        entities.trip_type = "round_trip"

    # 9. Sales-methodology signals — the occasion we ask for once, and the
    # signals we never ask for but keep when volunteered.
    entities.occasion = _extract_occasion(text)

    bf = BOOKING_FOR_RE.search(text)
    if bf:
        entities.booking_for = bf.group(1).lower()[:20]

    # What the message says of the dates, read with a phone's apostrophe as a keyboard's ("We aren’t flexible") and
    # nothing it says of something else ("flexible on the destination" is the place left open, destination_open below;
    # "I'm not flexible on budget" the price): date_ranges.dates_words (CodeRabbit #301).
    _dates_words = date_ranges.dates_words(text)
    if DATE_NOT_FLEXIBLE_RE.search(_dates_words):
        entities.date_flexible = False
    elif DATE_FLEXIBLE_RE.search(_dates_words):
        entities.date_flexible = True
    elif DATE_FIXED_RE.search(_dates_words):
        entities.date_flexible = False
    # How far the dates move, said in so many words: "Outbound +/- 1 day, return + 2 days or -1 day" (#3969's first
    # message, which the lead kept none of). The ranges say the dates move, whatever else the words say of them.
    _ranges = date_ranges.read(_dates_words)
    if _ranges:
        entities.date_flexible = True
        entities.dates_flex = _ranges.note()
        entities.dates_legs = _ranges.leg_parts() or None
    if DATES_WINDOW_RE.search(text):
        entities.dates_window = True
        entities.date_flexible = True
    entities.stay_length = stay_length_of(text)
    # A rough time where no date was read; an area where no city was; the destination left open.
    if not (entities.departure_date or entities.return_date):
        entities.travel_when = travel_period(text)
    if not entities.destination_code:
        entities.destination_area = area_named(text)
    if DESTINATION_OPEN_RE.search(text):
        entities.destination_open = True

    if NONSTOP_RE.search(text):
        entities.nonstop_only = True
    else:
        entities.max_stops = max_stops_of(text)

    entities.airline_preference, entities.airline_avoid = _extract_airline_preferences(text)

    seen = PRICE_SEEN_RE.search(text)
    if seen:
        entities.price_seen = _normalize_amount(seen.group(1), seen.group(2))

    budget = BUDGET_RE.search(text)
    if budget and not (seen and seen.start() <= budget.start() <= seen.end()):
        entities.budget_hint = _normalize_amount(budget.group(1), budget.group(2))

    call_time = CALL_TIME_RE.search(text)
    if call_time:
        entities.best_call_time = call_time.group(1).strip().rstrip(".")[:40]

    entities.contact_channel = contact_channel_of(text)
    entities.call_first = call_first_of(text)
    entities.needs = needs_of(text)

    # Correction-path only: day-only return mentions resolve against the
    # summary's departure. Runs AFTER the normal parsers so a full date
    # with a month always wins.
    if context and context.get("departure_date"):
        _resolve_day_only_return(entities, text, context["departure_date"])

    # We ASKED "when would you fly back?" — the answer is a return date,
    # whatever shape it takes. Reading it as a departure moved the
    # outbound and re-triggered the same question every turn.
    if context and context.get("expect") == "return":
        if entities.departure_date and not entities.return_date:
            entities.return_date = entities.departure_date
            entities.departure_date = None
        if entities.return_date and entities.trip_type != "multi_city":
            entities.trip_type = "round_trip"

    # Correction-path only (context given): after a summary, a bare
    # "Return" / "Return glight" IS a round-trip correction — Alistair
    # said it twice and the pipeline heard nothing. Mid-collection the
    # same word is ambiguous ("I'll return the call"), so this never
    # runs there.
    if context is not None:
        if not entities.trip_type:
            _words = len(text.split())
            if _RETURN_IDIOM_RE.search(text):
                pass  # "point of no return" is not a booking instruction
            elif _RETURN_CANCEL_RE.search(text):
                # "No return needed" is a ONE-WAY correction, not a round
                # trip. Reading it as round trip made the pipeline argue
                # with the client and re-ask forever.
                entities.trip_type = "one_way"
            elif (
                _CORRECTION_RETURN_RE.search(text)
                and not _RETURN_NOUN_RE.search(text)
                and "?" not in text
                and _words <= _RETURN_MAX_WORDS
            ):
                entities.trip_type = "round_trip"
        # "Oct 1 or Oct 8" — two dates joined by OR are ALTERNATIVES, not
        # a range. Picking one silently is how a client ends up booked on
        # a day they never chose.
        _alts = _date_alternatives(text)
        if _alts:
            entities.date_alternatives = _alts

    found = [k for k in ["email", "phone", "name", "origin_code", "destination_code",
                          "passengers", "cabin_class", "cabin_alternative", "cabin_compare", "cabin_mix",
                          "departure_date", "return_date",
                          "trip_type", "occasion", "booking_for", "nonstop_only", "max_stops", "dates_window",
                          "stay_length", "airline_preference",
                          "airline_avoid", "budget_hint", "price_seen", "best_call_time",
                          "contact_channel", "call_first", "time_preference", "needs"]
             if getattr(entities, k) is not None]
    if found:
        logger.info(f"Entities extracted: {', '.join(found)}")

    return entities


def extract_kb_keywords(message: str) -> list[str]:
    """Extract meaningful keywords for KB search (stopwords removed)."""
    words = re.findall(r'[a-zA-Z]{3,}', message.lower())
    keywords = [w for w in words if w not in STOPWORDS]

    # Boost airport codes
    codes = [c.group(1).lower() for c in AIRPORT_RE.finditer(message) if c.group(1) in AIRPORTS]
    keywords = codes + [k for k in keywords if k not in codes]

    return keywords[:5]
