"""Operator "missing details" card (PR-7).

In human mode the bot stays silent, but the client often gives the route, date
or passenger count straight to the operator — and today nothing extracts it,
so the lead stays thin. On every human-mode client message this runs the same
regex extraction, merges it onto the lead, and pushes a lead_details event on
the operator-only SSE channel (op:{cid}) with what is known, what is missing
and the question to ask next. It never speaks to the client.

EXTRACT_EVERY_MESSAGE is on by default since 23 Nov 2026: in 43 of the 45 chats of the month whose
client wrote the dates while the lead kept none, an agent was in the chat, and the abandoned-lead job
then sent the CRM a departure 30 days after the chat. false turns it off without a deploy.
OPERATOR_DETAILS_CARD (the card itself) stays off by default.
"""

from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)


def build_details_payload(lead: dict, conv: Optional[dict] = None) -> dict:
    from app.pipeline.slots import next_slot, question_for, ordered_missing

    lead = lead or {}
    notes = lead.get("trip_notes") if isinstance(lead.get("trip_notes"), dict) else {}
    missing = ordered_missing(lead)
    slot = next_slot(lead)
    return {
        "type": "lead_details",
        "route": (
            f"{lead.get('origin_code')} → {lead.get('destination_code')}"
            if lead.get("origin_code") and lead.get("destination_code") else None
        ),
        "departure_date": lead.get("departure_date"),
        "return_date": lead.get("return_date"),
        "trip_type": lead.get("trip_type"),
        "passengers": lead.get("passengers"),
        "notes": notes,
        "missing": missing,
        "suggested_question": question_for(slot),
    }


async def extract_and_push(conversation_id: str, message: str) -> None:
    """Extract from a human-mode client message, merge to the lead, push the card.

    Best-effort and silent: a failure must never disturb the operator chat.
    """
    from app.flags import flag

    if not flag("EXTRACT_EVERY_MESSAGE", True):
        return
    try:
        from app.pipeline.entity_extractor import extract_entities, speaks_of_leaving
        from app.services import lead_service
        from app.db import supabase as db

        extracted = extract_entities(message)
        # A cruise's day and a way back from another city (trip_constraints): notes for the agent, never the
        # trip's dates or route, as in a chat with Alex. The way back is read against the trip's start.
        from app.pipeline import after_contact, trip_constraints
        from app.pipeline.entity_extractor import places_named

        # A side of the trip said on its own ("flying out of Louisville on June 2nd to Paris"), or the answer to the
        # question after the contact ("Chicago"), fills the side the lead has none of (after_contact.trip_fills):
        # read only when the message names a place, or a month alone.
        names_a_place = bool(places_named(message))
        # A cabin read reads the question too: it answers "What would you like to change?" (after_contact.answered).
        ask = (await after_contact.open_ask(conversation_id)
               if after_contact.may_answer(message) or extracted.cabin_class else None)
        held = None
        # The lead before this message: for the sides a place fills, a way back, and a cabin changed under the
        # question "Change trip" opens (counted only when it changes the lead's).
        if (names_a_place or trip_constraints.mentions_way_back(message)
                or (ask and ask.get("next") == "change" and extracted.cabin_class)):
            held = await lead_service.get_or_create_lead(conversation_id)
        fills = after_contact.trip_fills(message, extracted, held, ask)
        said = trip_constraints.read(
            message, held, route=(extracted.origin_code or fills.get("origin"),
                                  extracted.destination_code or fills.get("destination")),
        )
        extracted = said.on(extracted)
        for side in ("origin", "destination"):
            if said.blocks(side, fills.get(side)):
                fills.pop(side)
        entities = {
            "origin": extracted.origin_code or fills.get("origin"),
            "destination": extracted.destination_code or fills.get("destination"),
            "departure_date": extracted.departure_date,
            "return_date": extracted.return_date,
            "trip_type": extracted.trip_type,
            "passengers": extracted.passengers,
            "cabin_class": extracted.cabin_class,
            # A cabin the client would also take, said to the agent too (lead_service signal).
            "cabin_alternative": extracted.cabin_alternative,
            # A cabin priced to compare, and cabins by traveller or leg in the client's words (read_cabins): said to
            # the agent, on the card as said to Skye.
            "cabin_compare": extracted.cabin_compare,
            "cabin_mix": extracted.cabin_mix,
            # None when the message names no minor; 0 when it says there is none of that kind ("2 adults and
            # a baby": no child): a 0 reaches the lead and clears an older count (CodeRabbit #279).
            "_children_count": extracted.children_count,
            "_infant_count": extracted.infant_count,
            # "aisle seat", "travel insurance" said to the agent: labels only (needs_of).
            "must_haves": extracted.needs,
            # A rough time, an area with no city, the destination left open, dates said flexible or a window, how
            # long the stay is, a limit on stops (29 Nov 2026: said to an agent, none of these reached the card).
            "travel_when": extracted.travel_when or fills.get("travel_when"),
            "destination_area": extracted.destination_area,
            "destination_open": extracted.destination_open,
            "date_flexible": extracted.date_flexible,
            # How far the dates move, each leg's range said apart (#3969).
            "dates_flex": extracted.dates_flex,
            "dates_legs": extracted.dates_legs,
            # The airlines wished for, or refused (said to the agent, as to Skye).
            "airline_preference": extracted.airline_preference,
            "airline_avoid": extracted.airline_avoid,
            "dates_window": extracted.dates_window,
            "stay_length": extracted.stay_length,
            "nonstop_only": extracted.nonstop_only,
            "max_stops": extracted.max_stops,
        }
        entities = {k: v for k, v in entities.items() if v is not None}
        # The answer to the dates question after the contact, written to the agent (after_contact.dates_move, 30 Nov
        # 2026): what it says of the dates wins over the extractor's reading of the same words.
        for key in after_contact.DATES_KEYS:
            if key in fills:
                entities[key] = fills[key]
        if said.notes:
            entities["_note_lines"] = said.notes
        if entities.get("departure_date"):
            # The lead's return read again as the departure stays off the lead (lead_service, #3830).
            entities["_departure_said"] = speaks_of_leaving(message)
        if entities:
            written = await lead_service.update_lead_from_entities(conversation_id, entities)
            got = after_contact.answered(entities, ask, held, message)
            if written and ask and got:
                await after_contact.record_answer(conversation_id, got, "agent", ask)
        if not flag("OPERATOR_DETAILS_CARD", False):
            return
        lead = await lead_service.get_or_create_lead(conversation_id)
        from app.realtime.manager import manager
        await manager.push(f"op:{conversation_id}", build_details_payload(lead))
    except Exception as e:  # noqa: silent — the operator card is a convenience, never load-bearing
        logger.warning(f"[operator-card] extract/push failed for {conversation_id}: {type(e).__name__}: {e}")
