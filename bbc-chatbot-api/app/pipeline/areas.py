"""Which known cities lie in an area a page or a client names ("Europe", "Japan"), for the answer to "Where are you
flying from, and where in Europe are you headed?" (after_contact.answer_to_ask, 29 Nov 2026): "Rome" is where they
go, "Chicago" where they fly from.

The codes are CITY_TO_CODE's (entity_extractor), by its own region comments and the landing pages' gateways
(_COUNTRY_GATEWAYS), with the airports a capital typed code names. An area not listed here is unknown: its answer is
left to the AI's reading and the agent's, never guessed.
"""

from __future__ import annotations

from typing import Optional

_EUROPE = frozenset({
    "LHR", "CDG", "FCO", "MXP", "LIN", "FRA", "AMS", "MAD", "BCN", "IST", "ZRH", "VIE", "MUC", "DUB", "LIS", "CPH",
    "ATH", "WAW", "PRG", "BUD", "OTP", "HEL", "OSL", "ARN", "BRU", "NCE", "LYO", "EDI", "MAN", "BER", "VCE", "FLR",
    "NAP", "CTA", "OPO", "AGP", "SVQ", "GVA", "KRK", "TIA", "TGD", "KEF", "SOU", "JTR", "JMK", "HER", "KIV", "BEG",
    "KBP", "TLL", "RIX", "VNO", "SOF", "ZAG",
})
_MIDDLE_EAST = frozenset({"DXB", "DOH", "AUH", "RUH", "JED", "MCT", "KWI", "AMM", "TLV", "BEY", "IST"})
# The Middle East is Western Asia (UN M49): "Dubai" answers "where in Asia are you headed?" as the place, not as
# where the client flies from (CodeRabbit #301). Each stays in the Middle East too, and Istanbul in Europe.
_ASIA = frozenset({
    "SIN", "HKG", "NRT", "HND", "KIX", "ICN", "PEK", "PVG", "CAN", "TPE", "BKK", "KUL", "CGK", "MNL", "DEL", "BOM",
    "MAA", "CCU", "BLR", "HYD", "GOI", "AMD", "LHE", "KHI", "ISB", "DAC", "COK", "CJB", "ATQ", "CMB", "KTM", "MLE",
    "SGN", "HAN", "DAD", "CEB", "DVO", "DPS", "HKT", "CNX", "TAS",
}) | _MIDDLE_EAST
_OCEANIA = frozenset({"SYD", "MEL", "BNE", "PER", "ADL", "AKL"})
_SOUTH_AMERICA = frozenset({"GRU", "GIG", "EZE", "LIM", "BOG", "SCL", "POA"})
_AFRICA = frozenset({"CAI", "JNB", "CPT", "NBO", "LOS", "ACC", "CMN", "RAK", "ADD", "DAR", "KGL", "DLA", "NSI", "MRU",
                     "SEZ"})
_CARIBBEAN = frozenset({"PUJ", "CUN", "SAL", "GUA", "BZE", "PTY"})
# Where most BBC clients fly from: a city here is never inside the areas above.
NORTH_AMERICA = frozenset({
    "ABQ", "ALB", "AMA", "ANC", "ATL", "AUS", "BNA", "BOS", "BUF", "BWI", "CLE", "CLT", "CMH", "CVG", "DAY", "DEN",
    "DFW", "DSM", "DTW", "EWR", "FAT", "FLL", "GEG", "GRR", "HNL", "IAD", "IAH", "IND", "ITO", "JAX", "JFK", "LAS",
    "LAX", "LGA", "LIT", "MCI", "MCO", "MEM", "MEX", "MIA", "MKE", "MSP", "MSY", "MYR", "OAK", "OKC", "OMA", "ORD",
    "ORF", "PDX", "PHL", "PHX", "PIT", "PNS", "RDU", "RIC", "RNO", "RSW", "SAN", "SAT", "SDF", "SEA", "SFO", "SLC",
    "SMF", "STL", "TPA", "TUS", "TYS", "YEG", "YOW", "YUL", "YVR", "YYC", "YYZ",
})

_COUNTRIES: dict[str, frozenset] = {
    "India": frozenset({"DEL", "BOM", "BLR", "MAA", "CCU", "HYD", "GOI", "AMD", "COK", "CJB", "ATQ"}),
    "Japan": frozenset({"NRT", "HND", "KIX"}),
    "Thailand": frozenset({"BKK", "HKT", "CNX"}),
    "Italy": frozenset({"FCO", "MXP", "LIN", "VCE", "FLR", "NAP", "CTA"}),
    "France": frozenset({"CDG", "NCE", "LYO"}),
    "Spain": frozenset({"MAD", "BCN", "AGP", "SVQ"}),
    "Greece": frozenset({"ATH", "HER", "JTR", "JMK"}),
    "UK": frozenset({"LHR", "MAN", "EDI", "SOU"}),
    "Germany": frozenset({"FRA", "MUC", "BER"}),
    "Australia": frozenset({"SYD", "MEL", "BNE", "PER", "ADL"}),
    "New Zealand": frozenset({"AKL"}),
    "UAE": frozenset({"DXB", "AUH"}),
    "Singapore": frozenset({"SIN"}),
    "China": frozenset({"PEK", "PVG", "CAN"}),
    "Vietnam": frozenset({"SGN", "HAN", "DAD"}),
    "Philippines": frozenset({"MNL", "CEB", "DVO"}),
    "Brazil": frozenset({"GRU", "GIG", "POA"}),
    "Argentina": frozenset({"EZE"}),
    "South Africa": frozenset({"JNB", "CPT"}),
    "Turkey": frozenset({"IST"}),
    "Portugal": frozenset({"LIS", "OPO"}),
    "Indonesia": frozenset({"CGK", "DPS"}),
    "Malaysia": frozenset({"KUL"}),
    "South Korea": frozenset({"ICN"}),
    "Egypt": frozenset({"CAI"}),
    "Mexico": frozenset({"MEX", "CUN"}),
    "Pakistan": frozenset({"KHI", "ISB", "LHE"}),
    "Bangladesh": frozenset({"DAC"}),
}

AREAS: dict[str, frozenset] = {
    "Europe": _EUROPE, "Asia": _ASIA, "Middle East": _MIDDLE_EAST, "Oceania": _OCEANIA,
    "South America": _SOUTH_AMERICA, "Africa": _AFRICA, "Caribbean": _CARIBBEAN, **_COUNTRIES,
}


_KNOWN = frozenset().union(NORTH_AMERICA, *AREAS.values())


def in_area(code: Optional[str], area: Optional[str]) -> Optional[bool]:
    """True when the city `code` lies in `area`, False when it is known to lie elsewhere, None when the area or the
    city is not one this module knows (Tbilisi for Europe or Asia: neither)."""
    members = AREAS.get(str(area or "").strip())
    code = (code or "").upper()
    if not members or not code:
        return None
    if code in members:
        return True
    return False if code in _KNOWN else None
