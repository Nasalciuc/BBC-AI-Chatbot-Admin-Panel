"""Lead schemas — aligned with DB schema V10 leads table.
Single source of truth for lead scoring: lead_service.py._calculate_score()
"""

from typing import Optional


def get_lead_tier(score: int) -> str:
    """Convert numeric score to tier label."""
    if score >= 80:
        return "gold"
    if score >= 50:
        return "silver"
    return "bronze"


def get_missing_fields(lead_dict: dict, conv_dict: Optional[dict] = None, *, for_crm: bool = False) -> list[str]:
    """Return list of travel fields the AI should collect next.

    Contact info (name/email/phone) checked via conv_dict (from visitor form).
    Travel info (route/dates/passengers) checked via lead_dict (from entity extraction).
    Priority: route → dates → trip type → passengers → contact fallback.
    """
    conv = conv_dict or {}
    missing: list[str] = []

    # Travel info — from lead (entity extraction, accumulated)
    has_route = bool(
        lead_dict.get("origin_code") and lead_dict.get("destination_code")
    )
    has_departure = bool(lead_dict.get("departure_date"))
    # BBC rule: any confirmed trip_type counts (consultant clarifies details).
    # PR-7: with SLOT_POLICY_ENABLED, the NOT NULL 'round_trip' default no
    # longer counts — only a client-stated trip type (trip_notes.trip_type_source
    # == 'client') or a real return_date does, so the bot actually asks.
    _notes = lead_dict.get("trip_notes") or {}
    _client_trip_type = isinstance(_notes, dict) and _notes.get("trip_type_source") == "client"
    try:
        from app.flags import flag as _flag
        _slot_policy = bool(_flag("SLOT_POLICY_ENABLED", False))
    except Exception:  # noqa: silent — flags unavailable means today's behaviour, never a crash
        _slot_policy = False
    if _slot_policy and "trip_notes" in lead_dict:
        has_return_or_oneway = bool(lead_dict.get("return_date") or _client_trip_type)
    else:
        # Flag off, or no trip_notes column yet (040 unapplied): nothing can
        # record the client's answer, so the strict rule would ask forever.
        has_return_or_oneway = bool(
            lead_dict.get("return_date")
            or lead_dict.get("trip_type") in ("one_way", "round_trip", "multi_city", "open_jaw")
        )
    has_passengers = bool(lead_dict.get("passengers"))

    # Contact info — from visitor form (conv_dict) OR lead
    has_name = bool(
        lead_dict.get("visitor_name") or conv.get("visitor_name")
    )
    has_email = bool(
        lead_dict.get("visitor_email") or conv.get("visitor_email")
    )
    has_phone = bool(
        lead_dict.get("visitor_phone") or conv.get("visitor_phone")
    )

    # A WhatsApp chat (conv_dict "whatsapp"): the number the client writes from is the contact, and the consultant
    # answers there. No e-mail and no number to ask; the name once, never one the lead waits for (18 Dec 2026: four
    # chats with the trip, the dates and the travellers stopped at "what's your best email?").
    whatsapp = bool(conv.get("whatsapp"))

    # Priority: travel data first (contact usually from form)
    if not has_route:
        missing.append("route (origin and destination)")
    # A chat with no form behind it (the proactive card) asks the email as
    # soon as the route is known, before the other details: a client who
    # leaves after giving it can still be helped, one who leaves before is
    # gone (16 Nov contact analysis). The CRM order of a form chat is unchanged.
    _email_now = bool(conv.get("email_first")) and not whatsapp and not for_crm and not has_email
    if _email_now:
        missing.append("email")
    if not for_crm:
        # Strict mode: AI prompts need all fields for collection
        if not has_departure:
            missing.append("departure date")
        if has_departure and not has_return_or_oneway:
            missing.append("return date or one-way confirmation")
        if not has_passengers:
            missing.append("number of travelers (adults, children, infants)")
    # CRM mode (for_crm=True): route + contact + passengers + departure
    # required. Defaults in build_crm_payload remain as safety net for
    # abandoned cron path only. Normal CRM submit blocked without real data.
    if for_crm:
        if not has_passengers:
            missing.append("number of travelers (how many passengers?)")
        if not has_departure:
            missing.append("departure date")
    # Contact info — only if NOT provided via form. A chat opened by the
    # proactive card (no form) asks email first: the lightest thing to give.
    contact = [("name", has_name), ("email", has_email), ("phone number", has_phone)]
    if whatsapp:
        contact = [("name", has_name)]
    elif conv.get("email_first"):
        contact = [("email", has_email or _email_now), ("name", has_name), ("phone number", has_phone)]
    for label, present in contact:
        if not present:
            missing.append(label)

    return missing
