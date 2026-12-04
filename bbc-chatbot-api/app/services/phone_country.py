"""Where the client probably is, for a phone number typed without its country code.

Chat #3296 (17 Nov 2026): a client in Australia typed his mobile the local way (04…). The extractor
did not take it (it knew only US shapes and numbers with +), the operator dialled it as it stood, and
the call failed. format_phone_international put "+1" before every 10-digit number, so even once taken
it would have become an impossible US number.

The country comes from what the widget reports: the device's time zone (metadata.tz "Australia/Adelaide")
first, then an edge header if one exists (metadata.ip_country), then the browser's language
(metadata.browser_lang "en-AU"; #4218: "en-GB" on a device in Miami). It is only a hint for numbers that
carry no country of their own: a number with + or 00 keeps its own.
"""

from __future__ import annotations

import re
from typing import Optional

# ISO 3166-1 alpha-2 → calling code, for the countries business-class clients write from.
CALLING_CODES: dict[str, str] = {
    "US": "1", "CA": "1", "PR": "1", "GB": "44", "IE": "353", "AU": "61", "NZ": "64", "FR": "33",
    "DE": "49", "ES": "34", "IT": "39", "PT": "351", "NL": "31", "BE": "32", "CH": "41", "AT": "43",
    "SE": "46", "NO": "47", "DK": "45", "FI": "358", "PL": "48", "CZ": "420", "GR": "30", "RO": "40",
    "MD": "373", "UA": "380", "HU": "36", "TR": "90", "IL": "972", "AE": "971", "SA": "966", "QA": "974",
    "KW": "965", "EG": "20", "ZA": "27", "NG": "234", "KE": "254", "MA": "212", "IN": "91", "PK": "92",
    "BD": "880", "LK": "94", "PH": "63", "SG": "65", "MY": "60", "TH": "66", "VN": "84", "ID": "62",
    "JP": "81", "KR": "82", "CN": "86", "HK": "852", "TW": "886", "MX": "52", "BR": "55", "AR": "54",
    "CL": "56", "CO": "57", "PE": "51", "SV": "503", "GT": "502", "HN": "504", "CR": "506", "PA": "507",
    "DO": "1", "JM": "1", "EC": "593", "VE": "58", "UY": "598",
    # The rest of the North American plan (+1): islands whose devices report their own time zone.
    "AG": "1", "AI": "1", "BB": "1", "BS": "1", "DM": "1", "GD": "1", "KN": "1", "KY": "1", "LC": "1", "MS": "1",
    "TC": "1", "TT": "1", "VC": "1", "VG": "1", "VI": "1", "SX": "1", "BM": "1", "GU": "1", "MP": "1", "AS": "1",
}

# IANA time zones of those countries (the widget's Intl time zone), as tzdata's zone.tab assigns them. Exact
# names only: CodeRabbit #314 found the old catch-all "America/" -> US reading America/Recife (Brazil) as the US,
# so a São Paulo mobile typed without its code became +1. A zone not listed here says nothing, and the edge's
# country and the browser's language decide. tests/test_phone_country.py checks this table against zone.tab.
_ZONES: dict[str, tuple[str, ...]] = {
    "AE": ("Asia/Dubai",),
    "AG": ("America/Antigua",),
    "AI": ("America/Anguilla",),
    "AS": ("Pacific/Pago_Pago",),
    "AT": ("Europe/Vienna",),
    "AU": ("Antarctica/Macquarie",),
    "BB": ("America/Barbados",),
    "BD": ("Asia/Dhaka",),
    "BE": ("Europe/Brussels",),
    "BM": ("Atlantic/Bermuda",),
    "BR": ("America/Araguaina", "America/Bahia", "America/Belem", "America/Boa_Vista", "America/Campo_Grande",
        "America/Cuiaba", "America/Eirunepe", "America/Fortaleza", "America/Maceio", "America/Manaus",
        "America/Noronha", "America/Porto_Velho", "America/Recife", "America/Rio_Branco", "America/Santarem",
        "America/Sao_Paulo"),
    "BS": ("America/Nassau",),
    "CA": ("America/Atikokan", "America/Blanc-Sablon", "America/Cambridge_Bay", "America/Creston", "America/Dawson",
        "America/Dawson_Creek", "America/Edmonton", "America/Fort_Nelson", "America/Glace_Bay", "America/Goose_Bay",
        "America/Halifax", "America/Inuvik", "America/Iqaluit", "America/Moncton", "America/Rankin_Inlet",
        "America/Regina", "America/Resolute", "America/St_Johns", "America/Swift_Current", "America/Toronto",
        "America/Vancouver", "America/Whitehorse", "America/Winnipeg"),
    "CH": ("Europe/Zurich",),
    "CL": ("America/Coyhaique", "America/Punta_Arenas", "America/Santiago", "Pacific/Easter"),
    "CN": ("Asia/Shanghai", "Asia/Urumqi"),
    "CO": ("America/Bogota",),
    "CR": ("America/Costa_Rica",),
    "CZ": ("Europe/Prague",),
    "DE": ("Europe/Berlin", "Europe/Busingen"),
    "DK": ("Europe/Copenhagen",),
    "DM": ("America/Dominica",),
    "DO": ("America/Santo_Domingo",),
    "EC": ("America/Guayaquil", "Pacific/Galapagos"),
    "EG": ("Africa/Cairo",),
    "ES": ("Africa/Ceuta", "Atlantic/Canary", "Europe/Madrid"),
    "FI": ("Europe/Helsinki",),
    "FR": ("Europe/Paris",),
    "GB": ("Europe/London",),
    "GD": ("America/Grenada",),
    "GR": ("Europe/Athens",),
    "GT": ("America/Guatemala",),
    "GU": ("Pacific/Guam",),
    "HK": ("Asia/Hong_Kong",),
    "HN": ("America/Tegucigalpa",),
    "HU": ("Europe/Budapest",),
    "ID": ("Asia/Jakarta", "Asia/Jayapura", "Asia/Makassar", "Asia/Pontianak"),
    "IE": ("Europe/Dublin",),
    "IL": ("Asia/Jerusalem",),
    "IN": ("Asia/Kolkata",),
    "IT": ("Europe/Rome",),
    "JM": ("America/Jamaica",),
    "JP": ("Asia/Tokyo",),
    "KE": ("Africa/Nairobi",),
    "KN": ("America/St_Kitts",),
    "KR": ("Asia/Seoul",),
    "KW": ("Asia/Kuwait",),
    "KY": ("America/Cayman",),
    "LC": ("America/St_Lucia",),
    "LK": ("Asia/Colombo",),
    "MA": ("Africa/Casablanca",),
    "MD": ("Europe/Chisinau",),
    "MP": ("Pacific/Saipan",),
    "MS": ("America/Montserrat",),
    "MX": ("America/Bahia_Banderas", "America/Cancun", "America/Chihuahua", "America/Ciudad_Juarez",
        "America/Hermosillo", "America/Matamoros", "America/Mazatlan", "America/Merida", "America/Mexico_City",
        "America/Monterrey", "America/Ojinaga", "America/Tijuana"),
    "MY": ("Asia/Kuala_Lumpur", "Asia/Kuching"),
    "NG": ("Africa/Lagos",),
    "NL": ("Europe/Amsterdam",),
    "NO": ("Europe/Oslo",),
    "NZ": ("Pacific/Auckland", "Pacific/Chatham"),
    "PA": ("America/Panama",),
    "PE": ("America/Lima",),
    "PH": ("Asia/Manila",),
    "PK": ("Asia/Karachi",),
    "PL": ("Europe/Warsaw",),
    "PR": ("America/Puerto_Rico",),
    "PT": ("Atlantic/Azores", "Atlantic/Madeira", "Europe/Lisbon"),
    "QA": ("Asia/Qatar",),
    "RO": ("Europe/Bucharest",),
    "SA": ("Asia/Riyadh",),
    "SE": ("Europe/Stockholm",),
    "SG": ("Asia/Singapore",),
    "SV": ("America/El_Salvador",),
    "SX": ("America/Lower_Princes",),
    "TC": ("America/Grand_Turk",),
    "TH": ("Asia/Bangkok",),
    "TR": ("Europe/Istanbul",),
    "TT": ("America/Port_of_Spain",),
    "TW": ("Asia/Taipei",),
    "UA": ("Europe/Kyiv",),
    "US": ("America/Adak", "America/Anchorage", "America/Boise", "America/Chicago", "America/Denver",
        "America/Detroit", "America/Juneau", "America/Los_Angeles", "America/Menominee", "America/Metlakatla",
        "America/New_York", "America/Nome", "America/Phoenix", "America/Sitka", "America/Yakutat", "Pacific/Honolulu"),
    "UY": ("America/Montevideo",),
    "VC": ("America/St_Vincent",),
    "VE": ("America/Caracas",),
    "VG": ("America/Tortola",),
    "VI": ("America/St_Thomas",),
    "VN": ("Asia/Ho_Chi_Minh",),
    "ZA": ("Africa/Johannesburg",),
}
# Whole areas of one country, and the older names browsers still report (ICU keeps "Asia/Calcutta").
_ZONE_AREAS: tuple[tuple[str, str], ...] = (
    ("Australia/", "AU"), ("America/Argentina/", "AR"), ("America/Indiana/", "US"), ("America/Kentucky/", "US"),
    ("America/North_Dakota/", "US"), ("US/", "US"), ("Canada/", "CA"),
)
_ZONE_ALIASES: dict[str, str] = {
    "Asia/Calcutta": "IN", "Asia/Saigon": "VN", "Europe/Kiev": "UA", "Asia/Tel_Aviv": "IL", "Europe/Belfast": "GB",
    "Asia/Istanbul": "TR", "Asia/Chongqing": "CN", "Asia/Chungking": "CN", "Asia/Harbin": "CN", "Asia/Kashgar": "CN",
    "Asia/Ujung_Pandang": "ID", "America/Buenos_Aires": "AR", "America/Catamarca": "AR", "America/Cordoba": "AR",
    "America/Jujuy": "AR", "America/Mendoza": "AR", "America/Indianapolis": "US", "America/Fort_Wayne": "US",
    "America/Louisville": "US", "America/Coral_Harbour": "CA", "America/Montreal": "CA", "America/Ensenada": "MX",
    "America/Santa_Isabel": "MX", "America/Porto_Acre": "BR", "America/Virgin": "VI", "Pacific/Samoa": "AS",
    "US/Samoa": "AS",
}
_TZ_COUNTRY: dict[str, str] = {
    **{zone: iso for iso, zones in _ZONES.items() for zone in zones},
    **_ZONE_ALIASES,
}


def tz_country(tz: str) -> Optional[str]:
    """The country of an IANA time zone, or None when the zone is not one of ours."""
    tz = (tz or "").strip()
    if not tz:
        return None
    if tz in _TZ_COUNTRY:
        return _TZ_COUNTRY[tz]
    for prefix, iso in _ZONE_AREAS:
        if tz.startswith(prefix):
            return iso
    return None


_LANG_REGION = re.compile(r"^[a-z]{2,3}[-_]([A-Za-z]{2})\b")


def country_hint(metadata: Optional[dict]) -> Optional[str]:
    """ISO alpha-2 of where the client probably is, or None when nothing says.

    The device's time zone first, then the edge's country, then the browser's language. #4218 (4 Dec 2026): a
    client in Miami with a browser set to British English ("en-GB", time zone America/New_York) typed her US
    number without its code; read by the language, it became +44 and reached the CRM that way. The language says
    which English someone prefers; the time zone says where the device is."""
    meta = metadata or {}
    from_tz = tz_country(str(meta.get("tz") or ""))
    if from_tz:
        return from_tz
    ip = str(meta.get("ip_country") or "").strip().upper()
    if ip in CALLING_CODES:
        return ip
    m = _LANG_REGION.match(str(meta.get("browser_lang") or "").strip())
    if m and m.group(1).upper() in CALLING_CODES:
        return m.group(1).upper()
    return None


def calling_code(country: Optional[str]) -> Optional[str]:
    return CALLING_CODES.get((country or "").strip().upper()) if country else None


def known_country(country: Optional[str]) -> Optional[str]:
    """The ISO alpha-2 the client chose (the booking form's country), when it is one we can dial."""
    iso = (country or "").strip().upper() if isinstance(country, str) else ""
    return iso if iso in CALLING_CODES else None


# How many digits a number has after its country code, per calling code, when it does not start with a
# trunk 0 (CodeRabbit #270: '912345678' typed in Portugal became '+912345678', an Indian code). That many
# digits, typed without + or 00, is a national number; the code followed by that many is the number with
# its own code, typed without the +. Mobile lengths first: a client types the number they are reached on.
NATIONAL_LENGTHS: dict[str, tuple[int, int]] = {
    "44": (9, 10), "353": (7, 9), "61": (9, 9), "64": (8, 10), "33": (9, 9), "49": (6, 11), "34": (9, 9),
    "39": (9, 10), "351": (9, 9), "31": (9, 9), "32": (8, 9), "41": (9, 9), "43": (7, 13), "46": (7, 9),
    "47": (8, 8), "45": (8, 8), "358": (6, 10), "48": (9, 9), "420": (9, 9), "30": (10, 10), "40": (9, 9),
    "373": (8, 8), "380": (9, 9), "36": (8, 9), "90": (10, 10), "972": (8, 9), "971": (8, 9),
    "966": (8, 9), "974": (8, 8), "965": (8, 8), "20": (8, 10), "27": (9, 9), "234": (8, 10),
    "254": (9, 9), "212": (9, 9), "91": (10, 10), "92": (9, 10), "880": (8, 10), "94": (9, 9),
    "63": (8, 10), "65": (8, 8), "60": (8, 10), "66": (8, 9), "84": (9, 10), "62": (8, 12),
    "81": (9, 10), "82": (8, 10), "86": (8, 11), "852": (8, 8), "886": (8, 9), "52": (10, 10),
    "55": (10, 11), "54": (10, 11), "56": (9, 9), "57": (10, 10), "51": (8, 9), "503": (8, 8),
    "502": (8, 8), "504": (8, 8), "506": (8, 8), "507": (7, 8), "593": (8, 9), "58": (10, 10),
    "598": (8, 8),
}

# Where the leading 0 is part of the number, dialled from abroad too: Italy's landlines
# ("02 1234 5678" is +39 02 1234 5678, not +39 2 1234 5678).
KEEPS_LEADING_ZERO: frozenset[str] = frozenset({"39"})

# The calling codes above: no one of them begins another (E.164 codes are a prefix code).
_CODES: frozenset[str] = frozenset(CALLING_CODES.values())


def without_trunk_zero(digits: str) -> str:
    """A number written with its country code and the trunk 0 still in it, as it is dialled at home:
    "+61-0412345678" (#4002, 1 Dec 2026: the lead and the CRM got +610…, a number no phone can call),
    "+44 (0)20 7946 0958". `digits`: the number after the + or the 00, digits only.

    The 0 goes only for a code we know that does not keep it (Italy does), and only when what is left has the
    country's length while the number with the 0 does not. Anything else is returned as written: a code we do not
    know, a length that fits both ways or neither."""
    for size in (3, 2, 1):
        code = digits[:size]
        if code not in _CODES:
            continue
        national = digits[size:]
        lengths = NATIONAL_LENGTHS.get(code)
        if code in KEEPS_LEADING_ZERO or not lengths or not national.startswith("0"):
            return digits
        lo, hi = lengths
        if not lo <= len(national) <= hi and lo <= len(national) - 1 <= hi:
            return code + national[1:]
        return digits
    return digits
