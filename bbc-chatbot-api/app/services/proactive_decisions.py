"""What the decider said at each moment of a visit, kept in a table (migration 061; owner, 21 Dec 2026, "Plan: chat
proactiv și formular, regândite de la A la Z", part 3).

The decider's word in shadow mode reached one log line and the counters of /health; nothing tied it to a visit. Each
word is now a row of `proactive_decisions`, in shadow and in "on" alike, with the PostHog session of the visit when
the widget names it, so a word can be read beside what the visitor did next (left, left a contact, sent the form).

Off at merge: PROACTIVE_DECISIONS_LOG (app_settings.flags, read every 30 s). Nothing the visitor gets waits for a
row or changes with one: rows are written in the background, a row that cannot be written is counted
(DECIDER_HEALTH log_failed) and dropped, and the table's absence (migration 061 not applied) is a normal case, counted
apart (log_no_table) and said once.

No name, e-mail, phone, address of a page or word the visitor typed goes in: fixed words and numbers only, the ones
the model itself read (proactive_decider.Visit).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from app.flags import flag

logger = logging.getLogger(__name__)

TABLE = "proactive_decisions"
MODES = ("shadow", "on")
# A PostHog session id is a UUID (v7 from posthog-js): anything else is not kept.
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SITES = ("bbc", "bct")
# At most this many rows wait to be written at once: past it a row is dropped and counted, never queued without end.
MAX_PENDING = 200

_pending: set = set()
_warned_missing = False


def enabled() -> bool:
    return bool(flag("PROACTIVE_DECISIONS_LOG", False))


def session_of(raw: Any) -> Optional[str]:
    """The visit's PostHog session id as the widget named it, or None for anything that is no UUID."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().lower()
    return text if _UUID.match(text) else None


def row_of(visitor_id: Optional[str], session_id: Any, site: Optional[str], mode: str, moment: str, visit: Any,
           word: Any, rules_showed: Optional[bool] = None) -> Optional[dict]:
    """The row of one decision, or None when there is no visitor to keep it for or the mode is not one we keep.
    `visit` is the decider's Visit and `word` its Decision (as decided: a late shadow word keeps `late`, so the row
    says both what Claude said and that "on" would not have had it)."""
    if not visitor_id or mode not in MODES:
        return None
    scores = {str(int(t)): round(float(p), 4) for t, p in (getattr(visit, "scores", None) or ())}
    age = getattr(visit, "age_s", None)
    row: dict[str, Any] = {
        "visitor_id": str(visitor_id)[:64],
        "session_id": session_of(session_id),
        "site": site if site in _SITES else None,
        "mode": mode,
        "moment": str(moment)[:20],
        "card": getattr(visit, "card", None),
        "rules_showed": rules_showed,
        "action": getattr(word, "action", None),
        "reason": getattr(word, "reason", None),
        "confidence": getattr(word, "confidence", None),
        "claude_action": getattr(word, "claude_action", None),
        "decided_by": getattr(word, "by", None) or "rules",
        "fail": getattr(word, "fail", None),
        "model": getattr(word, "model", None),
        "ms": getattr(word, "ms", None),
        "budget_ms": getattr(word, "budget_ms", None),
        "late": bool(getattr(word, "late", False)),
        "cell": getattr(word, "cell", None),
        "value_now": getattr(word, "value_now", None),
        "value_wait": getattr(word, "value_wait", None),
        "gen3": scores or None,
        "source": getattr(visit, "source", None),
        "device": getattr(visit, "device", None),
        "page_type": getattr(visit, "page_type", None),
        "visible_s": getattr(visit, "visible_s", None),
        "age_s": age if isinstance(age, int) else None,
        "stream_n": getattr(word, "stream_n", None),
    }
    return row


def _missing_table(e: Exception) -> bool:
    text = str(e).lower()
    code = str(getattr(e, "code", "") or "").upper()
    return code in ("42P01", "PGRST205") or (TABLE in text and ("does not exist" in text or "could not find" in text))


async def write(row: dict) -> bool:
    """Writes one row. True when written; False when not, and DECIDER_HEALTH says which way (the table missing, or a
    failure): the caller can tell "nothing to do" from "it broke" (rule 7). Never raises."""
    global _warned_missing
    from app.db.supabase import _run_sync, get_client
    from app.services.proactive_decider import DECIDER_HEALTH

    try:
        # Not idempotent: a retry after a disconnect that fell after the server wrote would double the row.
        await _run_sync(lambda: get_client().table(TABLE).insert(row).execute(), idempotent=False,
                        label="proactive_decisions")
    except Exception as e:
        if _missing_table(e):
            DECIDER_HEALTH["log_no_table"] += 1
            if not _warned_missing:
                _warned_missing = True
                logger.warning(f"[decider] {TABLE} missing (migration 061 not applied): decisions not kept, counted")
            return False
        DECIDER_HEALTH["log_failed"] += 1
        logger.warning(f"[decider] a decision was not kept ({type(e).__name__}: {e})")
        return False
    DECIDER_HEALTH["logged"] += 1
    _warned_missing = False
    return True


def log_soon(row: Optional[dict]) -> bool:
    """Keeps the row in the background: nothing waits for it. False when nothing was started (the switch off, no row,
    too many rows already waiting, or no loop to run it on)."""
    from app.services import proactive_decider

    if row is None or not enabled():
        return False
    if len(_pending) >= MAX_PENDING:
        proactive_decider.DECIDER_HEALTH["log_dropped"] += 1
        return False
    return proactive_decider._in_background(write(row), _pending)


def _reset_for_tests() -> None:
    global _warned_missing
    _pending.clear()
    _warned_missing = False
