"""The summary's count: one summary shown is one step towards the loop, and the same message again is never two.

Each summary shown counted two steps (the attempt, then the summary again on top of it), so the second render already
met the loop's "tell me the trip in one line": 14 of the 17 chats that met the loop in the 60 days to 30 Nov 2026 had
seen one summary. The loop is meant for the third render of the same summary (LOOP_ESCALATION_AT), the fourth offers a
consultant (tests/test_corrections_complete.py). A message sent again (the widget's retry of a send whose answer never
arrived, the backstop's second run on the same message) gets the same summary back without a step:
corrections.counted_already.

Through the pipeline, to the reply the client gets and the count the turn leaves on the chat.
"""

from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time

from tests.test_corrections_complete import _CID, _FULL_VISITOR, ALISTAIR_LEAD, _patches

_LEAD = {**ALISTAIR_LEAD, "return_date": "2026-10-20"}
# A correction that leaves the summary as it was: it reopens the summary, and the same summary comes back.
_SAID = "Round trip, returning on October 20"
_OTHER = "Returning on October 20, please"


async def _turn(message: str, meta: dict, at: str, count_write_fails: bool = False):
    """The reply and the chat's metadata after the turn (each write is the whole metadata: the last one stands).
    `count_write_fails`: the count's own write (before the summary is shown) does not go through."""
    from app.pipeline.generator import GeneratedResponse
    from app.pipeline.orchestrator import _pipeline

    conv = {"id": _CID, "mode": "ai", "status": "active", "tunnel": "sales", "metadata": dict(meta)}
    stub = GeneratedResponse(text="Noted.", model_used="sonnet", tool_entities=None)
    saved: list[dict] = []

    async def _update(_cid, data, *_a, **_k):
        written = (data or {}).get("metadata")
        if count_write_fails and written and "summary_render_count" in written and "summary_shown_at" not in written:
            raise RuntimeError("down")
        if written is not None:
            saved.append(dict(written))

    with freeze_time(at), _patches(conv, dict(_LEAD), update_conversation=AsyncMock(side_effect=_update)), \
            patch("app.pipeline.orchestrator.generate_response", return_value=stub), \
            patch("app.pipeline.orchestrator._taken_by_agent", new=AsyncMock(return_value=None)), \
            patch("app.services.routing.queue_for_person", new=AsyncMock(return_value=True)):
        resp = await _pipeline(_CID, message, "sales", _FULL_VISITOR, None, _persist_state={"ai_persisted": False})
    return resp, (saved[-1] if saved else dict(conv["metadata"]))


def _summary(resp) -> bool:
    return "Is everything correct?" in resp.message and "one line" not in resp.message


class TestOneSummaryOneStep:

    @pytest.mark.asyncio
    async def test_one_summary_shown_counts_one(self):
        resp, meta = await _turn("hmm", {}, "2026-07-20 10:00:00")
        assert _summary(resp)
        assert meta.get("summary_shown_at")
        assert meta["summary_render_count"] == 1

    @pytest.mark.asyncio
    async def test_the_same_message_again_keeps_one(self):
        """The same words again 20 seconds later, as the widget's retry sends them: they reopen the summary (a
        return date is a correction), and the same summary comes back without a step."""
        first, meta = await _turn(_SAID, {}, "2026-07-20 10:00:00")
        again, meta = await _turn(_SAID, meta, "2026-07-20 10:00:20")
        assert _summary(first) and _summary(again)
        assert meta["summary_render_count"] == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("message,at", [
        (_SAID, "2026-07-20 10:05:00"),     # the same words, minutes later: a message of its own
        (_OTHER, "2026-07-20 10:00:20"),    # other words, at once
    ])
    async def test_control_a_message_of_its_own_is_a_step(self, message, at):
        _, meta = await _turn(_SAID, {}, "2026-07-20 10:00:00")
        resp, meta = await _turn(message, meta, at)
        assert _summary(resp)
        assert meta["summary_render_count"] == 2

    @pytest.mark.asyncio
    async def test_a_second_summary_counts_two_and_the_third_meets_the_loop(self):
        _, meta = await _turn("hmm", {}, "2026-07-20 10:00:00")
        second, meta = await _turn(_SAID, meta, "2026-07-20 10:05:00")
        assert _summary(second)
        assert meta["summary_render_count"] == 2
        third, meta = await _turn(_OTHER, meta, "2026-07-20 10:10:00")
        assert "one line" in third.message
        assert meta["summary_render_count"] == 3


    @pytest.mark.asyncio
    async def test_a_count_not_written_goes_with_the_summary(self):
        """The count's own write fails (logged): the summary's write carries the count, the summary it counts and the
        message it counted, so the same message again still finds them."""
        first, meta = await _turn(_SAID, {}, "2026-07-20 10:00:00", count_write_fails=True)
        assert _summary(first)
        assert meta["summary_render_count"] == 1 and meta.get("summary_fingerprint")
        assert meta.get("summary_counted_said") and meta.get("summary_counted_at")
        again, meta = await _turn(_SAID, meta, "2026-07-20 10:00:20")
        assert _summary(again)
        assert meta["summary_render_count"] == 1


class TestCountedAlready:
    """corrections.counted_already: the same summary, the same words (spaces and case aside), under two minutes."""

    def test_the_rule_and_what_falls_outside_it(self, caplog):
        from datetime import datetime, timezone

        from app.pipeline.corrections import counted_already, said_mark

        now = datetime(2026, 7, 20, 10, 0, 30, tzinfo=timezone.utc)
        meta = {"summary_fingerprint": "fp", "summary_counted_said": said_mark("Round trip,  returning"),
                "summary_counted_at": "2026-07-20T10:00:00+00:00"}
        assert counted_already(meta, "fp", "round trip, returning", now)
        assert not counted_already(meta, "other", "round trip, returning", now)       # another summary on screen
        assert not counted_already(meta, "fp", "round trip", now)                     # other words
        assert not counted_already({**meta, "summary_counted_at": "2026-07-20T10:02:30+00:00"}, "fp",
                                   "round trip, returning", now)                      # a time ahead of now
        assert not counted_already(None, "fp", "round trip, returning", now)
        assert not counted_already({**meta, "summary_counted_at": "not a time"}, "fp", "round trip, returning", now)
        assert "unreadable" in caplog.text                                            # said, never silent
