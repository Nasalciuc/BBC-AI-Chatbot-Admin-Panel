"""PII masking helpers — applied at the role-aware API layer for supervisors.

Supervisors do QA on operators and must not see full customer PII. These
helpers produce partial masks (enough to cross-reference in the CRM, not the
raw value) and strip marketing/acquisition metadata that has no QA value.

Masking is applied per-response in the API layer (conversations/leads), never
inside the shared db functions — so owner/admin/qa keep full data.
"""

from typing import Optional

_DOT = "\u2022"  # • bullet used for masking


def mask_name(name: Optional[str]) -> Optional[str]:
    """Hide everything but the last 2 characters. 'Emily' -> '•••ly'."""
    if not name:
        return name
    if len(name) <= 2:
        return _DOT * len(name)
    return _DOT * 3 + name[-2:]


def mask_phone(phone: Optional[str]) -> Optional[str]:
    """Hide everything but the last 4 digits. '+14157179051' -> '•••9051'."""
    if not phone:
        return phone
    digits = "".join(c for c in phone if c.isdigit())
    if len(digits) < 4:
        return _DOT * 3
    return _DOT * 3 + digits[-4:]


def mask_email(email: Optional[str]) -> Optional[str]:
    """Reveal a couple leading chars + domain.
    'tristud2002@yahoo.com' -> 'tr•••@yahoo.com'."""
    if not email or "@" not in email:
        return email
    local, _, domain = email.partition("@")
    shown = local[:2] if len(local) > 2 else local[:1]
    return f"{shown}{_DOT * 3}@{domain}"


# Acquisition-tracking keys with zero QA value. NOTE: 'site' is intentionally
# NOT included — it identifies the brand, not the marketing source.
# msclkid is Bing's ad click, as gclid is Google's: the panel reads it as "Microsoft Ads".
_MARKETING_KEYS = (
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "gclid", "msclkid", "fbclid", "referrer", "page_url", "landing_page", "landing",
)


def strip_marketing_metadata(metadata: Optional[dict]) -> dict:
    """Return metadata with all marketing/acquisition keys removed."""
    if not metadata:
        return {}
    return {k: v for k, v in metadata.items() if k not in _MARKETING_KEYS}


def mask_visitor_row(row: dict) -> dict:
    """In-place mask of a conversation/lead row's visitor PII + marketing meta.
    Safe to call on any dict; only touches keys that exist."""
    if not isinstance(row, dict):
        return row
    if "visitor_name" in row:
        row["visitor_name"] = mask_name(row.get("visitor_name"))
    if "visitor_phone" in row:
        row["visitor_phone"] = mask_phone(row.get("visitor_phone"))
    if "visitor_email" in row:
        row["visitor_email"] = mask_email(row.get("visitor_email"))
    # A local number kept for the agent to check (ADR-6f) is the client's phone too.
    if "phone_to_check" in row:
        row["phone_to_check"] = mask_phone(row.get("phone_to_check"))
    if "metadata" in row:
        meta = strip_marketing_metadata(row.get("metadata"))
        if meta.get("phone_to_check"):
            meta["phone_to_check"] = mask_phone(meta["phone_to_check"])
        if isinstance(meta.get("support"), dict):
            meta["support"] = mask_support_request(meta["support"])
        row["metadata"] = meta
    return row


# What Ticketing / CS took down (app.services.support_desk, metadata.support): the client's names, the e-mail the
# booking was made with, and the booking reference, which with the last name opens the booking on the airline's site.
_SUPPORT_NAMES = ("booking_name", "name_on_ticket", "correct_name")


def mask_support_request(state: dict) -> dict:
    """The support state with the client's identity masked as the row's own contact is: names, the booking e-mail,
    the reference, and a wish for how to be reached that holds an address or a number. What they asked for stays."""
    fields = state.get("fields")
    if not isinstance(fields, dict):
        return dict(state)
    out = dict(fields)
    for key in _SUPPORT_NAMES + ("client_code", "crm_reference"):
        if isinstance(out.get(key), str):
            out[key] = mask_name(out[key])
    if isinstance(out.get("booking_email"), str):
        out["booking_email"] = mask_email(out["booking_email"])
    wish = out.get("contact_pref")
    if isinstance(wish, str) and ("@" in wish or sum(c.isdigit() for c in wish) >= 4):
        out["contact_pref"] = _DOT * 3
    masked = {**state, "fields": out}
    # The booking the CRM's lookup found (WhatsApp): its reference as the client's own.
    crm = state.get("crm")
    if isinstance(crm, dict) and isinstance(crm.get("booking"), dict) \
            and isinstance(crm["booking"].get("reference"), str):
        masked["crm"] = {**crm, "booking": {**crm["booking"], "reference": mask_name(crm["booking"]["reference"])}}
    return masked
