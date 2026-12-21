"""Skye's one follow-up on Messenger (app.services.messenger_follow_up): who is owed it, what is said, that it is
decided once, and that shadow sends nothing."""

import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.db import supabase as db
from app.services import conversation_service, messenger_channel as mc, messenger_follow_up as fu
from config.settings import settings

NOW = datetime(2026, 12, 21, 13, 0, tzinfo=timezone.utc)


def ago(**delta) -> str:
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


def chat(**over) -> dict:
    conv = {"id": "c1", "status": "active", "mode": "ai", "tunnel": "sales", "assigned_agent_id": None,
            "visitor_email": None, "visitor_phone": None, "last_user_message_at": ago(minutes=30),
            "metadata": {"chat_channel": "messenger", "messenger": {"page_id": "PAGE1", "psid": "PSID1"}}}
    conv.update(over)
    return conv


class World:
    """The database and the gateway as a test sets them."""

    def __init__(self, monkeypatch, rows, lead=None, sent=None):
        self.patches: list[tuple] = []
        self.sends: list[tuple] = []
        self.rows: list[tuple] = []
        self.order: list[str] = []
        self.ids: list = []
        self.times: list = []
        self.patch_ok = [True] * 10
        self.lead = {"origin_code": "LAX", "destination_code": "LHR"} if lead is None else lead
        self.result = {"sent": 1, "parts": 1, "parts_sent": 1} if sent is None else sent
        self.read = AsyncMock(return_value=rows)
        self.now = {c["id"]: c for c in rows}          # each chat as the second read finds it
        self.owed = AsyncMock(return_value=[])
        self.shown: list[tuple] = []
        monkeypatch.setattr(db, "get_messenger_follow_up_candidates", self.read)
        monkeypatch.setattr(db, "get_messenger_follow_up_chat", self._again)
        monkeypatch.setattr(db, "get_messenger_follow_up_notes_owed", self.owed)
        from app.realtime.manager import manager
        monkeypatch.setattr(manager, "push_stream_end", self._show)
        self.lead_read = AsyncMock(side_effect=lambda cid: self.lead)
        monkeypatch.setattr(db, "get_lead_trip", self.lead_read)
        monkeypatch.setattr(db, "patch_conversation_presence", self._patch)
        monkeypatch.setattr(mc, "send", self._send)
        monkeypatch.setattr(conversation_service, "add_message", self._add)

    async def _patch(self, cid, fields):
        self.order.append("patch")
        self.patches.append((cid, fields))
        return self.patch_ok.pop(0)

    async def _send(self, page_id, psid, messages, tag=None):
        self.order.append("send")
        self.sends.append((page_id, psid, messages))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def _again(self, cid):
        self.order.append("again")
        return self.now.get(cid, {})

    async def _show(self, cid, row):
        self.shown.append((cid, row))

    async def _add(self, cid, role, content, model_used=None, **kw):
        self.order.append("row")
        self.rows.append((cid, role, content, model_used, kw.get("outbound")))
        self.ids.append(kw.get("message_id"))
        self.times.append(kw.get("created_at"))
        return {"id": "r1", "role": role, "content": content}

    def states(self):
        return [p[1][fu.KEY]["state"] for p in self.patches]


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for k in fu.FOLLOW_UP_HEALTH:
        fu.FOLLOW_UP_HEALTH[k] = 0
    monkeypatch.setenv("MESSENGER_CHANNEL", "true")
    monkeypatch.setattr(settings, "messenger_gateway_url", "https://gateway.example.test")
    monkeypatch.setattr(settings, "messenger_gateway_secret", "s" * 32)
    monkeypatch.delenv("MESSENGER_FOLLOW_UP", raising=False)
    monkeypatch.delenv("MESSENGER_INBOX_QUIET", raising=False)
    yield


# ── the switch ────────────────────────────────────────────────────


@pytest.mark.parametrize("raw, mode", [(None, "shadow"), ("shadow", "shadow"), ("on", "on"), ("ON ", "on"),
                                       ("off", "off"), ("true", "shadow"), ("yes please", "shadow"), ("", "shadow")])
def test_the_switch_is_shadow_unless_it_says_on_or_off(monkeypatch, raw, mode):
    if raw is not None:
        monkeypatch.setenv("MESSENGER_FOLLOW_UP", raw)
    assert fu.mode() == mode and fu.health()["mode"] == mode


@pytest.mark.asyncio
async def test_off_reads_nothing_and_sends_nothing(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "off")
    w = World(monkeypatch, [chat()])
    assert (await fu.run_messenger_follow_up())["state"] == "off"
    assert w.read.await_count == 0 and not w.sends and not w.patches


@pytest.mark.asyncio
async def test_the_channel_off_sends_nothing_whatever_the_switch(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    monkeypatch.setenv("MESSENGER_CHANNEL", "false")
    w = World(monkeypatch, [chat()])
    assert (await fu.run_messenger_follow_up())["state"] == "off"
    assert w.read.await_count == 0 and not w.sends


@pytest.mark.asyncio
async def test_shadow_counts_and_marks_the_chat_and_sends_nothing(monkeypatch):
    w = World(monkeypatch, [chat()])
    out = await fu.run_messenger_follow_up()
    assert out == {"state": "shadow", "would_send": 1, "sent": 0, "failed": 0}
    assert not w.sends and not w.rows and w.states() == ["shadow"]
    assert fu.FOLLOW_UP_HEALTH["would_send"] == 1
    assert w.order == ["again", "patch"], "read again before its mark, as a real one is"
    assert w.lead_read.await_count == 0, "shadow says nothing, so it does not read what would be said"
    # Marked: the next minute's read brings it back, and it is not counted twice.
    marked = chat(metadata={**chat()["metadata"], fu.KEY: w.patches[0][1][fu.KEY]})
    w2 = World(monkeypatch, [marked])
    assert (await fu.run_messenger_follow_up())["would_send"] == 0 and not w2.patches
    assert fu.FOLLOW_UP_HEALTH["would_send"] == 1


@pytest.mark.asyncio
async def test_a_shadow_mark_that_is_not_written_is_not_counted(monkeypatch):
    w = World(monkeypatch, [chat()])
    w.patch_ok = [False]
    assert (await fu.run_messenger_follow_up())["would_send"] == 0
    assert fu.FOLLOW_UP_HEALTH["would_send"] == 0 and fu.FOLLOW_UP_HEALTH["mark_failed"] == 1


# ── on: one message, decided before it is sent ────────────────────


@pytest.mark.asyncio
async def test_on_the_chat_is_marked_then_written_to_then_the_line_is_kept(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()])
    out = await fu.run_messenger_follow_up()
    assert out == {"state": "on", "would_send": 0, "sent": 1, "failed": 0}
    assert w.order == ["again", "patch", "send", "patch", "row", "patch"], \
        "read again, then the decision, written before the send starts"
    assert w.states() == ["sending", "sent", "sent"]
    assert w.sends == [("PAGE1", "PSID1", [{"text": fu.ASK_CONTACT}])]
    assert w.rows == [("c1", "ai", fu.ASK_CONTACT, fu.MODEL, False)], "kept in the chat, never sent a second time"
    assert fu.FOLLOW_UP_HEALTH["sent"] == 1 and fu.FOLLOW_UP_HEALTH["failed"] == 0
    assert w.shown == [("c1", {"id": "r1", "role": "ai", "content": fu.ASK_CONTACT})], \
        "an agent with the chat open on the live stream sees the line without a refetch"
    assert w.ids == [fu.line_id("c1")] and fu.line_id("c1") != fu.note_id("c1") != fu.line_id("c2")
    assert w.times == [None], "stored as it goes: the insert's own time"
    assert [p[1][fu.KEY].get("note") for p in w.patches] == ["owed", "owed", "said"], \
        "its line is owed to the chat until it is stored"
    assert w.patches[1][1][fu.KEY]["words"] == "contact"
    assert w.patches[2][1][fu.KEY] == {**w.patches[1][1][fu.KEY], "note": "said"}


@pytest.mark.asyncio
async def test_a_line_that_cannot_be_shown_live_is_still_sent_and_stored(monkeypatch, caplog):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()])

    async def down(cid, row):
        raise RuntimeError("no stream")

    from app.realtime.manager import manager
    monkeypatch.setattr(manager, "push_stream_end", down)
    with caplog.at_level("WARNING", logger="app.services.messenger_follow_up"):
        out = await fu.run_messenger_follow_up()
    assert out["sent"] == 1 and out["failed"] == 0 and len(w.rows) == 1
    assert any("not shown live" in r.getMessage() and "no stream" in r.getMessage() for r in caplog.records)


# ── the chat is read again right before it is decided ─────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("since", [
    {"assigned_agent_id": "agent-7", "mode": "human"},      # an agent took it while its lead was read
    {"mode": "human"},
    {"last_user_message_at": "just now"},                   # its person wrote
    {"visitor_email": "client@example.org"},                # ... and left a contact
    {"status": "closed"},
    {"metadata": "decided"},                                # another process decided it
])
@pytest.mark.parametrize("how", ["on", "shadow"])
async def test_a_chat_that_changed_since_the_read_is_left_alone_and_not_marked(monkeypatch, since, how):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", how)
    w = World(monkeypatch, [chat()])
    if since.get("last_user_message_at"):
        since = {"last_user_message_at": ago(seconds=5)}
    if since.get("metadata"):
        since = {"metadata": {**chat()["metadata"], fu.KEY: {"state": "sending"}}}
    w.now["c1"] = chat(**since)
    out = await fu.run_messenger_follow_up()
    assert out == {"state": how, "would_send": 0, "sent": 0, "failed": 0}
    assert w.order == ["again"] and not w.sends and not w.patches and not w.rows
    assert not any(fu.FOLLOW_UP_HEALTH.values()), "in shadow too: its mark is a decision"


@pytest.mark.asyncio
async def test_a_chat_that_is_gone_is_left_alone(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()])
    w.now.clear()
    assert (await fu.run_messenger_follow_up())["sent"] == 0 and not w.sends and not w.patches


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["on", "shadow"])
async def test_a_chat_that_cannot_be_read_again_is_not_written_to_and_is_tried_next_minute(monkeypatch, how):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", how)
    w = World(monkeypatch, [chat()])
    monkeypatch.setattr(db, "get_messenger_follow_up_chat", AsyncMock(return_value=None))
    out = await fu.run_messenger_follow_up()
    assert out["sent"] == 0 and out["failed"] == 0 and out["would_send"] == 0
    assert not w.sends and not w.patches, "not marked"
    assert fu.FOLLOW_UP_HEALTH["read_failed"] == 1


@pytest.mark.asyncio
async def test_the_window_is_asked_of_a_new_clock_right_before_the_send(monkeypatch):
    """A chat 22 h 59 min quiet when the run began: read late (other chats' sends first), its 23 hours are over."""
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    began = datetime(2026, 12, 21, 13, 0, tzinfo=timezone.utc)
    edge = (began - timedelta(hours=22, minutes=59, seconds=59)).isoformat()
    clock = iter([began, began + timedelta(seconds=2)])
    monkeypatch.setattr(fu, "_now", lambda: next(clock))
    w = World(monkeypatch, [chat(last_user_message_at=edge)])
    out = await fu.run_messenger_follow_up()
    assert out["sent"] == 0 and not w.sends and not w.patches
    # The same chat a second earlier in its window is written to, and its mark carries the later clock.
    w = World(monkeypatch, [chat(last_user_message_at=(began - timedelta(hours=22, minutes=59, seconds=58))
                                 .isoformat())])
    clock = iter([began, began + timedelta(seconds=1)])
    assert (await fu.run_messenger_follow_up())["sent"] == 1
    assert {p[1][fu.KEY]["at"] for p in w.patches} == {(began + timedelta(seconds=1)).isoformat()}


# ── the pages ─────────────────────────────────────────────────────


def _page(n, start, **over):
    return [chat(id=f"x{start + i}", last_user_message_at=ago(minutes=600 - start - i), **over) for i in range(n)]


@pytest.mark.asyncio
async def test_rows_not_owed_it_do_not_stand_before_a_chat_that_is(monkeypatch):
    """A batch of chats with a contact (told only on the row) came back every minute and the chat behind them was
    never looked at."""
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    with_contact = _page(fu.BATCH, 0, visitor_email="client@example.org")
    behind = chat(id="behind")
    w = World(monkeypatch, [])
    w.now["behind"] = behind
    w.read.side_effect = [with_contact, [behind]]
    out = await fu.run_messenger_follow_up()
    assert out["sent"] == 1 and [s[1] for s in w.sends] == ["PSID1"] and w.patches[0][0] == "behind"
    first, second = w.read.await_args_list
    assert second.args[0] == with_contact[-1]["last_user_message_at"], "the next page starts after the last row"
    assert second.args[1] == first.args[1]
    assert first.kwargs == {"limit": fu.BATCH, "after_id": None}
    assert second.kwargs == {"limit": fu.BATCH, "after_id": with_contact[-1]["id"]}, \
        "and after its id: chats of the same instant behind the page's end are not passed over"


@pytest.mark.asyncio
async def test_a_short_page_is_the_last_one(monkeypatch):
    w = World(monkeypatch, _page(fu.BATCH - 1, 0, visitor_email="client@example.org"))
    await fu.run_messenger_follow_up()
    assert w.read.await_count == 1


@pytest.mark.asyncio
async def test_the_pages_end_at_their_number_and_when_the_read_stops_moving(monkeypatch):
    w = World(monkeypatch, [])
    pages = [_page(fu.BATCH, i * fu.BATCH, mode="human") for i in range(fu.PAGES + 3)]
    w.read.side_effect = pages
    await fu.run_messenger_follow_up()
    assert w.read.await_count == fu.PAGES == 10
    # A read that brings the same full page again (every row of one instant) is asked once more, not for ever.
    same = [chat(id=f"s{i}", mode="human", last_user_message_at="2026-12-21T10:00:00+00:00") for i in range(fu.BATCH)]
    w = World(monkeypatch, same)
    await fu.run_messenger_follow_up()
    assert w.read.await_count == 2
    # Pages of one instant with other ids are other pages: read on, to the short one.
    def instant(start, n):
        return [chat(id=f"t{start + i}", mode="human", last_user_message_at="2026-12-21T10:00:00+00:00")
                for i in range(n)]

    w = World(monkeypatch, [])
    w.read.side_effect = [instant(0, fu.BATCH), instant(20, fu.BATCH), instant(40, 3)]
    await fu.run_messenger_follow_up()
    assert w.read.await_count == 3
    assert [c.kwargs["after_id"] for c in w.read.await_args_list] == [None, "t19", "t39"]


@pytest.mark.asyncio
async def test_a_run_writes_to_a_batch_at_the_most_and_no_chat_twice(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    first, second = _page(fu.BATCH, 0), _page(fu.BATCH, fu.BATCH)
    w = World(monkeypatch, first + second)
    w.patch_ok = [True] * 200
    w.read.side_effect = [first, second]
    out = await fu.run_messenger_follow_up()
    assert out["sent"] == fu.BATCH == 20 and w.read.await_count == 1, "a full batch is the run's work"
    # A page that brings a chat of the page before again (the read moved under it) does not write to it twice.
    w = World(monkeypatch, first + second)
    w.patch_ok = [True] * 200
    held = [dict(c, mode="human") for c in first[:-1]] + [first[-1]]
    w.read.side_effect = [held, [first[-1]] + second[:3]]
    out = await fu.run_messenger_follow_up()
    assert out["sent"] == 4 and len(w.sends) == 4
    # A batch is the run's, not a page's: 5 of the first page and the whole second one would be 25.
    w = World(monkeypatch, first + second)
    w.patch_ok = [True] * 200
    w.read.side_effect = [[dict(c, mode="human") for c in first[:15]] + first[15:], second]
    assert (await fu.run_messenger_follow_up())["sent"] == fu.BATCH and len(w.sends) == fu.BATCH
    assert [p[0] for p in w.patches if p[1][fu.KEY]["state"] == "sending"].count(first[-1]["id"]) == 1


@pytest.mark.asyncio
async def test_a_later_page_that_cannot_be_read_ends_the_run_counted(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [])
    w.read.side_effect = [_page(fu.BATCH, 0, mode="human"), ConnectionError("no route")]
    assert (await fu.run_messenger_follow_up())["state"] == "read_failed"
    assert fu.FOLLOW_UP_HEALTH["read_failed"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("lead, text", [
    ({"origin_code": "LAX", "destination_code": "LHR"}, fu.ASK_CONTACT),
    ({"origin_code": "LAX", "destination_code": None}, fu.ASK_TRIP),
    ({"origin_code": "", "destination_code": "LHR"}, fu.ASK_TRIP),
    ({}, fu.ASK_TRIP),
])
async def test_the_contact_is_asked_when_the_route_is_known_the_trip_when_it_is_not(monkeypatch, lead, text):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()], lead=lead)
    await fu.run_messenger_follow_up()
    assert w.sends[0][2] == [{"text": text}]


def test_what_skye_says_names_no_price_and_has_no_long_dash():
    for text in (fu.ASK_CONTACT, fu.ASK_TRIP):
        assert "—" not in text and "–" not in text and "$" not in text
        assert not any(w in text.lower() for w in ("price", "fare", "cost", "cheap", "discount", "%"))
        assert text.startswith("Hi again, it's Skye from BuyBusinessClass.") and len(text) < 320


@pytest.mark.asyncio
async def test_a_decision_that_is_not_written_sends_nothing_and_is_tried_again(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()])
    w.patch_ok = [False]
    out = await fu.run_messenger_follow_up()
    assert out["sent"] == 0 and out["failed"] == 0 and not w.sends and not w.rows
    assert fu.FOLLOW_UP_HEALTH["mark_failed"] == 1


@pytest.mark.asyncio
async def test_a_lead_that_could_not_be_read_decides_nothing(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()])
    monkeypatch.setattr(db, "get_lead_trip", AsyncMock(return_value=None))
    out = await fu.run_messenger_follow_up()
    assert out["sent"] == 0 and not w.sends and not w.patches, "not marked: the next minute tries again"
    assert fu.FOLLOW_UP_HEALTH["read_failed"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("result, state, why", [
    ({"sent": 0, "failed": {"kind": "window_closed"}}, "failed", "window_closed"),
    ({"sent": 0, "failed": {"kind": "unavailable"}}, "failed", "unavailable"),
    ({"sent": 0, "failed": {"kind": "gateway"}}, "failed", "gateway"),
    ({"sent": 0}, "failed", None),
])
async def test_a_follow_up_known_not_to_have_gone_is_counted_and_not_kept_in_the_chat(monkeypatch, result, state, why):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()], sent=result)
    out = await fu.run_messenger_follow_up()
    assert out == {"state": "on", "would_send": 0, "sent": 0, "failed": 1}
    assert w.states() == ["sending", state] and w.patches[-1][1][fu.KEY].get("why") == why
    assert not w.rows, "what did not go is not shown as said"
    assert "note" not in w.patches[-1][1][fu.KEY], "known not to have gone: no line is owed about it"
    assert fu.FOLLOW_UP_HEALTH["failed"] == 1 and fu.FOLLOW_UP_HEALTH["sent"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    {"sent": 0, "failed": {"kind": "unknown"}},
    {"sent": 0, "parts": 2, "parts_sent": 1, "failed": {"kind": "window_closed"}},
    {"sent": 1, "failed": {"kind": "unknown"}},
])
async def test_a_follow_up_messenger_did_not_confirm_is_told_to_the_agents_and_never_sent_again(monkeypatch, result):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()], sent=result)
    out = await fu.run_messenger_follow_up()
    assert out["failed"] == 1 and out["sent"] == 0 and w.states() == ["sending", "unconfirmed", "unconfirmed"]
    assert w.rows == [("c1", "system", fu.UNCONFIRMED_NOTE, "template", False)]
    assert fu.FOLLOW_UP_HEALTH["unconfirmed"] == 1 and fu.FOLLOW_UP_HEALTH["failed"] == 0
    assert [p[1][fu.KEY].get("note") for p in w.patches] == ["owed", "owed", "said"], \
        "owed from the decision on, said once the line is stored"
    assert w.ids == [fu.note_id("c1")] and not w.shown
    assert not any("words" in p[1][fu.KEY] for p in w.patches), "nothing of Skye's is owed to the chat"
    assert w.patches[-1][1][fu.KEY] == {**w.patches[-2][1][fu.KEY], "note": "said"}


def test_the_agents_line_has_one_id_a_chat():
    assert fu.note_id("c1") == fu.note_id("c1") != fu.note_id("c2")
    import uuid
    assert uuid.UUID(fu.note_id("c1")).version == 5


@pytest.mark.asyncio
async def test_the_agents_line_not_stored_stays_owed_and_is_stored_by_a_later_run_without_a_send(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()], sent={"sent": 0, "failed": {"kind": "unknown"}})
    monkeypatch.setattr(conversation_service, "add_message", AsyncMock(return_value=None))
    await fu.run_messenger_follow_up()
    mark = w.patches[-1][1][fu.KEY]
    assert mark["note"] == "owed" and mark["state"] == "unconfirmed" and len(w.patches) == 2, "never said to be said"
    assert fu.FOLLOW_UP_HEALTH["note_unsaved"] == 1
    # The next minute: the chat is no candidate any more (decided), and its line is still owed.
    later = World(monkeypatch, [])
    later.owed.return_value = [{"id": "c1", "metadata": {fu.KEY: mark}},
                               {"id": "c2", "metadata": {fu.KEY: {"state": "unconfirmed", "note": "said"}}},
                               {"id": "c3", "metadata": None}, {"metadata": {fu.KEY: {"note": "owed"}}}]
    out = await fu.run_messenger_follow_up()
    assert out == {"state": "on", "would_send": 0, "sent": 0, "failed": 0} and not later.sends
    assert later.rows == [("c1", "system", fu.UNCONFIRMED_NOTE, "template", False)]
    assert later.ids == [fu.note_id("c1")], "the same id: a save made again never shows the line twice"
    assert later.patches == [("c1", {fu.KEY: {**mark, "note": "said"}})]
    assert later.owed.await_args.kwargs == {"limit": fu.BATCH}
    assert fu.FOLLOW_UP_HEALTH["note_unsaved"] == 1, "a row with no id is passed over, not a failure"


@pytest.mark.asyncio
async def test_a_follow_up_left_at_sending_is_told_to_the_agents_after_five_minutes_and_never_sent(monkeypatch):
    """The process stopped in the middle of a send, or what became of it could not be written."""
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()])
    w.patch_ok = [True, False, False]                # the decision is written, what became of the send is not
    assert (await fu.run_messenger_follow_up())["sent"] == 1
    left = w.patches[0][1][fu.KEY]
    assert left["state"] == "sending" and left["note"] == "owed"

    def owing(minutes):
        return [{"id": "c1", "metadata": {fu.KEY: {**left, "at": ago(minutes=minutes)}}}]

    young = World(monkeypatch, [])
    young.owed.return_value = owing(4)
    await fu.run_messenger_follow_up()
    assert not young.rows and not young.patches and fu.FOLLOW_UP_HEALTH["unrecorded"] == 0, "still in flight"
    old = World(monkeypatch, [])
    old.owed.return_value = owing(6)
    await fu.run_messenger_follow_up()
    assert old.rows == [("c1", "system", fu.UNRECORDED_NOTE, "template", False)] and not old.sends
    assert old.ids == [fu.note_id("c1")]
    mark = old.patches[0][1][fu.KEY]
    assert mark["state"] == "unrecorded" and mark["note"] == "said" and len(old.patches) == 1
    assert fu.FOLLOW_UP_HEALTH["unrecorded"] == 1 and fu.STALE_MINUTES == 5
    assert "not recorded" in fu.UNRECORDED_NOTE and fu.UNRECORDED_NOTE != fu.UNCONFIRMED_NOTE
    assert "may or may not have reached" in fu.UNRECORDED_NOTE and "not sent" not in fu.UNRECORDED_NOTE, \
        "it may have gone (Messenger took it and only the mark was lost): the agents are not told it did not"
    # Its line stored and the mark not written: owed still, told again next minute under the same id, counted once.
    fu.FOLLOW_UP_HEALTH["unrecorded"] = 0
    twice = World(monkeypatch, [])
    twice.patch_ok = [False, True]
    twice.owed.return_value = owing(6)
    await fu.run_messenger_follow_up()
    assert fu.FOLLOW_UP_HEALTH["unrecorded"] == 0 and len(twice.rows) == 1
    await fu.run_messenger_follow_up()
    assert fu.FOLLOW_UP_HEALTH["unrecorded"] == 1 and twice.ids == [fu.note_id("c1")] * 2
    # Its line not stored: not counted as told, still owed. A mark with no time is not in flight.
    unsaved = World(monkeypatch, [])
    unsaved.owed.return_value = [{"id": "c1", "metadata": {fu.KEY: {"state": "sending", "note": "owed"}}}]
    monkeypatch.setattr(conversation_service, "add_message", AsyncMock(return_value=None))
    await fu.run_messenger_follow_up()
    assert fu.FOLLOW_UP_HEALTH["unrecorded"] == 1 and fu.FOLLOW_UP_HEALTH["note_unsaved"] == 1
    assert not unsaved.patches


@pytest.mark.asyncio
async def test_the_owed_lines_are_stored_in_shadow_too_and_not_with_the_switch_off(monkeypatch):
    mark = {"state": "unconfirmed", "at": "2026-12-21T12:00:00+00:00", "note": "owed"}
    w = World(monkeypatch, [])
    w.owed.return_value = [{"id": "c1", "metadata": {fu.KEY: mark}}]
    await fu.run_messenger_follow_up()
    assert len(w.rows) == 1
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "off")
    w = World(monkeypatch, [])
    w.owed.return_value = [{"id": "c1", "metadata": {fu.KEY: mark}}]
    await fu.run_messenger_follow_up()
    assert not w.rows and w.owed.await_count == 0


@pytest.mark.asyncio
async def test_owed_lines_that_cannot_be_read_or_stored_do_not_stop_the_run(monkeypatch, caplog):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()])
    w.owed.side_effect = ConnectionError("no route")
    with caplog.at_level("WARNING", logger="app.services.messenger_follow_up"):
        assert (await fu.run_messenger_follow_up())["sent"] == 1
    assert fu.FOLLOW_UP_HEALTH["read_failed"] == 1
    assert any("still owed could not be read" in r.getMessage() for r in caplog.records)
    w = World(monkeypatch, [chat()])
    w.owed.return_value = [{"id": "c9", "metadata": {fu.KEY: {"note": "owed"}}}] * 2
    real = w._add

    async def add(cid, *a, **kw):
        if cid == "c9":
            raise RuntimeError("boom")
        return await real(cid, *a, **kw)

    monkeypatch.setattr(conversation_service, "add_message", add)
    assert (await fu.run_messenger_follow_up())["sent"] == 1
    assert fu.FOLLOW_UP_HEALTH["note_unsaved"] == 2


@pytest.mark.asyncio
async def test_a_send_that_raises_is_counted_and_the_chat_stays_decided(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat(), chat(id="c2")], sent=RuntimeError("boom"))
    out = await fu.run_messenger_follow_up()
    assert out["failed"] == 2 and out["sent"] == 0, "one chat's failure does not stop the next one's turn"
    assert w.states() == ["sending", "sending"] and len(w.sends) == 2 and not w.shown
    assert fu.FOLLOW_UP_HEALTH["failed"] == 2


@pytest.mark.asyncio
async def test_sent_with_its_line_not_stored_is_still_sent_and_counted(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()])
    monkeypatch.setattr(conversation_service, "add_message", AsyncMock(return_value=None))
    out = await fu.run_messenger_follow_up()
    assert out["sent"] == 1 and len(w.sends) == 1
    assert fu.FOLLOW_UP_HEALTH["row_unsaved"] == 1 and fu.FOLLOW_UP_HEALTH["sent"] == 1
    assert not w.shown, "nothing stored, nothing to show"
    mark = w.patches[-1][1][fu.KEY]
    assert len(w.patches) == 2 and mark["state"] == "sent" and mark["note"] == "owed", "its line is still owed"


@pytest.mark.asyncio
@pytest.mark.parametrize("words, text", [("contact", fu.ASK_CONTACT), ("trip", fu.ASK_TRIP)])
async def test_the_line_of_a_follow_up_that_went_is_stored_by_a_later_run_and_never_sent_again(
        monkeypatch, words, text):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    mark = {"state": "sent", "at": "2026-12-21T12:00:00+00:00", "note": "owed", "words": words}
    w = World(monkeypatch, [])
    w.owed.return_value = [{"id": "c1", "metadata": {fu.KEY: mark}}]
    out = await fu.run_messenger_follow_up()
    assert out == {"state": "on", "would_send": 0, "sent": 0, "failed": 0} and not w.sends
    assert w.rows == [("c1", "ai", text, fu.MODEL, False)] and w.ids == [fu.line_id("c1")]
    assert w.times == ["2026-12-21T12:00:00+00:00"], "under the time it went: an answer since stays after it"
    assert w.shown == [("c1", {"id": "r1", "role": "ai", "content": text})], "and shown live"
    assert w.patches == [("c1", {fu.KEY: {**mark, "note": "said"}})]
    assert fu.FOLLOW_UP_HEALTH["row_unsaved"] == 0 and fu.FOLLOW_UP_HEALTH["sent"] == 0
    # Still not stored: counted, still owed.
    again = World(monkeypatch, [])
    again.owed.return_value = [{"id": "c1", "metadata": {fu.KEY: mark}}]
    monkeypatch.setattr(conversation_service, "add_message", AsyncMock(return_value=None))
    await fu.run_messenger_follow_up()
    assert fu.FOLLOW_UP_HEALTH["row_unsaved"] == 1 and not again.patches and not again.shown


@pytest.mark.asyncio
async def test_a_line_stored_with_its_mark_not_written_is_kept_again_under_the_same_id(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat()])
    w.patch_ok = [True, True, False]
    assert (await fu.run_messenger_follow_up())["sent"] == 1
    assert fu.FOLLOW_UP_HEALTH["row_unsaved"] == 0 and len(w.rows) == 1, "stored is stored"


# ── a switch that changes under the run ───────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("began, turned", [
    ("on", ("MESSENGER_FOLLOW_UP", "off")), ("on", ("MESSENGER_FOLLOW_UP", "shadow")),
    ("on", ("MESSENGER_CHANNEL", "false")), ("shadow", ("MESSENGER_FOLLOW_UP", "on")),
    ("shadow", ("MESSENGER_FOLLOW_UP", "off")), ("shadow", ("MESSENGER_CHANNEL", "false")),
])
async def test_a_switch_turned_while_the_run_waits_stops_it_and_spends_no_chat_s_decision(
        monkeypatch, began, turned):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", began)
    w = World(monkeypatch, [chat(), chat(id="c2")])
    real = w._again

    async def again(cid):
        monkeypatch.setenv(*turned)          # someone turns the switch while the chat is read
        return await real(cid)

    monkeypatch.setattr(db, "get_messenger_follow_up_chat", again)
    out = await fu.run_messenger_follow_up()
    assert out["sent"] == 0 and out["would_send"] == 0 and out["failed"] == 0
    assert not w.sends and not w.patches and not w.rows, "not marked: the chat is still owed its one decision"
    assert w.order == ["again"], "and the next chat is not started"
    assert not any(fu.FOLLOW_UP_HEALTH.values())


@pytest.mark.asyncio
async def test_a_chat_with_nobody_to_write_to_is_counted_and_left(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    for target in ({}, {"page_id": "PAGE1"}, {"psid": "PSID1"}, None):
        w = World(monkeypatch, [chat(metadata={"chat_channel": "messenger", "messenger": target})])
        out = await fu.run_messenger_follow_up()
        assert out["sent"] == 0 and not w.sends and not w.patches
    assert fu.FOLLOW_UP_HEALTH["no_target"] == 4


@pytest.mark.asyncio
async def test_a_read_that_fails_is_counted_and_nothing_is_sent(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [])
    w.read.side_effect = ConnectionError("no route")
    assert (await fu.run_messenger_follow_up())["state"] == "read_failed"
    assert fu.FOLLOW_UP_HEALTH["read_failed"] == 1 and not w.sends


@pytest.mark.asyncio
async def test_the_read_asks_for_the_window_and_a_batch(monkeypatch):
    w = World(monkeypatch, [])
    await fu.run_messenger_follow_up()
    after, before = w.read.await_args.args
    now = datetime.now(timezone.utc)
    assert abs((now - datetime.fromisoformat(after)).total_seconds() - fu.WINDOW_HOURS * 3600) < 5
    assert abs((now - datetime.fromisoformat(before)).total_seconds() - fu.AFTER_MINUTES * 60) < 5
    assert w.read.await_args.kwargs == {"limit": fu.BATCH, "after_id": None}
    assert fu.AFTER_MINUTES == 20 and fu.WINDOW_HOURS == 23, "an hour inside Messenger's 24"


# ── who is owed it (rule 5: each branch, and the chat that is not on it) ─────


def at(**delta):
    return (NOW - timedelta(**delta)).isoformat()


def owed(**over):
    return fu.due(chat(**{"last_user_message_at": at(minutes=30), **over}), NOW)


def test_a_quiet_sales_chat_on_messenger_with_no_contact_is_owed_it():
    assert owed() is True
    assert owed(status="needs_agent") is True, "asked for a person, nobody took it: the bot may still ask the trip"
    assert owed(mode=None) is True and owed(tunnel=None) is True


@pytest.mark.parametrize("over", [
    {"metadata": {"chat_channel": "widget", "messenger": {"page_id": "P", "psid": "S"}}},
    {"metadata": {"messenger": {"page_id": "P", "psid": "S"}}},
    {"metadata": "not a dict"},
    {"mode": "human"},
    {"assigned_agent_id": "agent-1"},
    {"tunnel": "support"},
    {"status": "closed"},
    {"status": "completed"},
    {"visitor_email": "client@example.org"},
    {"visitor_phone": "202-555-0142"},
    {"last_user_message_at": None},
    {"last_user_message_at": "yesterday"},
])
def test_who_is_not_owed_it(over):
    assert owed(**over) is False


def test_an_e_mail_or_a_phone_of_spaces_is_no_contact():
    assert owed(visitor_email="  ", visitor_phone="") is True


@pytest.mark.parametrize("quiet, yes", [
    ({"minutes": 19, "seconds": 59}, False), ({"minutes": 20}, True), ({"hours": 5}, True),
    ({"hours": 22, "minutes": 59}, True), ({"hours": 23}, False), ({"hours": 30}, False),
])
def test_only_between_twenty_minutes_and_twenty_three_hours_of_quiet(quiet, yes):
    assert owed(last_user_message_at=at(**quiet)) is yes


def test_a_time_without_a_zone_is_read_as_utc():
    assert owed(last_user_message_at=(NOW - timedelta(minutes=30)).replace(tzinfo=None).isoformat()) is True


@pytest.mark.parametrize("state", ["shadow", "sending", "sent", "failed", "unconfirmed"])
def test_a_chat_decided_before_is_never_decided_again(state):
    meta = {**chat()["metadata"], fu.KEY: {"state": state, "at": at(hours=1)}}
    assert owed(metadata=meta) is False


def test_the_page_s_inbox_keeps_skye_out_only_while_the_quiet_is_on(monkeypatch):
    spoke = {**chat()["metadata"], "messenger_inbox_at": ago(minutes=5)}
    assert fu.due(chat(metadata=spoke), datetime.now(timezone.utc)) is True
    monkeypatch.setenv("MESSENGER_INBOX_QUIET", "true")
    assert fu.due(chat(metadata=spoke), datetime.now(timezone.utc)) is False
    long_ago = {**chat()["metadata"], "messenger_inbox_at": ago(minutes=45)}
    assert fu.due(chat(metadata=long_ago), datetime.now(timezone.utc)) is True


@pytest.mark.asyncio
async def test_a_row_the_read_brought_that_is_not_owed_is_left_alone(monkeypatch):
    monkeypatch.setenv("MESSENGER_FOLLOW_UP", "on")
    w = World(monkeypatch, [chat(visitor_email="client@example.org"), chat(id="c2", mode="human")])
    out = await fu.run_messenger_follow_up()
    assert out["sent"] == 0 and not w.sends and not w.patches


# ── the reads ─────────────────────────────────────────────────────


class Query:
    def __init__(self, table, log, data):
        self.asked = {"table": table}
        self._log, self._data = log, data

    @property
    def not_(self):
        self.asked["negated"] = self.asked.get("negated", 0) + 1
        return self

    def __getattr__(self, name):
        def call(*a, **kw):
            self.asked.setdefault(name, []).append((a, kw) if kw else a)
            return self
        return call

    def execute(self):
        self._log.append(self.asked)

        class Res:
            data = self._data
        return Res()


class Client:
    def __init__(self, data):
        self.log, self._data = [], data

    def table(self, name):
        return Query(name, self.log, self._data)


async def inline(fn, *a, **kw):
    return fn()


REAL_CANDIDATES = db.get_messenger_follow_up_candidates
REAL_CHAT = db.get_messenger_follow_up_chat
NEVER_OWED = [("tunnel.is.null,tunnel.eq.sales",), ("visitor_email.is.null,visitor_email.eq.",),
              ("visitor_phone.is.null,visitor_phone.eq.",)]
REAL_OWED = db.get_messenger_follow_up_notes_owed
REAL_LEAD_TRIP = db.get_lead_trip


@pytest.mark.asyncio
async def test_the_candidates_are_open_ai_unheld_messenger_chats_in_the_window_longest_quiet_first(monkeypatch):
    client = Client([{"id": "c1"}])
    monkeypatch.setattr(db, "get_client", lambda: client)
    monkeypatch.setattr(db, "_run_sync", inline)
    assert await REAL_CANDIDATES("2026-12-20T14:00:00+00:00", "2026-12-21T12:40:00+00:00", limit=7) == [{"id": "c1"}]
    asked, = client.log
    assert asked["table"] == "conversations"
    assert asked["in_"] == [("status", list(db.OPEN_STATUSES))]
    assert asked["eq"] == [("mode", "ai"), ("metadata->>chat_channel", "messenger")]
    assert asked["is_"] == [("assigned_agent_id", "null"), ("metadata->>messenger_follow_up", "null")], \
        "a chat decided leaves the read: it never stands before one that is not"
    assert "negated" not in asked
    assert asked["gt"] == [("last_user_message_at", "2026-12-20T14:00:00+00:00")]
    assert asked["or_"] == NEVER_OWED, "left out by the read, so they never fill its limit"
    assert asked["lte"] == [("last_user_message_at", "2026-12-21T12:40:00+00:00")]
    assert asked["order"] == [("last_user_message_at",), ("id",)] and asked["limit"] == [(7,)]
    for column in ("id", "status", "mode", "tunnel", "assigned_agent_id", "metadata", "last_user_message_at",
                   "visitor_email", "visitor_phone"):
        assert column in asked["select"][0][0]


@pytest.mark.asyncio
async def test_the_next_page_starts_after_a_time_and_an_id(monkeypatch):
    client = Client([])
    monkeypatch.setattr(db, "get_client", lambda: client)
    monkeypatch.setattr(db, "_run_sync", inline)
    row = "0b6f1f0e-5a0c-4f6e-9a55-3c1d2e4f5a6b"
    await REAL_CANDIDATES("2026-12-21T07:42:00.123456Z", "2026-12-21T12:40:00+00:00", limit=20, after_id=row)
    asked, = client.log
    at = "2026-12-21T07:42:00.123456+00:00"
    assert asked["or_"] == NEVER_OWED + [
        (f'last_user_message_at.gt."{at}",and(last_user_message_at.eq."{at}",id.gt.{row})',)]
    assert "gt" not in asked and asked["lte"] == [("last_user_message_at", "2026-12-21T12:40:00+00:00")]
    assert asked["order"] == [("last_user_message_at",), ("id",)]
    assert asked["is_"][-1] == ("metadata->>messenger_follow_up", "null") and asked["eq"][0] == ("mode", "ai")
    # What goes into the filter written by hand is a time and an id, or nothing is asked.
    for time, ident in (("2026-12-21T07:42:00+00:00", "x),id.gt.0"), ('"),or(id.gt.0', row)):
        with pytest.raises(ValueError):
            await REAL_CANDIDATES(time, "2026-12-21T12:40:00+00:00", after_id=ident)
    assert len(client.log) == 1


@pytest.mark.asyncio
async def test_a_candidates_read_that_fails_raises(monkeypatch):
    async def down(*a, **kw):
        raise ConnectionError("no route")

    monkeypatch.setattr(db, "get_client", lambda: None)
    monkeypatch.setattr(db, "_run_sync", down)
    with pytest.raises(ConnectionError):
        await REAL_CANDIDATES("a", "b")


@pytest.mark.asyncio
async def test_the_chat_read_again_is_that_one_row_empty_when_gone_and_none_when_not_read(monkeypatch, caplog):
    client = Client([{"id": "c1", "mode": "human"}])
    monkeypatch.setattr(db, "get_client", lambda: client)
    monkeypatch.setattr(db, "_run_sync", inline)
    assert await REAL_CHAT("c1") == {"id": "c1", "mode": "human"}
    asked, = client.log
    assert asked["table"] == "conversations" and asked["eq"] == [("id", "c1")] and asked["limit"] == [(1,)]
    assert asked["select"] == [(db._FOLLOW_UP_COLUMNS,)], "the columns the candidates are judged on"
    monkeypatch.setattr(db, "get_client", lambda: Client([]))
    assert await REAL_CHAT("c1") == {}

    async def down(*a, **kw):
        raise ConnectionError("no route")

    monkeypatch.setattr(db, "_run_sync", down)
    with caplog.at_level("WARNING", logger="app.db.supabase"):
        assert await REAL_CHAT("c1") is None
    assert any("get_messenger_follow_up_chat failed" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_the_lines_owed_are_read_by_their_mark_and_a_read_that_fails_raises(monkeypatch):
    client = Client([{"id": "c1", "metadata": {}}])
    monkeypatch.setattr(db, "get_client", lambda: client)
    monkeypatch.setattr(db, "_run_sync", inline)
    assert await REAL_OWED(limit=7) == [{"id": "c1", "metadata": {}}]
    asked, = client.log
    assert asked["table"] == "conversations" and asked["limit"] == [(7,)]
    assert asked["eq"] == [("metadata->messenger_follow_up->>note", "owed")]

    async def down(*a, **kw):
        raise ConnectionError("no route")

    monkeypatch.setattr(db, "_run_sync", down)
    with pytest.raises(ConnectionError):
        await REAL_OWED()


@pytest.mark.asyncio
async def test_the_lead_s_route_is_its_latest_row_empty_with_no_lead_and_none_when_not_read(monkeypatch, caplog):
    client = Client([{"origin_code": "LAX", "destination_code": "LHR"}])
    monkeypatch.setattr(db, "get_client", lambda: client)
    monkeypatch.setattr(db, "_run_sync", inline)
    assert await REAL_LEAD_TRIP("c1") == {"origin_code": "LAX", "destination_code": "LHR"}
    asked, = client.log
    assert asked["table"] == "leads" and asked["eq"] == [("conversation_id", "c1")] and asked["limit"] == [(1,)]
    assert asked["order"] == [(("created_at",), {"desc": True})]
    monkeypatch.setattr(db, "get_client", lambda: Client([]))
    assert await REAL_LEAD_TRIP("c1") == {}

    async def down(*a, **kw):
        raise ConnectionError("no route")

    monkeypatch.setattr(db, "_run_sync", down)
    with caplog.at_level("WARNING", logger="app.db.supabase"):
        assert await REAL_LEAD_TRIP("c1") is None
    assert any("get_lead_trip failed" in r.getMessage() for r in caplog.records)


# ── where it is wired ─────────────────────────────────────────────


def test_the_scheduler_runs_it_every_minute_and_health_shows_it():
    import inspect

    from app.services import scheduler

    src = inspect.getsource(scheduler)
    assert '("messenger_follow_up", run_messenger_follow_up, 60),' in src
    h = mc.health()["follow_up"]
    assert set(fu.FOLLOW_UP_HEALTH) < set(h) and h["mode"] == "shadow"


def test_migration_061_only_rewrites_the_page_s_two_automatic_texts():
    from pathlib import Path

    sql = (Path(__file__).parent.parent / "migrations" / "061_messenger_page_replies.sql").read_text()
    assert "APPLIED: nu" in sql and sql.count("BEGIN;") == sql.count("COMMIT;") == 1 and "lock_timeout" in sql
    body = sql[sql.index("BEGIN;"):]
    assert "m.role = 'agent'" in body and "c.metadata->>'chat_channel' = 'messenger'" in body
    assert "SET role = 'system'" in body and f"model_used = '{mc.PAGE_MODEL}'" in body
    assert mc.PAGE_LINE.split("{text}")[0] in body, "the same words the code writes"
    assert body.count(" LIKE '") == 2 and "DELETE" not in body.upper() and "conversations c\nSET" not in body


@pytest.mark.asyncio
async def test_the_time_a_late_line_was_said_reaches_the_insert_and_no_other_message_carries_one(monkeypatch):
    stored = AsyncMock(return_value={"id": "m1", "role": "ai", "content": "x"})
    monkeypatch.setattr(db, "add_message", stored)
    said = "2026-12-21T12:00:00+00:00"
    await conversation_service.add_message("c1", "ai", "x", model_used=fu.MODEL, outbound=False,
                                           message_id="m1", created_at=said)
    assert stored.await_args.kwargs == {"message_id": "m1", "created_at": said}
    await conversation_service.add_message("c1", "ai", "x", model_used=fu.MODEL, outbound=False, message_id="m1")
    assert stored.await_args.kwargs == {"message_id": "m1"}
