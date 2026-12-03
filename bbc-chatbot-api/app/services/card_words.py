"""The fixed words after the card: where the agent should write, and what happens next (18 Nov 2026).

From the "12 probleme Kayak și chat" debate, with the owner's word on the channel: "tu doar spune ca ii
vom scrie, unde: pe email și WhatsApp" — no business number to message; the client says where the agent
should write and leaves that one contact. 20 Nov 2026, the owner: SMS in place of WhatsApp everywhere
("peste tot în loc de WhatsApp să fie SMS"): the agents text from the company's number, and a US visitor
— most of them — has texts, while about a third has WhatsApp. English says "text", Spanish and French
"SMS", as people there say it. A WhatsApp tap from a widget still cached from before (a day at most) is
still answered as WhatsApp: that client typed a number into a field that said WhatsApp.

- A2 (ADR-5a, ADR-10a): the yes on a card that knows the whole trip is answered at once, without the
  model: the trip said back, what happens next, and the buttons SMS, Email and — while the team is
  at work (the Team line) — "I'll wait here" (ADR-5b). In 24 of 25 card chats Alex's first answer asked
  for the email, 6.4 s after the tap, and 7 of the 25 left right there.
- The answer to a channel the client picked: the contact said back with when the agent writes (the Team
  line's promise, ADR-2d) — never a second contact asked for (ADR-5, ADR-8).
- B2 (ADR-6e): "an agent can join you here in about a minute" only while one is online.
- B1 (ADR-6d): one message as a client with no contact leaves, the buttons with it.
- D1 (ADR-4a): the row beside the site's quote form after it refused a send (proactive_i18n: "row").
- C1/C2 (ADR-3a/3b): the card's own channel button, and the pill that stays after "Not now".
- The field side of the owner's contact test (22 Nov 2026, contact_field_test): the yes names one channel and asks
  for its contact, with the field open under it; "Get a fare quote" on a card that knows no whole trip is
  answered at once, contact first, and the trip is asked after it.

English, Spanish and French, like the card (ADR-9b). No amount anywhere (owner, 18 Nov): the price the
client says is kept for the agent, never repeated. No long dash either (owner, 20 Nov: it reads as a machine's;
app.ai.output_guard.no_long_dash takes it out of everything stored, and these words never had to lose it).
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import NamedTuple, Optional

logger = logging.getLogger(__name__)

CHANNELS: tuple[str, ...] = ("sms", "email")
# What a button does, beside its label: the widget acts on the kind, whatever the language.
KINDS: tuple[str, ...] = ("sms", "email", "wait", "change")

_BUTTONS: dict[str, dict[str, str]] = {
    "sms": {"en": "Text message", "es": "SMS", "fr": "SMS"},
    "email": {"en": "Email", "es": "Correo", "fr": "E-mail"},
    "wait": {"en": "I'll wait here", "es": "Espero aquí", "fr": "J'attends ici"},
    "change": {"en": "Change details", "es": "Cambiar detalles", "fr": "Modifier"},
}
# The card's own channel button (C1) and the pill after "Not now" (C2): SMS on a phone, email on a
# computer (ADR-3a); the row beside the refused form (D1) offers both.
_CARD_CHANNEL: dict[str, dict[str, str]] = {
    "sms": {"en": "Fares by text", "es": "Tarifas por SMS", "fr": "Tarifs par SMS"},
    "email": {"en": "Email me fares", "es": "Tarifas por correo", "fr": "Tarifs par e-mail"},
}

# The card's yes says where the fares go when its answer opens a field (25 Nov, the owner: "100 de procente"). On
# 24-25 Nov 19 of the 24 card chats lost without a contact had tapped "Yes, send me fares" and left at the email
# question that came with it, most within 30 s: the button promised fares and the answer asked for something. Where
# the answer asks the client to choose (no field), the yes stays as it was.
_YES: dict[str, dict[str, str]] = {
    "send": {"en": "Yes, send me fares", "es": "Sí, envíenme tarifas", "fr": "Oui, envoyez-moi les tarifs"},
    "email": {"en": "Yes, email me the fares", "es": "Sí, envíenme las tarifas por correo",
              "fr": "Oui, envoyez-moi les tarifs par e-mail"},
    "sms": {"en": "Yes, text me the fares", "es": "Sí, envíenme las tarifas por SMS",
            "fr": "Oui, envoyez-moi les tarifs par SMS"},
}

_CONFIRM: dict[str, dict[str, str]] = {
    "en": {
        "fares": ("Got it, {line}. Private fares aren't published, so an agent checks them for exactly this trip and "
                  "writes to you. Where should they write: by text or by email?"),
        "beat": ("Got it, {line}. An agent will check if they can beat the price you saw, and write to you. "
                 "Where should they write: by text or by email?"),
    },
    "es": {
        "fares": ("Perfecto: {line}. Las tarifas privadas no se publican, así que un agente las consulta para "
                  "exactamente este viaje y le escribe. ¿Dónde le escribe: SMS o correo?"),
        "beat": ("Perfecto: {line}. Un agente revisará si puede mejorar el precio que vio y le escribirá. "
                 "¿Dónde le escribe: SMS o correo?"),
    },
    "fr": {
        "fares": ("Parfait : {line}. Les tarifs privés ne sont pas publiés, alors un agent les vérifie pour exactement "
                  "ce voyage et vous écrit. Où doit-il vous écrire : SMS ou e-mail ?"),
        "beat": ("Parfait : {line}. Un agent vérifiera s'il peut faire mieux que le prix que vous avez vu, "
                 "et vous écrira. Où doit-il vous écrire : SMS ou e-mail ?"),
    },
}

# The field side of the owner's contact test (contact_field_test, 22 Nov 2026): the yes opens the field at once,
# so the words say where the fares go and ask for that one contact. The other channel stays one tap away (the
# buttons, shown when the client goes back from the field).
_CONFIRM_FIELD: dict[str, dict[tuple[str, str], str]] = {
    "en": {
        ("fares", "sms"): ("Got it, {line}. Private fares aren't published, so an agent checks them for exactly this "
                           "trip and texts them to you. What's your mobile number?"),
        ("fares", "email"): ("Got it, {line}. Private fares aren't published, so an agent checks them for exactly this "
                             "trip and emails them to you. What's your email address?"),
        ("beat", "sms"): ("Got it, {line}. An agent will check if they can beat the price you saw, and text you. "
                          "What's your mobile number?"),
        ("beat", "email"): ("Got it, {line}. An agent will check if they can beat the price you saw, and email you. "
                            "What's your email address?"),
    },
    "es": {
        ("fares", "sms"): ("Perfecto: {line}. Las tarifas privadas no se publican, así que un agente las consulta para "
                           "exactamente este viaje y se las envía por SMS. ¿Cuál es su número de móvil?"),
        ("fares", "email"): ("Perfecto: {line}. Las tarifas privadas no se publican, así que un agente las consulta "
                             "para exactamente este viaje y se las envía por correo. ¿Cuál es su correo?"),
        ("beat", "sms"): ("Perfecto: {line}. Un agente revisará si puede mejorar el precio que vio y le escribirá por "
                          "SMS. ¿Cuál es su número de móvil?"),
        ("beat", "email"): ("Perfecto: {line}. Un agente revisará si puede mejorar el precio que vio y le escribirá "
                            "por correo. ¿Cuál es su correo?"),
    },
    "fr": {
        ("fares", "sms"): ("Parfait : {line}. Les tarifs privés ne sont pas publiés, alors un agent les vérifie pour "
                           "exactement ce voyage et vous les envoie par SMS. Quel est votre numéro de mobile ?"),
        ("fares", "email"): ("Parfait : {line}. Les tarifs privés ne sont pas publiés, alors un agent les vérifie pour "
                             "exactement ce voyage et vous les envoie par e-mail. Quelle est votre adresse e-mail ?"),
        ("beat", "sms"): ("Parfait : {line}. Un agent vérifiera s'il peut faire mieux que le prix que vous avez vu, "
                          "et vous écrira par SMS. Quel est votre numéro de mobile ?"),
        ("beat", "email"): ("Parfait : {line}. Un agent vérifiera s'il peut faire mieux que le prix que vous avez vu, "
                            "et vous écrira par e-mail. Quelle est votre adresse e-mail ?"),
    },
}

# The field side on a card that knows no whole trip (the ads card, the reader's, the tapped note): "Get a fare
# quote" answered at once, contact first. The trip is asked once the contact is in (channel_done, trip_known=False):
# on 19-22 Nov these cards asked the route, the dates and the channel one after another, and 7 of 65 answers left a
# contact.
_CONTACT_FIRST: dict[str, dict[str, str]] = {
    "en": {
        "sms": ("Sure. Private fares aren't published, so an agent checks them for your trip and texts them to you. "
                "What's your mobile number?"),
        "email": ("Sure. Private fares aren't published, so an agent checks them for your trip and emails them to "
                  "you. What's your email address?"),
    },
    "es": {
        "sms": ("Claro. Las tarifas privadas no se publican, así que un agente las consulta para su viaje y se las "
                "envía por SMS. ¿Cuál es su número de móvil?"),
        "email": ("Claro. Las tarifas privadas no se publican, así que un agente las consulta para su viaje y se las "
                  "envía por correo. ¿Cuál es su correo?"),
    },
    "fr": {
        "sms": ("Bien sûr. Les tarifs privés ne sont pas publiés, alors un agent les vérifie pour votre voyage et "
                "vous les envoie par SMS. Quel est votre numéro de mobile ?"),
        "email": ("Bien sûr. Les tarifs privés ne sont pas publiés, alors un agent les vérifie pour votre voyage et "
                  "vous les envoie par e-mail. Quelle est votre adresse e-mail ?"),
    },
}

# When the agent writes: the Team line's promise (app.ai.prompts.team_line), the only time the chat names.
_WHEN: dict[str, tuple[str, str]] = {
    "en": ("within about 30 minutes", "first thing when our team is back"),
    "es": ("en unos 30 minutos", "a primera hora, cuando vuelva el equipo"),
    "fr": ("d'ici 30 minutes environ", "dès le retour de l'équipe"),
}
# Outside the hours with a consultant online now (closing.agents_online_now): soon, no minutes (#3932).
_WHEN_AGENT_ONLINE: dict[str, str] = {"en": "soon", "es": "en breve", "fr": "très bientôt"}
_DONE: dict[str, dict[str, str]] = {
    "en": {
        "sms": "Done, an agent will text your fares to {contact} {when}.",
        # A tap from a widget cached from before SMS (a day at most): that client chose WhatsApp.
        "whatsapp": "Done, an agent will send your fares on WhatsApp to {contact} {when}.",
        "email": "Done, an agent will email your fares to {contact} {when}.",
        "tail": " Anything they should know, like flexible dates or an airline you prefer? Write it here.",
        "tail_trip": " Where would you like to fly, and roughly when? Write it here.",
    },
    "es": {
        "sms": "Listo: un agente le enviará las tarifas por SMS al {contact} {when}.",
        "whatsapp": "Listo: un agente le enviará las tarifas por WhatsApp al {contact} {when}.",
        "email": "Listo: un agente le enviará las tarifas a {contact} {when}.",
        "tail": " ¿Algo que deba saber, como fechas flexibles o una aerolínea preferida? Escríbalo aquí.",
        "tail_trip": " ¿A dónde quiere volar y, más o menos, cuándo? Escríbalo aquí.",
    },
    "fr": {
        "sms": "C'est noté : un agent vous enverra les tarifs par SMS au {contact} {when}.",
        "whatsapp": "C'est noté : un agent vous enverra les tarifs sur WhatsApp au {contact} {when}.",
        "email": "C'est noté : un agent vous enverra les tarifs à {contact} {when}.",
        "tail": " Quelque chose à savoir, comme des dates flexibles ou une compagnie préférée ? Écrivez-le ici.",
        "tail_trip": " Où souhaitez-vous aller, et à peu près quand ? Écrivez-le ici.",
    },
}
_WAIT: dict[str, tuple[str, str]] = {
    "en": ("Great, an agent can join you here in about a minute.",
           "Great, an agent will write here as soon as one is free. If you need to go, tap Text message or Email "
           "and the fares will reach you there."),
    "es": ("Perfecto: un agente puede unirse aquí en un minuto, más o menos.",
           "Perfecto: un agente le escribirá aquí en cuanto esté libre. Si tiene que irse, toque SMS o "
           "Correo y las tarifas le llegarán allí."),
    "fr": ("Parfait : un agent peut vous rejoindre ici dans une minute environ.",
           "Parfait : un agent vous écrira ici dès qu'il sera libre. Si vous devez partir, touchez SMS ou "
           "E-mail et les tarifs vous y parviendront."),
}
_BEFORE_YOU_GO: dict[str, tuple[str, str]] = {
    "en": ("Before you go, an agent can send you the fares for {line}. Where should they write: by text or by email?",
           "Before you go, where should an agent send you the fares: by text or by email?"),
    "es": ("Antes de irse: un agente puede enviarle las tarifas para {line}. ¿Dónde le escribe: SMS o correo?",
           "Antes de irse: ¿dónde le envía un agente las tarifas: SMS o correo?"),
    "fr": ("Avant de partir : un agent peut vous envoyer les tarifs pour {line}. Où doit-il vous écrire : "
           "SMS ou e-mail ?",
           "Avant de partir : où un agent doit-il vous envoyer les tarifs : SMS ou e-mail ?"),
}
# The same ask in a chat an agent has written in and the client left unanswered (lever 6, 25 Nov): the agent is
# already there, so "your agent", never "an agent".
_BEFORE_YOU_GO_AGENT: dict[str, tuple[str, str]] = {
    "en": ("Before you go, your agent can send you the fares for {line}. Where should they write: by text or by email?",
           "Before you go, where should your agent send you the fares: by text or by email?"),
    "es": ("Antes de irse: su agente puede enviarle las tarifas para {line}. ¿Dónde le escribe: SMS o correo?",
           "Antes de irse: ¿dónde le envía su agente las tarifas: SMS o correo?"),
    "fr": ("Avant de partir : votre agent peut vous envoyer les tarifs pour {line}. Où doit-il vous écrire : "
           "SMS ou e-mail ?",
           "Avant de partir : où votre agent doit-il vous envoyer les tarifs : SMS ou e-mail ?"),
}


def _lang(lang: Optional[str]) -> str:
    return lang if lang in ("es", "fr") else "en"


def button(kind: str, lang: Optional[str] = None) -> dict:
    """{"kind", "label"} for one of KINDS."""
    return {"kind": kind, "label": _BUTTONS[kind][_lang(lang)]}


def yes_label(lang: Optional[str], field: Optional[str]) -> str:
    """The card's yes: where the fares go when its answer opens `field` ("Yes, email me the fares"), else the yes
    as it was ("Yes, send me fares": the answer asks where to write, or the model answers)."""
    return _YES[field if field in CHANNELS else "send"][_lang(lang)]


def card_channel(kind: str, lang: Optional[str] = None) -> dict:
    """The card's own channel button (C1), the pill after "Not now" (C2) and the refused form's row (D1)."""
    return {"kind": kind, "label": _CARD_CHANNEL[kind][_lang(lang)]}


def device_channel(device: Optional[str]) -> str:
    """The card's own channel button and the pill (C1/C2): SMS on a phone, email on a computer (ADR-3a); a computer
    when the widget did not say."""
    return "sms" if device == "phone" else "email"


def field_channel(device: Optional[str]) -> str:
    """The field the yes opens at once (and "Get a fare quote" contact first): email on every device, the base since
    23 Nov. The owner's contact test, 22 Nov 20:05 to 23 Nov 06:30 UTC: the email field opened at once got a contact
    in 9 of 12 chats, the choice of channel in 10 of 18, the SMS field on a phone in 2 of 7 (3 of the other 5 closed
    the chat 10-16 s after it opened); phone visitors free to choose took email over SMS, 16 to 10 on 16-22 Nov.
    SMS stays one tap away under the field, and on a phone the card's own button still offers the fares by text.

    CONTACT_FIELD_PHONE_CHANNEL=sms (app.flags) gives a phone the SMS field again, without a deploy."""
    from app.flags import flag

    if device == "phone" and str(flag("CONTACT_FIELD_PHONE_CHANNEL", "email") or "").strip().lower() == "sms":
        return "sms"
    return "email"


def confirm(line: str, lang: Optional[str] = None, beat: bool = False, field: Optional[str] = None) -> str:
    """A2: the yes answered at once — the trip said back, what happens next, where to write. On the field side of
    the owner's contact test (`field`: the field the widget opens with these words, contact_field_test), the one
    channel is named and its contact asked for."""
    kind = "beat" if beat else "fares"
    if field in CHANNELS:
        return _CONFIRM_FIELD[_lang(lang)][(kind, field)].format(line=line)
    return _CONFIRM[_lang(lang)][kind].format(line=line)


# The TRIP side of the yes-step test (app.services.yes_step_test, 30 Nov 2026): one line that ties the contact to the
# trip chosen on the card, the field open under it. English only: the test names no side in another language.
_CONFIRM_TRIP: dict[str, str] = {
    "email": "Where should we email your {route} quote?",
    "sms": "What number should we text your {route} quote to?",
}


def confirm_trip(route: str, field: str) -> str:
    """The yes answered at once on the TRIP side of the yes-step test: where the quote for this route goes ("Where
    should we email your Toronto–Budapest quote?"). Email for a field that is not one of CHANNELS."""
    return _CONFIRM_TRIP[field if field in CHANNELS else "email"].format(route=route)


def confirm_buttons(lang: Optional[str], team_online: bool) -> list[dict]:
    """SMS, Email, "I'll wait here" while the team is at work (ADR-5b), and "Change details" (a wrong
    trip is mended in one tap)."""
    kinds = ["sms", "email", *(["wait"] if team_online else []), "change"]
    return [button(k, lang) for k in kinds]


def contact_first(lang: Optional[str], field: str) -> str:
    """The field side's answer to "Get a fare quote" on a card that knows no whole trip: where the fares go, and
    that one contact asked for (contact_field_test). Email for a field that is not one of CHANNELS."""
    return _CONTACT_FIRST[_lang(lang)][field if field in CHANNELS else "email"]


def contact_first_buttons(lang: Optional[str], team_online: bool) -> list[dict]:
    """Under the contact-first answer, shown when the client goes back from the field: both channels, and "I'll
    wait here" while the team is at work. No "Change details": there is no trip to change yet."""
    kinds = ["sms", "email", *(["wait"] if team_online else [])]
    return [button(k, lang) for k in kinds]


def when(lang: Optional[str], team_online: bool, agent_online: bool = False) -> str:
    online, offline = _WHEN[_lang(lang)]
    if team_online:
        return online
    return _WHEN_AGENT_ONLINE[_lang(lang)] if agent_online else offline


def channel_done(
    kind: str, contact: str, lang: Optional[str], team_online: bool, *, trip_known: bool = True,
    agent_online: bool = False,
) -> str:
    """The contact the client left on the channel they picked, said back, with when the agent writes; then
    the extras for a known trip, or the trip itself when none is known (#3355)."""
    words = _DONE[_lang(lang)]
    tail = words["tail"] if trip_known else words["tail_trip"]
    return words[kind].format(contact=contact, when=when(lang, team_online, agent_online)) + tail


# --- The question after the contact (29 Nov 2026) ------------------------------------------------------------
#
# The after-contact audit (73 chats with a contact, 16-29 Nov): "Done, an agent will text your fares", then "Anything
# they should know?", read as a request already complete, while the chat often held only "Europe" and a number. Of
# 53 BBC chats, 16 gave a travel detail before the agent wrote; "Anything they should know?" got one in 8 of 37,
# "Where would you like to fly, and roughly when?" in 6 of 14, and its answers left the origin out. The next
# detail the request lacks is asked instead, right in the message that says the contact is saved (19 of the 21 who
# answered did so within two minutes): an A/B against the words above (card_buttons, AFTER_CONTACT_NEXT_DETAIL).

# What the next question asks, and what its answer fills (after_contact.answer_to_ask).
NEXT_AWAITS: dict[str, tuple[str, ...]] = {
    "route": ("origin", "destination"),
    "destination": ("destination",),
    "region": ("origin", "destination"),
    "region_city": ("destination",),
    "confirm": ("destination", "origin"),
    "confirm_only": ("destination",),
    # "For Amsterdam, what city would you fly from?" (AFTER_CONTACT_CITY_FIRST, off): "confirm" asked with a city.
    "from_city": ("origin", "destination"),
    "origin": ("origin",),
    "dates": ("dates",),
    # The route and the dates known: keep them, or check nearby dates too (trip_dates, 30 Nov 2026).
    "flex": ("date_flexible",),
    # The route and the time known, nobody counted yet (AFTER_CONTACT_FIRST_MISSING, first_missing).
    "passengers": ("passengers",),
    "extras": (),
}

_SAVED: dict[str, dict[str, str]] = {
    "en": {
        "sms": "I've saved {contact} for texts, and an agent will write to you {when}.",
        "whatsapp": "I've saved {contact} for WhatsApp, and an agent will write to you there {when}.",
        "email": "I've saved {contact}, and an agent will email you {when}.",
    },
    "es": {
        "sms": "He guardado el {contact} para SMS; un agente le escribirá {when}.",
        "whatsapp": "He guardado el {contact} para WhatsApp; un agente le escribirá allí {when}.",
        "email": "He guardado {contact}; un agente le escribirá {when}.",
    },
    "fr": {
        "sms": "J'ai noté le {contact} pour les SMS ; un agent vous écrira {when}.",
        "whatsapp": "J'ai noté le {contact} pour WhatsApp ; un agent vous y écrira {when}.",
        "email": "J'ai noté {contact} ; un agent vous écrira {when}.",
    },
}
_NEXT_QUESTION: dict[str, dict[str, str]] = {
    "en": {
        "route": " Where are you flying from, and where to? City names are fine.",
        "destination": " Where would you like to fly to? A city name is fine.",
        "region": " Where are you flying from, and where in {area} are you headed? City names are fine.",
        "region_city": " Where in {area} are you headed? A city name is fine.",
        "confirm": " Are you looking to fly to {place}? If so, what city are you leaving from?",
        "confirm_only": " Are you looking to fly to {place}?",
        "from_city": " For {place}, what city would you fly from?",
        "origin": " What city will you be flying from?",
        "dates": " What month or dates should we check? A rough idea is fine.",
        "passengers": " How many people are traveling?",
        "extras": " Is there anything the agent should keep in mind, like a fixed arrival date or a limit on stops?",
    },
    "es": {
        "route": " ¿Desde qué ciudad vuela y a cuál? Basta con el nombre de la ciudad.",
        "destination": " ¿A qué ciudad le gustaría volar? Basta con el nombre.",
        "region": " ¿Desde qué ciudad vuela y a qué ciudad {area} quiere ir? Basta con los nombres.",
        "region_city": " ¿A qué ciudad {area} quiere ir? Basta con el nombre.",
        "confirm": " ¿Quiere volar a {place}? Si es así, ¿desde qué ciudad sale?",
        "confirm_only": " ¿Quiere volar a {place}?",
        "from_city": " Para {place}, ¿desde qué ciudad volaría?",
        "origin": " ¿Desde qué ciudad vuela?",
        "dates": " ¿Qué mes o qué fechas revisamos? Una idea aproximada basta.",
        "passengers": " ¿Cuántas personas viajan?",
        "extras": " ¿Hay algo que el agente deba tener en cuenta, como una fecha fija de llegada o un límite de escalas?",
    },
    "fr": {
        "route": " De quelle ville partez-vous, et pour où ? Le nom des villes suffit.",
        "destination": " Pour quelle ville souhaitez-vous partir ? Le nom suffit.",
        "region": " De quelle ville partez-vous, et dans quelle ville {area} allez-vous ? Le nom des villes suffit.",
        "region_city": " Dans quelle ville {area} allez-vous ? Le nom suffit.",
        "confirm": " Souhaitez-vous partir pour {place} ? Si oui, de quelle ville partez-vous ?",
        "confirm_only": " Souhaitez-vous partir pour {place} ?",
        "from_city": " Pour {place}, de quelle ville partiriez-vous ?",
        "origin": " De quelle ville partez-vous ?",
        "dates": " Quel mois ou quelles dates devons-nous regarder ? Une idée approximative suffit.",
        "passengers": " Combien de personnes voyagent ?",
        "extras": " L'agent doit-il savoir quelque chose, comme une date d'arrivée fixe ou un nombre d'escales maximum ?",
    },
}
# The areas a page or a client names ("Europe", "Japan"), as the question says them: English with its article
# ("where in the UK"), Spanish and French with their "of" ("a qué ciudad de Japón", "dans quelle ville du Japon").
_AREA_EN: dict[str, str] = {"UK": "the UK", "UAE": "the UAE", "Philippines": "the Philippines",
                            "Middle East": "the Middle East"}
_AREA_OF: dict[str, tuple[str, str]] = {
    "Europe": ("de Europa", "d'Europe"), "Asia": ("de Asia", "d'Asie"), "Oceania": ("de Oceanía", "d'Océanie"),
    "South America": ("de Sudamérica", "d'Amérique du Sud"), "Middle East": ("de Oriente Medio", "du Moyen-Orient"),
    "India": ("de la India", "d'Inde"), "Japan": ("de Japón", "du Japon"), "Thailand": ("de Tailandia", "de Thaïlande"),
    "Italy": ("de Italia", "d'Italie"), "France": ("de Francia", "de France"), "Spain": ("de España", "d'Espagne"),
    "Greece": ("de Grecia", "de Grèce"), "UK": ("del Reino Unido", "du Royaume-Uni"),
    "Germany": ("de Alemania", "d'Allemagne"), "Australia": ("de Australia", "d'Australie"),
    "New Zealand": ("de Nueva Zelanda", "de Nouvelle-Zélande"),
    "UAE": ("de los Emiratos Árabes Unidos", "des Émirats arabes unis"), "Singapore": ("de Singapur", "de Singapour"),
    "China": ("de China", "de Chine"), "Vietnam": ("de Vietnam", "du Viêt Nam"),
    "Philippines": ("de Filipinas", "des Philippines"), "Brazil": ("de Brasil", "du Brésil"),
    "Argentina": ("de Argentina", "d'Argentine"), "South Africa": ("de Sudáfrica", "d'Afrique du Sud"),
    "Turkey": ("de Turquía", "de Turquie"), "Portugal": ("de Portugal", "du Portugal"),
    "Indonesia": ("de Indonesia", "d'Indonésie"), "Malaysia": ("de Malasia", "de Malaisie"),
    "South Korea": ("de Corea del Sur", "de Corée du Sud"), "Egypt": ("de Egipto", "d'Égypte"),
    "Mexico": ("de México", "du Mexique"), "Pakistan": ("de Pakistán", "du Pakistan"),
    "Bangladesh": ("de Bangladés", "du Bangladesh"),
}


def _area_words(lang: str, name: str) -> str:
    """The area as the question puts it: "the UK" (English), "de Japón", "du Japon"; an area this table does
    not know, with "de" ("d'" before a vowel in French)."""
    if lang == "en":
        return _AREA_EN.get(name, name)
    known = _AREA_OF.get(name)
    if known:
        return known[0] if lang == "es" else known[1]
    if lang == "fr" and name[:1].lower() in "aeiouyéèêh":
        return f"d'{name}"
    return f"de {name}"


def _known_areas() -> frozenset:
    """The countries and regions a page or a client names without a city: the extractor's landing names."""
    from app.pipeline.entity_extractor import _REGION_GATEWAYS, _SLUG_COUNTRIES

    regions = {r.replace("-", " ").title() for r in _REGION_GATEWAYS}
    return frozenset(set(_SLUG_COUNTRIES.values()) | regions)


def _city_name(code: Optional[str]) -> Optional[str]:
    """ "LHR" as a client says it ("London"), else the code."""
    from app.pipeline.entity_extractor import CITY_TO_CODE

    if not code:
        return None
    names = [n for n, c in CITY_TO_CODE.items() if c == code and len(n) >= 4]
    return names[0].title() if names else code


class NextAsk(NamedTuple):
    """The question after the contact: its kind (NEXT_AWAITS), the place it names as said back ("Europe",
    "London"), and that place's code when it is a city only the page named (the answer "yes" makes it the trip's)."""

    kind: str
    place: Optional[str] = None
    code: Optional[str] = None


def next_detail(trip, lead: Optional[dict]) -> NextAsk:
    """The kind of question the request needs next and the place it names: what the agent cannot search without,
    in the order route, then dates (the audit's table, 29 Nov 2026):

    - "region" / "region_city": an area without a city ("Europe", "Japan"), from the page or the client: where in it,
      and where from when that is not known either;
    - "confirm" / "confirm_only": a city only the page named (a route page, its title: #3823, not the client's trip
      until they say it): is that where they fly, and from where;
    - "route" / "destination": no destination at all; "origin": the destination known, not where they fly from;
    - "dates": the route known, no dates nor a rough time ("June", "2027");
    - "flex": the route and the exact dates known, and nothing said of how they move: keep them, or check nearby
      dates too (trip_dates, dates_question);
    - "extras": the route and the time known otherwise (a rough time, a window, dates said fixed or flexible): what
      the agent should keep in mind.

    With AFTER_CONTACT_FIRST_MISSING (first_missing, off): an area is asked for its city alone ("region_city", where
    they fly from follows on the next turn), and with the route and the time known and nobody counted yet the
    question is "passengers", before the dates question and the extras.

    `trip`: the card's TripContext (metadata.proactive_trip) or None; `lead`: the lead row or None."""
    from app.pipeline.entity_extractor import CITY_TO_CODE

    lead = lead if isinstance(lead, dict) else {}
    signals = lead.get("intent_signals") if isinstance(lead.get("intent_signals"), dict) else {}
    notes = lead.get("trip_notes") if isinstance(lead.get("trip_notes"), dict) else {}
    page_trip = notes.get("page_trip") if isinstance(notes.get("page_trip"), dict) else {}
    searched = trip is not None and not getattr(trip, "from_the_page", True)

    origin = lead.get("origin_code") or (getattr(trip, "origin_code", None) if searched else None)
    if not origin and searched and getattr(trip, "origin_name", None):
        origin = CITY_TO_CODE.get(str(trip.origin_name).lower()) or trip.origin_name
    destination = lead.get("destination_code") or (getattr(trip, "destination_code", None) if searched else None)
    if not destination and searched and getattr(trip, "destination_name", None):
        name = str(trip.destination_name)
        destination = CITY_TO_CODE.get(name.lower()) or (None if name in _known_areas() else name)

    if not destination:
        area = signals.get("destination_area")
        page_name = page_code = None
        if trip is not None:
            page_code = getattr(trip, "destination_code", None)
            page_name = getattr(trip, "destination_name", None)
        page_code = page_code or page_trip.get("destination_code")
        page_name = page_name or page_trip.get("destination_name")
        if not area and page_name and not page_code and not CITY_TO_CODE.get(str(page_name).lower()):
            area = page_name if page_name in _known_areas() else None
        if area:
            # One question a city answers (first_missing): where in the area; where from is the next turn's.
            return NextAsk("region_city" if origin or first_missing() else "region", str(area))
        if page_code or page_name:
            code = page_code or CITY_TO_CODE.get(str(page_name).lower())
            place = (_city_name(page_code) if page_code else None) or str(page_name)
            return NextAsk("confirm_only" if origin else "confirm", place, code)
        return NextAsk("destination" if origin else "route")
    if not origin:
        return NextAsk("origin")
    period = (lead.get("departure_date") or signals.get("travel_when") or signals.get("dates_window")
              or (getattr(trip, "depart_date", None) if searched else None))
    if not period:
        return NextAsk("dates")
    if first_missing() and not _travellers_known(trip, lead, searched):
        return NextAsk("passengers")
    if trip_dates(trip, lead) is not None:
        return NextAsk("flex")
    return NextAsk("extras")


def _travellers_known(trip, lead: dict, searched: bool) -> bool:
    """Somebody is counted on the request: the lead's number, travellers said by leg (leg_groups), or the client's
    own search (a page's trip names nobody)."""
    if lead.get("passengers"):
        return True
    notes = lead.get("trip_notes") if isinstance(lead.get("trip_notes"), dict) else {}
    if notes.get("leg_groups"):
        return True
    return bool(searched and getattr(trip, "passengers", None))


# --- The city first (Codex on #3977, 30 Nov 2026; AFTER_CONTACT_CITY_FIRST, off) ---------------------------------
#
# #3977 left an email 3 seconds in, read "Are you looking to fly to Amsterdam? If so, what city are you leaving
# from?", two questions, and closed the window 55 seconds later. One question a city answers instead: "For Amsterdam,
# what city would you fly from?", with a button for a different destination (the dates question's "change_trip" kind,
# so the widget needs nothing new: card_buttons._dates_choice answers it under this question). Prepared and off (the
# owner, 30 Nov): the live A/B keeps collecting its data first.

def city_first() -> bool:
    """AFTER_CONTACT_CITY_FIRST is on, or the whole table is (first_missing): the new arm's "confirm" is asked with
    a city (from_city). Off when the flags cannot be read: the question as it is."""
    try:
        from app.flags import flag

        return bool(flag("AFTER_CONTACT_CITY_FIRST", False)) or first_missing()
    except Exception as e:
        logger.warning(f"city_first: flags unreadable, the question as it is ({type(e).__name__})")
        return False


# --- The first detail the request lacks, by one table (the handover plan of 2 Dec 2026, part 3) ------------------
#
# Of the conversations that started beside the quote form between 26 Nov and 2 Dec (71, both sites), the contact was
# the client's only message in 46: the one question that goes out with "saved" is the only one most of them read. The
# plan's table, one question each: a city only the page named asks where from ("For Amsterdam, what city would you
# fly from?", city_first above); an area asks its city alone; the route with no time asks the time; the route and
# the time with nobody counted ask how many travel; a request that can be quoted asks whether the dates move.
# AFTER_CONTACT_FIRST_MISSING (app_settings.flags, off at merge) switches the table on for the new arm
# (AFTER_CONTACT_NEXT_DETAIL); the control's record still says what the new words would have asked.

def first_missing() -> bool:
    """AFTER_CONTACT_FIRST_MISSING is on. Off when the flags cannot be read: the questions as they are."""
    try:
        from app.flags import flag

        return bool(flag("AFTER_CONTACT_FIRST_MISSING", False))
    except Exception as e:
        logger.warning(f"first_missing: flags unreadable, the questions as they are ({type(e).__name__})")
        return False


_OTHER_DESTINATION: dict[str, str] = {"en": "Different destination", "es": "Otro destino", "fr": "Autre destination"}
_WHERE_TO: dict[str, str] = {
    "en": "Of course. Where would you like to fly to?",
    "es": "Por supuesto. ¿A dónde le gustaría volar?",
    "fr": "Bien sûr. Où souhaitez-vous aller ?",
}


def from_city_buttons(lang: Optional[str]) -> list[dict]:
    """The one button under "For Amsterdam, what city would you fly from?": a different destination."""
    return [{"kind": "change_trip", "label": _OTHER_DESTINATION[_lang(lang)]}]


def where_to(lang: Optional[str]) -> str:
    """The answer to "Different destination": "Of course. Where would you like to fly to?" """
    return _WHERE_TO[_lang(lang)]


_WHERE_FROM_AND_TO: dict[str, str] = {
    "en": "Of course. Where are you flying from, and where to? City names are fine.",
    "es": "Por supuesto. ¿Desde qué ciudad vuela y a cuál? Basta con el nombre de la ciudad.",
    "fr": "Bien sûr. De quelle ville partez-vous, et pour où ? Le nom des villes suffit.",
}


def where_from_and_to(lang: Optional[str]) -> str:
    """The answer to "Different destination" when its question could not be recorded: both ends of the route."""
    return _WHERE_FROM_AND_TO[_lang(lang)]


# What says the page's city was turned down after "For Amsterdam, what city would you fly from?": the button's words,
# tapped or written, in each language, and our question for both ends (after_contact.as_answered).
OTHER_DESTINATION_WORDS: frozenset = frozenset(w.lower() for w in _OTHER_DESTINATION.values())
BOTH_ENDS_ASKED: frozenset = frozenset(_WHERE_FROM_AND_TO.values())


def channel_done_next(
    kind: str, contact: str, lang: Optional[str], team_online: bool, ask: str, place: Optional[str] = None, *,
    agent_online: bool = False,
) -> str:
    """The new arm's words (AFTER_CONTACT_NEXT_DETAIL): the contact said back with where and when the agent writes,
    then the one question for the detail the request needs next (next_detail). The question ends the message, so
    the request does not read as complete."""
    code = _lang(lang)
    saved = _SAVED[code].get(kind) or _SAVED[code]["email"]
    question = _NEXT_QUESTION[code].get(ask) or _NEXT_QUESTION[code]["extras"]
    if "{place}" in question or "{area}" in question:
        if not place:
            # A kind that names a place, with none to name: the same question without it.
            question = _NEXT_QUESTION[code]["route" if ask in ("region", "confirm", "from_city") else "destination"]
        else:
            question = question.format(place=place, area=_area_words(code, place))
    return saved.format(contact=contact, when=when(lang, team_online, agent_online)) + question


# --- The dates question after the contact (30 Nov 2026) ---------------------------------------------------------
#
# The owner, 30 Nov: a London to Jakarta search, May 12 to June 1 2027, one adult in Business. The client left an
# email and read "Done, an agent will email your fares ... Anything they should know?": the first sentence closed the
# request, the second left the client to think of what else to say. With the route and the dates known, the new arm
# says the contact back for that quote and offers the one choice that makes it better: keep the dates, or check nearby
# ones too (three buttons, or written freely: card_buttons._dates_choice, after_contact.answer_to_ask). A time is said
# only where the team can keep it, and as the time of the first contact, never of the fares ("an agent will email your
# fares within 30 minutes" reads as the quote ready in 30 minutes): within about 30 minutes while the team is at its
# desks and an agent is online now, "soon" where only one of the two holds, the team's next hours where neither does.

class TripDates(NamedTuple):
    """The trip as the dates question says it back: the cities (None for a code whose city we do not know) and the
    dates; `back` None for a one-way trip."""

    origin: Optional[str]
    destination: Optional[str]
    depart: date
    back: Optional[date] = None


def _as_date(value) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:  # noqa: silent — a date that does not read is no date to say back
        return None


def _place_name(name: Optional[str], code: Optional[str]) -> Optional[str]:
    """A city as the client says it: the search's name, else the code's city; None when only a code is known."""
    if name:
        return str(name)
    if not code:
        return None
    from app.services.proactive import _city

    city = _city(code) or _city_name(code)
    return city if city and city != code else None


def trip_dates(trip, lead: Optional[dict]) -> Optional[TripDates]:
    """The route and the exact dates the request holds, for the dates question: the lead's, else the client's own
    search (a page's trip is not the client's until they say it, #3823). None without both sides of the route or a
    departure still ahead, for a trip of more legs, for an area with no city, and once the client said how the dates
    move (fixed, flexible, a window)."""
    lead = lead if isinstance(lead, dict) else {}
    signals = lead.get("intent_signals") if isinstance(lead.get("intent_signals"), dict) else {}
    searched = trip is not None and not getattr(trip, "from_the_page", True)
    # The trip's type as the client gave it: the lead's, else their own search's. A multi-city search on a lead with
    # none was asked about its first two dates only (CodeRabbit #301); a trip of more legs gets no dates question.
    trip_type = str(lead.get("trip_type") or (getattr(trip, "trip_type", None) if searched else None) or "")
    if (signals.get("date_flexible") is not None or signals.get("dates_window") is True
            or lead.get("dates_flexibility") in ("exact", "flexible", "window") or trip_type == "multi_city"):
        return None
    depart, back = _as_date(lead.get("departure_date")), _as_date(lead.get("return_date"))
    if depart is None and searched:
        depart, back = _as_date(getattr(trip, "depart_date", None)), _as_date(getattr(trip, "return_date", None))
    if depart is None or depart < date.today():
        return None
    if trip_type == "one_way" or (back is not None and back <= depart):
        back = None
    sides = []
    for column, name, code in (("origin_code", "origin_name", "origin_code"),
                               ("destination_code", "destination_name", "destination_code")):
        held = lead.get(column)
        said_name = None if held else (getattr(trip, name, None) if searched else None)
        said_code = held or (getattr(trip, code, None) if searched else None)
        if not (said_name or said_code):
            return None
        sides.append(_place_name(said_name, said_code))
    if sides[1] and sides[1] in _known_areas():
        return None
    return TripDates(sides[0], sides[1], depart, back)


_MONTH_NAMES: dict[str, tuple[str, ...]] = {
    "en": ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"),
    "es": ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
           "noviembre", "diciembre"),
    "fr": ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
           "novembre", "décembre"),
}


def _day_said(d: date, lang: str) -> str:
    """ "May 12"; "12 de mayo"; "12 mai", "1er juin"."""
    month = _MONTH_NAMES[lang][d.month - 1]
    if lang == "es":
        return f"{d.day} de {month}"
    if lang == "fr":
        return f"{'1er' if d.day == 1 else d.day} {month}"
    return f"{month} {d.day}"


def _dates_said(lang: str, dates: TripDates) -> str:
    """ "May 12 and June 1", "el 12 de mayo y el 1 de junio", "le 12 mai et le 1er juin"; one date alone one-way."""
    first = _day_said(dates.depart, lang)
    second = _day_said(dates.back, lang) if dates.back else None
    if lang == "es":
        return f"el {first}" + (f" y el {second}" if second else "")
    if lang == "fr":
        return f"le {first}" + (f" et le {second}" if second else "")
    return first + (f" and {second}" if second else "")


_DATES_SAVED: dict[str, dict[str, str]] = {
    "en": {
        "email": "Thanks. I've saved your email for {quote}.",
        "sms": "Thanks. I've saved your number for {quote}.",
        "whatsapp": "Thanks. I've saved your WhatsApp number for {quote}.",
        "route": "the {origin} to {destination} quote",
        "quote": "your quote",
    },
    "es": {
        "email": "Gracias. He guardado su correo para {quote}.",
        "sms": "Gracias. He guardado su número para {quote}.",
        "whatsapp": "Gracias. He guardado su WhatsApp para {quote}.",
        "route": "la cotización de {origin} a {destination}",
        "quote": "su cotización",
    },
    "fr": {
        "email": "Merci. J'ai noté votre e-mail pour {quote}.",
        "sms": "Merci. J'ai noté votre numéro pour {quote}.",
        "whatsapp": "Merci. J'ai noté votre WhatsApp pour {quote}.",
        "route": "votre devis de {origin} à {destination}",
        "quote": "votre devis",
    },
}
# When the client hears from us (contact_time): the first contact, never the fares. {hour}: closing.TEAM_HOURS[0].
_CONTACT_TIME: dict[str, dict[str, str]] = {
    "en": {
        "now": "An agent will contact you within about 30 minutes.",
        "soon": "An agent will contact you soon.",
        "today": "Our team is back at {hour} AM ET.",
        "tomorrow": "Our team is back tomorrow at {hour} AM ET.",
        "monday": "Our team is back on Monday at {hour} AM ET.",
    },
    "es": {
        "now": "Un agente le contactará en unos 30 minutos.",
        "soon": "Un agente le contactará en breve.",
        "today": "Nuestro equipo vuelve hoy a las {hour}:00 (hora de Nueva York).",
        "tomorrow": "Nuestro equipo vuelve mañana a las {hour}:00 (hora de Nueva York).",
        "monday": "Nuestro equipo vuelve el lunes a las {hour}:00 (hora de Nueva York).",
    },
    "fr": {
        "now": "Un agent vous contactera d'ici 30 minutes environ.",
        "soon": "Un agent vous contactera très bientôt.",
        "today": "Notre équipe revient aujourd'hui à {hour} h (heure de New York).",
        "tomorrow": "Notre équipe revient demain à {hour} h (heure de New York).",
        "monday": "Notre équipe revient lundi à {hour} h (heure de New York).",
    },
}
_DATES_ASK: dict[str, str] = {
    "en": "Should we keep {dates}, or check nearby dates too?",
    "es": "¿Mantenemos {dates}, o revisamos también fechas cercanas?",
    "fr": "Gardons-nous {dates}, ou regardons-nous aussi les dates proches ?",
}
# The three buttons under the dates question, in order (card_buttons.DATES_BUTTONS): (one date, two dates).
DATES_KINDS: tuple[str, ...] = ("keep_dates", "near_dates", "change_trip")
_DATES_BUTTONS: dict[str, dict[str, tuple[str, str]]] = {
    "keep_dates": {"en": ("Keep this date", "Keep these dates"), "es": ("Mantener la fecha", "Mantener las fechas"),
                   "fr": ("Garder cette date", "Garder ces dates")},
    "near_dates": {"en": ("Check nearby dates",) * 2, "es": ("Ver fechas cercanas",) * 2, "fr": ("Dates proches",) * 2},
    "change_trip": {"en": ("Change trip",) * 2, "es": ("Cambiar el viaje",) * 2, "fr": ("Modifier le voyage",) * 2},
}


def contact_time(lang: Optional[str], team_online: bool, agent_online: bool, now: Optional[datetime] = None) -> str:
    """When the client hears from us, said only where the team can keep it, and as the first contact: within about 30
    minutes while the team is at its desks and an agent is online now; "soon" where one of the two holds; the team's
    next hours (closing.team_back) where neither does. '' when no time can be said."""
    from app.services.closing import TEAM_HOURS, team_back

    words = _CONTACT_TIME[_lang(lang)]
    if team_online and agent_online:
        return words["now"]
    if team_online or agent_online:
        return words["soon"]
    back = team_back(now)
    return words[back].format(hour=TEAM_HOURS[0]) if back in words else ""


def dates_question(
    kind: str, lang: Optional[str], dates: TripDates, team_online: bool, *, agent_online: bool = False,
    now: Optional[datetime] = None,
) -> str:
    """The new arm's words where the route and the dates are known: the contact said back for that quote, when we
    write where the team can keep it, then keep the dates or check nearby ones too. Email for a channel this does not
    know."""
    code = _lang(lang)
    saved = _DATES_SAVED[code]
    quote = (saved["route"].format(origin=dates.origin, destination=dates.destination)
             if dates.origin and dates.destination else saved["quote"])
    head = (saved.get(kind) or saved["email"]).format(quote=quote)
    ask = _DATES_ASK[code].format(dates=_dates_said(code, dates))
    return " ".join(p for p in (head, contact_time(lang, team_online, agent_online, now), ask) if p)


def dates_buttons(lang: Optional[str], dates: TripDates) -> list[dict]:
    """Keep the dates (one or two), check nearby dates, change the trip."""
    code, two = _lang(lang), int(dates.back is not None)
    return [{"kind": k, "label": _DATES_BUTTONS[k][code][two]} for k in DATES_KINDS]


# What each tap is answered with (card_buttons._dates_choice), the owner's words of 30 Nov in English.
_DATES_KEPT: dict[str, tuple[str, str, str]] = {  # (one date, two dates, the dates not on record)
    "en": ("I'll keep {dates} fixed for the quote.", "I'll keep {dates} fixed for the quote.",
           "I'll keep your dates fixed for the quote."),
    "es": ("Mantendré {dates} fijo para la cotización.", "Mantendré {dates} fijos para la cotización.",
           "Mantendré sus fechas fijas para la cotización."),
    "fr": ("Je garde {dates} fixe pour le devis.", "Je garde {dates} fixes pour le devis.",
           "Je garde vos dates fixes pour le devis."),
}
_DATES_NEAR: dict[str, str] = {
    "en": "Would a day or two either side work?",
    "es": "¿Le sirve un día o dos antes o después?",
    "fr": "Un jour ou deux avant ou après vous conviendrait-il ?",
}
_TRIP_CHANGE: dict[str, str] = {
    "en": "Of course. What would you like to change?",
    "es": "Por supuesto. ¿Qué le gustaría cambiar?",
    "fr": "Bien sûr. Que souhaitez-vous modifier ?",
}
# The choice the lead could not take: nothing said kept, the agent reads it in the chat.
_DATES_NOT_KEPT: dict[str, str] = {
    "en": "Thanks. Your agent will see your answer in this chat.",
    "es": "Gracias. Su agente verá su respuesta en este chat.",
    "fr": "Merci. Votre agent verra votre réponse dans ce chat.",
}


def asked_dates(record: Optional[dict]) -> Optional[TripDates]:
    """The dates the question said back, from its record on the conversation (card_buttons._record_ask: {"depart",
    "back"}); None when it holds none that read."""
    record = record if isinstance(record, dict) else {}
    depart = _as_date(record.get("depart"))
    if depart is None:
        return None
    back = _as_date(record.get("back"))
    return TripDates(None, None, depart, back if back is not None and back > depart else None)


def dates_kept(lang: Optional[str], dates: Optional[TripDates]) -> str:
    """ "I'll keep May 12 and June 1 fixed for the quote." """
    code = _lang(lang)
    one, two, none = _DATES_KEPT[code]
    if dates is None:
        return none
    return (two if dates.back else one).format(dates=_dates_said(code, dates))


def dates_near(lang: Optional[str]) -> str:
    return _DATES_NEAR[_lang(lang)]


def trip_change(lang: Optional[str]) -> str:
    return _TRIP_CHANGE[_lang(lang)]


def dates_not_kept(lang: Optional[str]) -> str:
    return _DATES_NOT_KEPT[_lang(lang)]


def wait_answer(lang: Optional[str], agent_online: bool) -> tuple[str, list[dict]]:
    """B2: the minute is promised only while an agent is online; otherwise the channels stay offered."""
    free, busy = _WAIT[_lang(lang)]
    if agent_online:
        return free, []
    return busy, [button("sms", lang), button("email", lang)]


def before_you_go(line: Optional[str], lang: Optional[str] = None, agent: bool = False) -> tuple[str, list[dict]]:
    """B1: the one message for a client with no contact who is leaving; `agent`: in a chat an agent wrote in."""
    with_line, without = (_BEFORE_YOU_GO_AGENT if agent else _BEFORE_YOU_GO)[_lang(lang)]
    text = with_line.format(line=line) if line else without
    return text, [button("sms", lang), button("email", lang)]


# A goodbye from a client who left no way to reach them, once the before-you-go ask was said (it is said once
# per chat) or when they turned a channel down: nothing is promised ("We'll be in touch soon" was, to a client
# nobody could reach: a quote-card chat on 19 Nov) and nothing is asked again (CodeRabbit #270).
_GOODBYE_NO_CONTACT: dict[str, str] = {
    "en": "Thanks for stopping by. Whenever you'd like the fares, just write here.",
    "es": "Gracias por su visita: cuando quiera las tarifas, escríbanos aquí.",
    "fr": "Merci de votre visite : quand vous voudrez les tarifs, écrivez-nous ici.",
}


def goodbye_without_contact(lang: Optional[str] = None) -> str:
    """The goodbye that promises nothing and asks nothing, for a client with no contact on file."""
    return _GOODBYE_NO_CONTACT[_lang(lang)]


# A channel's contact the server cannot read (25 Nov: an email typed with stars, which the widget's field let through,
# was answered "Email's captured" by the model while nothing was kept): asked again, the field one tap away.
_UNREADABLE: dict[str, dict[str, str]] = {
    "en": {
        "email": "I couldn't read that email address. Could you check it and send it again?",
        "sms": "I couldn't read that number. Could you check it, with the country code, and send it again?",
    },
    "es": {
        "email": "No pude leer ese correo. ¿Puede revisarlo y enviarlo de nuevo?",
        "sms": "No pude leer ese número. ¿Puede revisarlo, con el código de país, y enviarlo de nuevo?",
    },
    "fr": {
        "email": "Je n'ai pas pu lire cette adresse e-mail. Pouvez-vous la vérifier et la renvoyer ?",
        "sms": "Je n'ai pas pu lire ce numéro. Pouvez-vous le vérifier, avec l'indicatif du pays, et le renvoyer ?",
    },
}


def contact_unreadable(kind: str, lang: Optional[str] = None) -> tuple[str, list[dict]]:
    """The answer to a channel whose contact could not be read: that channel asked again (a number for SMS and the
    WhatsApp of a cached widget), its button first, the other one after it."""
    channel = "email" if kind == "email" else "sms"
    other = "sms" if channel == "email" else "email"
    return _UNREADABLE[_lang(lang)][channel], [button(channel, lang), button(other, lang)]


# Test 1 (proactive.form_left, 27 Nov): the buttons of each arm's card, English first (the owner approved these words on
# 27 Nov; Spanish and French after). A and B at night ask where the fares go; B in the team's hours asks for the chat now,
# with the wait button's kind, so its tap joins the line for a person (card_buttons._wait), with the minute promised
# only while an agent is online. The card's "Not now" comes from its replies.
_FORM_LEFT_BUTTONS: dict[str, tuple[tuple[str, str], ...]] = {
    "fl_a": (("sms", "Text me"), ("email", "Email me")),
    "fl_b_night": (("sms", "Text me"), ("email", "Email me")),
    "fl_b_day": (("wait", "Yes, chat now"),),
    "fl_b_day_quiet": (("wait", "Yes, chat"),),
}


def form_left_buttons(variant: Optional[str]) -> list[dict]:
    """The buttons of test 1's card for `variant` (arm A's for any other)."""
    return [{"kind": k, "label": label} for k, label in _FORM_LEFT_BUTTONS.get(variant or "", _FORM_LEFT_BUTTONS["fl_a"])]


def row_buttons(lang: Optional[str] = None) -> list[dict]:
    """D1: both channels beside the refused form."""
    return [card_channel("sms", lang), card_channel("email", lang)]
