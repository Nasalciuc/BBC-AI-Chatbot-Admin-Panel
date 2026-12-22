"""The queue cannot grow in silence — health, alert, load signal.

Ten people notified is nine people assuming somebody else will take it. The
system watches instead of trusting.
"""

import os
import sys
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoieCJ9.sig")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.api import cron
from app.api.cron import _QUEUE_ALERT, run_queue_stall_alert
from app.services.routing import STICKY_HEALTH

# The read itself, kept before the fixture below replaces it for every test.
READ_THE_PEOPLE = cron.db.get_queue_alert_recipients
COUNT_ONLINE = cron.db.count_online_operators


def _reset():
    _QUEUE_ALERT.update({"last_sent_at": None, "last_count": 0, "active": False, "told": (),
                         "recovery_tries": 0, "told_offline": (),
                         "offline_pending": False})


def _stats(waiting, oldest, stalled=None):
    return AsyncMock(return_value={"waiting_now": waiting, "oldest_seconds": oldest,
                                   "stalled_by_tunnel": stalled or {},
                                   "claimed_today": 0, "avg_time_to_claim_seconds": None})


@pytest.fixture(autouse=True)
def nobody_asked_for_the_alert_by_name(monkeypatch):
    """users.queue_alerts (060) is on for nobody unless a test says who: the alert goes to super@ alone."""
    people = AsyncMock(return_value=[])
    monkeypatch.setattr(cron.db, "get_queue_alert_recipients", people)
    # An operator is online unless a test says otherwise (QUEUE_ALERT_OFFLINE_ONCE).
    monkeypatch.setattr(cron.db, "count_online_operators", AsyncMock(return_value=1))
    return people


# ══════════════════════════════════════════════════════════════
# The stall alert: shout once, again only on growth, recover once
# ══════════════════════════════════════════════════════════════

class TestStallAlert:
    @pytest.mark.asyncio
    async def test_one_alert_then_suppressed_inside_the_cooldown(self):
        _reset()
        email = AsyncMock(return_value=True)
        with patch.object(cron.db, "get_queue_stats", _stats(2, 200)), \
             patch("app.services.email.send_queue_alert_email", email):
            first = await run_queue_stall_alert()
            second = await run_queue_stall_alert()
        assert first["state"] == "alerted"
        assert second["state"] == "suppressed"
        assert email.await_count == 1

    @pytest.mark.asyncio
    async def test_growth_breaks_through_the_cooldown(self):
        _reset()
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200)):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(5, 260)):
                out = await run_queue_stall_alert()
        assert out["state"] == "alerted", "more people waiting is new information"
        assert email.await_count == 2

    @pytest.mark.asyncio
    async def test_recovery_sends_exactly_one_email_then_silence(self):
        _reset()
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200)):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                rec = await run_queue_stall_alert()
                after = await run_queue_stall_alert()
        assert rec["state"] == "recovered"
        assert after["state"] == "ok"
        assert email.await_count == 2, "one alert + one recovery, nothing more"

    @pytest.mark.asyncio
    async def test_a_young_queue_is_not_a_stalled_queue(self):
        _reset()
        email = AsyncMock(return_value=True)
        with patch.object(cron.db, "get_queue_stats", _stats(4, 60)), \
             patch("app.services.email.send_queue_alert_email", email):
            out = await run_queue_stall_alert()
        assert out["state"] == "ok"
        email.assert_not_awaited(), "waiting 60s is a queue, not a stall"

    def test_the_job_runs_every_60s(self):
        import inspect

        from app.services import scheduler

        src = inspect.getsource(scheduler)
        assert '("queue_stall_alert", run_queue_stall_alert, 60),' in src

    @pytest.mark.asyncio
    async def test_the_alert_and_the_recovery_are_the_queues_own_email(self):
        """20-21 Nov 2026: the alert borrowed the chat-waiting e-mail with "-" for a chat id, so its button
        opened /chats?highlight=- and the panel asked for chat "-" (a 502, twice a click)."""
        _reset()
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 249)):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                await run_queue_stall_alert()
        assert email.await_args_list[0].kwargs == {"waiting": 2, "oldest_seconds": 249}
        assert email.await_args_list[1].kwargs == {"waiting": 0, "oldest_seconds": 0, "recovered": True}

    @pytest.mark.asyncio
    async def test_an_email_that_did_not_go_is_not_an_alert(self):
        """Rule 7: the sender answers False without raising. Not sent, the next minute tries again instead of
        cooling down for fifteen, and no recovery e-mail follows an alert nobody got."""
        _reset()
        email = AsyncMock(side_effect=[False, True])
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(2, 200)):
            failed = await run_queue_stall_alert()
            again = await run_queue_stall_alert()
        assert failed["state"] == "email_failed" and again["state"] == "alerted"
        assert email.await_count == 2

        _reset()
        email = AsyncMock(return_value=False)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200)):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                out = await run_queue_stall_alert()
        assert out["state"] == "ok" and email.await_count == 1, "nothing was alerted, nothing to recover"

    @pytest.mark.asyncio
    async def test_a_recovery_that_did_not_go_is_told_again_the_next_minute(self):
        """Otherwise nobody knows the stall is over. Once it went, silence (rule 5: the queue stays empty)."""
        _reset()
        before = dict(cron.QUEUE_ALERT_HEALTH)
        email = AsyncMock(side_effect=[True, False, True])
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200)):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                failed = await run_queue_stall_alert()
                again = await run_queue_stall_alert()
                after = await run_queue_stall_alert()
        assert failed == {"state": "recovered", "emailed": False}
        assert again == {"state": "recovered", "emailed": True}
        assert after["state"] == "ok" and email.await_count == 3
        assert [k.kwargs for k in email.await_args_list[1:]] == [{"waiting": 0, "oldest_seconds": 0, "recovered": True}] * 2
        delta = {k: cron.QUEUE_ALERT_HEALTH[k] - before[k] for k in before}
        assert delta == {"alerts_sent": 1, "alerts_failed": 0, "recoveries_sent": 1, "recoveries_failed": 1,
                         "recipients_unread": 0, "people_copied": 0, "people_missed": 0, "offline_held": 0}

    @pytest.mark.asyncio
    async def test_an_alert_that_did_not_go_is_counted(self):
        """Rule 2: a stall nobody was told about is counted in /health, not only logged."""
        _reset()
        before = dict(cron.QUEUE_ALERT_HEALTH)
        with patch("app.services.email.send_queue_alert_email", AsyncMock(side_effect=RuntimeError("smtp"))), \
             patch.object(cron.db, "get_queue_stats", _stats(3, 300)):
            out = await run_queue_stall_alert()
        assert out == {"state": "email_failed", "waiting": 3}
        assert cron.QUEUE_ALERT_HEALTH["alerts_failed"] - before["alerts_failed"] == 1
        assert cron.QUEUE_ALERT_HEALTH["alerts_sent"] == before["alerts_sent"]

    def test_the_counts_are_in_health(self):
        import inspect

        from app.api import health

        src = inspect.getsource(health.health_detail)
        assert src.count('"queue_alert": dict(QUEUE_ALERT_HEALTH)') == 2, "both answers, short and full"


class TestQueueEmail:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("waiting, oldest, subject, lead", [
        (2, 249, "Queue stalled — 2 clients waiting, the oldest 4 min",
         "2 clients are waiting for a person and nobody has taken their chats."),
        (1, 130, "Queue stalled — 1 client waiting, the oldest 2 min",
         "1 client is waiting for a person and nobody has taken the chat."),
        (3, 4000, "Queue stalled — 3 clients waiting, the oldest 1 h 07 min",
         "3 clients are waiting for a person and nobody has taken their chats."),
    ])
    async def test_the_alert_says_how_many_and_since_when_and_links_to_the_chats(self, waiting, oldest, subject,
                                                                                 lead):
        from app.services import email as mail

        send = AsyncMock(return_value=True)
        with patch.object(mail, "_send_super_inbox_email", send), \
             patch.object(mail.settings, "admin_panel_url", "https://panel.example.test/"):
            assert await mail.send_queue_alert_email(waiting=waiting, oldest_seconds=oldest) is True
        kw = send.await_args.kwargs
        assert kw["subject"] == subject and lead in kw["html_body"] and lead in kw["text_body"]
        for body in (kw["html_body"], kw["text_body"]):
            assert "https://panel.example.test/chats" in body
            assert "highlight" not in body and "(-)" not in body

    @pytest.mark.asyncio
    async def test_the_recovery_says_the_queue_moves(self):
        from app.services import email as mail

        send = AsyncMock(return_value=True)
        with patch.object(mail, "_send_super_inbox_email", send):
            await mail.send_queue_alert_email(recovered=True)
        kw = send.await_args.kwargs
        assert kw["subject"] == "Queue no longer stalled"
        assert "nobody is waiting for a person" in kw["text_body"] and "highlight" not in kw["text_body"]

    @pytest.mark.asyncio
    async def test_a_recovery_with_clients_still_waiting_never_says_nobody_waits(self):
        """CodeRabbit #274: over is nobody past the threshold; two clients waiting a minute are said as such."""
        from app.services import email as mail

        send = AsyncMock(return_value=True)
        with patch.object(mail, "_send_super_inbox_email", send):
            await mail.send_queue_alert_email(waiting=2, oldest_seconds=60, recovered=True)
        kw = send.await_args.kwargs
        assert kw["subject"] == "Queue no longer stalled"
        for body in (kw["html_body"], kw["text_body"]):
            assert "2 clients are waiting, the oldest 1 min" in body
            assert "nobody" not in body

    @pytest.mark.asyncio
    async def test_the_cron_tells_the_recovery_who_still_waits(self):
        _reset()
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200)):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(2, 60)):
                rec = await run_queue_stall_alert()
        assert rec == {"state": "recovered", "emailed": True}
        assert email.await_args.kwargs == {"waiting": 2, "oldest_seconds": 60, "recovered": True}

    @pytest.mark.asyncio
    async def test_a_chat_waiting_still_links_to_its_chat(self):
        """Rule 5: the e-mail for one real chat is unchanged."""
        from app.services import email as mail

        send = AsyncMock(return_value=True)
        with patch.object(mail, "_send_super_inbox_email", send), \
             patch.object(mail.settings, "admin_panel_url", "https://panel.example.test"):
            await mail.send_super_alert_email(conversation_id="c0000000-0000-4000-8000-000000000001",
                                              visitor_name=None, visitor_phone=None, visitor_email=None,
                                              tunnel="sales", last_message="hi", chat_number=3403)
        kw = send.await_args.kwargs
        assert kw["subject"].startswith("Chat #3403 waiting")
        assert "/chats?highlight=c0000000-0000-4000-8000-000000000001" in kw["text_body"]


# ══════════════════════════════════════════════════════════════
# Health: the numbers come from the right places
# ══════════════════════════════════════════════════════════════

def test_avg_time_to_claim_reads_claim_won_not_queued_at():
    import inspect

    from app.db import supabase as sb

    src = inspect.getsource(sb.get_queue_stats)
    assert '"claim_won"' in src
    assert "response_seconds" in src


def test_sticky_counters_sit_on_the_right_paths():
    import inspect

    from app.services import routing as rt

    src = inspect.getsource(rt.route_conversation)
    assert 'STICKY_HEALTH["sticky_routed"] += 1' in src

    from app.services import handoff as ho

    src2 = inspect.getsource(ho.fall_back_to_ai)
    assert 'STICKY_HEALTH["sticky_fell_back"] += 1' in src2
    assert '"affinity"' in src2, "only a fallen AFFINITY assignment counts"


def test_sticky_counters_exist():
    assert set(STICKY_HEALTH) == {"sticky_routed", "sticky_fell_back"}


def test_health_exposes_sticky_in_both_and_queue_in_the_full_payload():
    import pathlib

    src = (pathlib.Path(__file__).resolve().parent.parent / "app/api/health.py").read_text(encoding="utf-8")
    assert src.count('"sticky": dict(STICKY_HEALTH),') == 2
    assert '"queue": _queue_stats,' in src
    assert '"operator_load": _load,' in src


def test_operator_load_is_a_signal_never_a_barrier():
    import inspect

    from app.db import supabase as sb

    src = inspect.getsource(sb.get_operator_load)
    assert "never a barrier" in src
    # And nothing in routing consults it.
    from app.services import routing as rt

    assert "get_operator_load" not in inspect.getsource(rt)


# ══════════════════════════════════════════════════════════════
# Who is told by name (users.queue_alerts, migration 060)
# ══════════════════════════════════════════════════════════════

MANAGER = {"email": "support.manager@example.org", "tunnel_scope": "all"}
SUPPORT = {"email": "support.lead@example.org", "tunnel_scope": "support"}
SALES = {"email": "sales.lead@example.org", "tunnel_scope": "sales"}


class TestWhoIsToldByName:
    @pytest.mark.asyncio
    async def test_nobody_on_the_list_and_the_alert_is_sent_as_it_always_was(self):
        _reset()
        email = AsyncMock(return_value=True)
        with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})), \
             patch("app.services.email.send_queue_alert_email", email):
            assert (await run_queue_stall_alert())["state"] == "alerted"
        assert email.await_args.kwargs == {"waiting": 2, "oldest_seconds": 200}
        assert _QUEUE_ALERT["told"] == ()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stalled, copied", [
        ({"support": 1}, (MANAGER["email"], SUPPORT["email"])),          # a support chat waits: not the sales lead
        ({"sales": 3}, (MANAGER["email"], SALES["email"])),              # sales chats wait: not the support lead
        ({"sales": 1, "support": 2}, (MANAGER["email"], SUPPORT["email"], SALES["email"])),
        ({"support": 0, "sales": 1}, (MANAGER["email"], SALES["email"])),  # a tunnel with nobody past the threshold
    ])
    async def test_a_person_is_copied_when_a_chat_of_a_tunnel_they_see_has_waited(
            self, nobody_asked_for_the_alert_by_name, stalled, copied):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = [MANAGER, SUPPORT, SALES]
        before = cron.QUEUE_ALERT_HEALTH["people_copied"]
        email = AsyncMock(return_value=True)
        with patch.object(cron.db, "get_queue_stats", _stats(3, 200, stalled)), \
             patch("app.services.email.send_queue_alert_email", email):
            assert (await run_queue_stall_alert())["state"] == "alerted"
        assert email.await_args.kwargs == {"waiting": 3, "oldest_seconds": 200, "also_to": copied}
        assert cron.QUEUE_ALERT_HEALTH["people_copied"] - before == len(copied)

    @pytest.mark.asyncio
    async def test_the_recovery_goes_to_the_people_the_alert_went_to(self, nobody_asked_for_the_alert_by_name):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = [MANAGER, SUPPORT, SALES]
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"support": 1})):
                await run_queue_stall_alert()
            nobody_asked_for_the_alert_by_name.return_value = []           # switched off meanwhile: still told
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                assert await run_queue_stall_alert() == {"state": "recovered", "emailed": True}
        assert email.await_args.kwargs == {"waiting": 0, "oldest_seconds": 0, "recovered": True,
                                           "also_to": (MANAGER["email"], SUPPORT["email"])}
        assert _QUEUE_ALERT["told"] == (), "the next alert starts with nobody told"

    @pytest.mark.asyncio
    async def test_someone_told_at_the_first_e_mail_of_an_alert_hears_it_is_over_after_a_second_one(
            self, nobody_asked_for_the_alert_by_name):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = [SUPPORT, SALES]
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"support": 1})):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(3, 260, {"sales": 2})):   # it grew: a second e-mail
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                await run_queue_stall_alert()
        assert [k.kwargs.get("also_to") for k in email.await_args_list] == [
            (SUPPORT["email"],), (SALES["email"],), (SUPPORT["email"], SALES["email"])]

    @pytest.mark.asyncio
    async def test_people_who_could_not_be_read_do_not_hold_the_alert_back_and_are_counted(
            self, nobody_asked_for_the_alert_by_name):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = None            # the read failed, or 060 is not applied
        before = dict(cron.QUEUE_ALERT_HEALTH)
        email = AsyncMock(return_value=True)
        with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"support": 2})), \
             patch("app.services.email.send_queue_alert_email", email):
            assert (await run_queue_stall_alert())["state"] == "alerted"
        assert email.await_args.kwargs == {"waiting": 2, "oldest_seconds": 200}
        delta = {k: cron.QUEUE_ALERT_HEALTH[k] - before[k] for k in before}
        assert delta["recipients_unread"] == 1 and delta["alerts_sent"] == 1 and delta["people_copied"] == 0

    @pytest.mark.asyncio
    async def test_an_alert_that_did_not_go_copied_nobody(self, nobody_asked_for_the_alert_by_name):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = [MANAGER]
        before = cron.QUEUE_ALERT_HEALTH["people_copied"]
        with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})), \
             patch("app.services.email.send_queue_alert_email", AsyncMock(return_value=False)):
            assert (await run_queue_stall_alert())["state"] == "email_failed"
        assert cron.QUEUE_ALERT_HEALTH["people_copied"] == before and _QUEUE_ALERT["told"] == ()

    def test_the_alert_s_threshold_and_the_tunnel_count_s_are_one_number(self):
        from app.db import supabase as sb

        assert cron.QUEUE_ALERT_AFTER_SECONDS == sb.QUEUE_STALLED_AFTER_SECONDS == 120


class TestTheCopiedAddresses:
    @pytest.mark.asyncio
    async def test_the_people_are_the_cc_of_the_e_mail_to_super(self):
        from app.services import email as mail

        send = AsyncMock(return_value=True)
        with patch.object(mail, "_send_super_inbox_email", send), \
             patch.object(mail.settings, "super_alert_email", "super@example.org"):
            await mail.send_queue_alert_email(waiting=1, oldest_seconds=130,
                                              also_to=("a@example.org", " b@example.org ", "A@example.org",
                                                       "SUPER@example.org", "", "not an address"))
            assert send.await_args.kwargs["cc"] == "a@example.org, b@example.org"
            await mail.send_queue_alert_email(waiting=1, oldest_seconds=130)
            assert send.await_args.kwargs["cc"] is None
            await mail.send_queue_alert_email(recovered=True, also_to=("a@example.org",))
            assert send.await_args.kwargs["cc"] == "a@example.org"

    def test_no_more_than_twenty_people_are_copied(self):
        from app.services import email as mail

        cc = mail._copied(tuple(f"p{i}@example.org" for i in range(30)))
        assert cc.count("@") == 20 and cc.startswith("p0@example.org, p1@") and cc.endswith("p19@example.org")
        assert mail.QUEUE_ALERT_COPIES_MAX == 20

    def test_the_addresses_as_the_sender_sees_them_are_not_cut_to_one_e_mail(self):
        from app.services import email as mail

        with patch.object(mail.settings, "super_alert_email", "super@example.org"):
            assert mail.copied_addresses((" a@example.org ", "A@example.org", "Super@Example.org", "", None, "x",
                                          "b@example.org")) == ["a@example.org", "b@example.org"]
            assert len(mail.copied_addresses(tuple(f"p{i}@example.org" for i in range(30)))) == 30
            assert mail.copied_addresses(()) == [] and mail.copied_addresses(None) == []

    @pytest.mark.asyncio
    async def test_an_e_mail_for_the_people_alone_is_not_written_to_super(self):
        from app.services import email as mail

        send = AsyncMock(return_value=True)
        with patch.object(mail, "_send_super_inbox_email", send), \
             patch.object(mail.settings, "super_alert_email", "super@example.org"):
            assert await mail.send_queue_alert_email(recovered=True, super_too=False,
                                                     also_to=("a@example.org", "b@example.org", "c@example.org"))
            assert send.await_args.kwargs["to_override"] == "a@example.org"
            assert send.await_args.kwargs["cc"] == "b@example.org, c@example.org"
            await mail.send_queue_alert_email(waiting=1, oldest_seconds=130, super_too=False,
                                              also_to=("a@example.org",))
            assert send.await_args.kwargs["to_override"] == "a@example.org" and send.await_args.kwargs["cc"] is None
            sent = send.await_count
            # Nobody to write to (super@ is not a person of the list): nothing is sent, and it says so.
            assert await mail.send_queue_alert_email(super_too=False, also_to=("super@example.org", "")) is False
            assert await mail.send_queue_alert_email(super_too=False) is False
            assert send.await_count == sent
            # The e-mail super@ gets keeps its shape: no override, the people in Cc.
            await mail.send_queue_alert_email(waiting=1, oldest_seconds=130, also_to=("a@example.org",))
            assert "to_override" not in send.await_args.kwargs and send.await_args.kwargs["cc"] == "a@example.org"


def _many(n, scope="all"):
    return [{"email": f"p{i}@example.org", "tunnel_scope": scope} for i in range(n)]


class TestMorePeopleThanOneEmailTakes:
    @pytest.mark.asyncio
    async def test_the_21st_person_gets_an_e_mail_of_their_own_and_is_counted_once(
            self, nobody_asked_for_the_alert_by_name):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = _many(45)
        before = dict(cron.QUEUE_ALERT_HEALTH)
        email = AsyncMock(return_value=True)
        with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})), \
             patch("app.services.email.send_queue_alert_email", email):
            assert (await run_queue_stall_alert())["state"] == "alerted"
        calls = [k.kwargs for k in email.await_args_list]
        everyone = tuple(p["email"] for p in _many(45))
        assert calls == [
            {"waiting": 2, "oldest_seconds": 200, "also_to": everyone[:20]},
            {"waiting": 2, "oldest_seconds": 200, "also_to": everyone[20:40], "super_too": False},
            {"waiting": 2, "oldest_seconds": 200, "also_to": everyone[40:], "super_too": False}]
        delta = {k: cron.QUEUE_ALERT_HEALTH[k] - before[k] for k in before}
        assert delta["people_copied"] == 45 and delta["people_missed"] == 0 and delta["alerts_sent"] == 1
        assert _QUEUE_ALERT["told"] == everyone

    @pytest.mark.asyncio
    async def test_exactly_one_e_mail_s_worth_of_people_is_one_e_mail(self, nobody_asked_for_the_alert_by_name):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = _many(20)
        email = AsyncMock(return_value=True)
        with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})), \
             patch("app.services.email.send_queue_alert_email", email):
            await run_queue_stall_alert()
        assert email.await_count == 1 and len(email.await_args.kwargs["also_to"]) == 20

    @pytest.mark.asyncio
    async def test_the_count_is_of_addresses_the_e_mail_carried_not_of_rows_read(
            self, nobody_asked_for_the_alert_by_name):
        """A person twice on the list (another case), super@ itself and something that is no address are not
        people copied: neither counted, nor owed a recovery."""
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = [
            MANAGER, {"email": MANAGER["email"].upper(), "tunnel_scope": "all"},
            {"email": "Super@Example.org", "tunnel_scope": "all"}, {"email": "no address", "tunnel_scope": "all"}]
        before = cron.QUEUE_ALERT_HEALTH["people_copied"]
        email = AsyncMock(return_value=True)
        from app.services import email as mail
        with patch.object(mail.settings, "super_alert_email", "super@example.org"), \
             patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})), \
             patch("app.services.email.send_queue_alert_email", email):
            await run_queue_stall_alert()
        assert email.await_args.kwargs["also_to"] == (MANAGER["email"],)
        assert cron.QUEUE_ALERT_HEALTH["people_copied"] - before == 1 and _QUEUE_ALERT["told"] == (MANAGER["email"],)

    @pytest.mark.asyncio
    async def test_a_person_told_twice_under_two_spellings_hears_one_recovery(
            self, nobody_asked_for_the_alert_by_name):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = [MANAGER]
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
                await run_queue_stall_alert()
            nobody_asked_for_the_alert_by_name.return_value = [{**MANAGER, "email": MANAGER["email"].upper()}]
            with patch.object(cron.db, "get_queue_stats", _stats(2, 260, {"sales": 2})):     # it grew
                await run_queue_stall_alert()
        assert _QUEUE_ALERT["told"] == (MANAGER["email"],)

    @pytest.mark.asyncio
    async def test_people_whose_alert_did_not_go_are_counted_missed_and_are_owed_no_recovery(
            self, nobody_asked_for_the_alert_by_name):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = _many(25)
        before = dict(cron.QUEUE_ALERT_HEALTH)
        everyone = tuple(p["email"] for p in _many(25))
        email = AsyncMock(side_effect=[True, False])                       # super@'s went, the second did not
        with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})), \
             patch("app.services.email.send_queue_alert_email", email):
            assert (await run_queue_stall_alert())["state"] == "alerted", "super@ was told: it is an alert"
        delta = {k: cron.QUEUE_ALERT_HEALTH[k] - before[k] for k in before}
        assert delta["people_copied"] == 20 and delta["people_missed"] == 5 and delta["alerts_failed"] == 0
        assert _QUEUE_ALERT["told"] == everyone[:20]

        # super@'s own e-mail did not go: nobody was written to, all 25 are missed, and the next minute tries again.
        _reset()
        before = dict(cron.QUEUE_ALERT_HEALTH)
        email = AsyncMock(return_value=False)
        with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})), \
             patch("app.services.email.send_queue_alert_email", email):
            assert (await run_queue_stall_alert())["state"] == "email_failed"
        delta = {k: cron.QUEUE_ALERT_HEALTH[k] - before[k] for k in before}
        assert delta["people_missed"] == 25 and delta["people_copied"] == 0 and delta["alerts_failed"] == 1
        assert email.await_count == 1 and _QUEUE_ALERT["told"] == ()

        _reset()
        email = AsyncMock(side_effect=[True, RuntimeError("smtp")])       # a raise is a miss too, not a lost alert
        with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})), \
             patch("app.services.email.send_queue_alert_email", email):
            assert (await run_queue_stall_alert())["state"] == "alerted"
        assert _QUEUE_ALERT["told"] == everyone[:20]

    @pytest.mark.asyncio
    async def test_a_recovery_reaches_everybody_told_and_those_it_missed_are_written_again_alone(
            self, nobody_asked_for_the_alert_by_name):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = _many(25)
        everyone = tuple(p["email"] for p in _many(25))
        before = dict(cron.QUEUE_ALERT_HEALTH)
        #                  alert: 2 e-mails   recovery: super@'s went, the 5's did not   again: the 5 alone
        email = AsyncMock(side_effect=[True, True, True, False, True])
        over = {"waiting": 0, "oldest_seconds": 0, "recovered": True}
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                first = await run_queue_stall_alert()
                assert _QUEUE_ALERT["active"] and _QUEUE_ALERT["told"] == everyone[20:]
                second = await run_queue_stall_alert()
                after = await run_queue_stall_alert()
        assert first == {"state": "recovered", "emailed": True, "people_left": 5}
        assert second == {"state": "recovered", "emailed": True} and after["state"] == "ok"
        assert [k.kwargs for k in email.await_args_list[2:]] == [
            {**over, "also_to": everyone[:20]},
            {**over, "also_to": everyone[20:], "super_too": False},
            {**over, "also_to": everyone[20:], "super_too": False}], "super@ hears it once"
        delta = {k: cron.QUEUE_ALERT_HEALTH[k] - before[k] for k in before}
        assert delta["recoveries_sent"] == 1 and delta["recoveries_failed"] == 0 and delta["people_missed"] == 5
        assert _QUEUE_ALERT["told"] == () and _QUEUE_ALERT["recovery_tries"] == 0 and not _QUEUE_ALERT["active"]

    @pytest.mark.asyncio
    async def test_people_who_cannot_be_written_to_are_not_tried_for_ever(
            self, nobody_asked_for_the_alert_by_name, caplog):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = _many(21)
        email = AsyncMock(side_effect=[True, True] + [True] + [False] * 20)
        states = []
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)), \
                 caplog.at_level("ERROR", logger="app.api.cron"):
                for _ in range(8):
                    states.append(await run_queue_stall_alert())
        assert cron.QUEUE_RECOVERY_TRIES == 5
        assert [s.get("people_left") for s in states[:5]] == [1, 1, 1, 1, None]
        assert [s["state"] for s in states[5:]] == ["ok"] * 3
        assert email.await_count == 2 + 1 + 5, "super@'s recovery once, the one person five times, then no more"
        assert any("never heard the queue recovered" in r.getMessage() for r in caplog.records)
        assert not _QUEUE_ALERT["active"] and _QUEUE_ALERT["told"] == ()

    @pytest.mark.asyncio
    async def test_a_stall_that_comes_back_while_people_are_still_owed_a_recovery_starts_a_whole_one(
            self, nobody_asked_for_the_alert_by_name):
        _reset()
        nobody_asked_for_the_alert_by_name.return_value = _many(21)
        everyone = tuple(p["email"] for p in _many(21))
        email = AsyncMock(side_effect=[True, True, True, False] + [True] * 10)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                assert (await run_queue_stall_alert())["people_left"] == 1
            nobody_asked_for_the_alert_by_name.return_value = []           # nobody asks any more: p20 is still owed
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
            assert _QUEUE_ALERT["recovery_tries"] == 0 and _QUEUE_ALERT["told"] == everyone[20:]
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                assert await run_queue_stall_alert() == {"state": "recovered", "emailed": True}
        assert email.await_args.kwargs == {"waiting": 0, "oldest_seconds": 0, "recovered": True,
                                           "also_to": everyone[20:]}, "to super@ too: this recovery is a new one"


class FakeQuery:
    """A PostgREST chain that remembers what it was asked and answers from `answer(asked)`."""

    def __init__(self, table, log, answer):
        self.asked = {"table": table}
        self._log, self._answer = log, answer

    @property
    def not_(self):
        self.asked["negated"] = self.asked.get("negated", 0) + 1
        self._negate_next = True
        return self

    def __getattr__(self, name):
        def call(*a, **kw):
            self.asked.setdefault(name, []).append(a)
            if self.__dict__.pop("_negate_next", False):
                self.asked.setdefault("negated_filters", []).append((name, *a))
            return self
        return call

    def execute(self):
        self._log.append(self.asked)

        class Res:
            data = self._answer(self.asked)
        return Res()


class FakeDb:
    def __init__(self, answer):
        self.log, self._answer = [], answer

    def table(self, name):
        return FakeQuery(name, self.log, self._answer)


async def _inline(fn, *a, **kw):
    return fn()


class TestEverybodyWhoAskedIsRead:
    @pytest.mark.asyncio
    async def test_the_people_are_read_page_after_page_until_a_short_one(self, monkeypatch):
        from app.db import supabase as sb

        page = sb.QUEUE_ALERT_PEOPLE_PAGE
        people = [{"id": f"u{i:04d}", "email": f"s{i}@example.org", "tunnel_scope": "sales"}
                  for i in range(page * 2)] + [
            {"id": "u9999", "email": "support.lead@example.org", "tunnel_scope": "support"}]

        def answer(asked):
            (_, after), = asked.get("gt", [("id", "")])
            return [p for p in people if p["id"] > after][:asked["limit"][0][0]]

        fake = FakeDb(answer)
        monkeypatch.setattr(sb, "get_client", lambda: fake)
        monkeypatch.setattr(sb, "_run_sync", _inline)
        got = await READ_THE_PEOPLE()
        assert len(got) == page * 2 + 1, "the one support person, read last"
        assert got[-1] == {"email": "support.lead@example.org", "tunnel_scope": "support"}, "and no id in the answer"
        assert [q.get("gt") for q in fake.log] == [None, [("id", f"u{page - 1:04d}")], [("id", f"u{2 * page - 1:04d}")]]
        assert all(q["order"] == [("id",)] and q["eq"] == [("queue_alerts", True), ("is_active", True)]
                   and q["limit"] == [(page,)] and q["select"] == [("id, email, tunnel_scope",)] for q in fake.log)

    @pytest.mark.asyncio
    async def test_a_person_switched_off_between_two_pages_does_not_push_the_next_one_out(self, monkeypatch):
        """With pages cut at an offset, switching off one of the first 200 moved the 201st to offset 199 and the
        second page, starting at 200, never read them."""
        from app.db import supabase as sb

        page = sb.QUEUE_ALERT_PEOPLE_PAGE
        people = [{"id": f"u{i:04d}", "email": f"p{i}@example.org", "tunnel_scope": "all"} for i in range(page + 1)]

        def answer(asked):
            (_, after), = asked.get("gt", [("id", "")])
            out = [p for p in people if p["id"] > after][:asked["limit"][0][0]]
            if "gt" not in asked:
                people.pop(0)                                              # switched off after the first page
            return out

        fake = FakeDb(answer)
        monkeypatch.setattr(sb, "get_client", lambda: fake)
        monkeypatch.setattr(sb, "_run_sync", _inline)
        got = await READ_THE_PEOPLE()
        assert got[-1]["email"] == f"p{page}@example.org" and len(got) == page + 1

    @pytest.mark.asyncio
    async def test_a_short_first_page_is_one_read(self, monkeypatch):
        from app.db import supabase as sb

        fake = FakeDb(lambda asked: [{"email": "a@example.org", "tunnel_scope": "all"}])
        monkeypatch.setattr(sb, "get_client", lambda: fake)
        monkeypatch.setattr(sb, "_run_sync", _inline)
        assert await READ_THE_PEOPLE() == [{"email": "a@example.org", "tunnel_scope": "all"}] and len(fake.log) == 1

    @pytest.mark.asyncio
    async def test_there_is_no_ceiling_the_one_support_person_after_2000_sales_people_is_read(self, monkeypatch):
        from app.db import supabase as sb

        people = [{"id": f"u{i:05d}", "email": f"s{i}@example.org", "tunnel_scope": "sales"} for i in range(2000)] + [
            {"id": "u99999", "email": "support.lead@example.org", "tunnel_scope": "support"}]

        def answer(asked):
            (_, after), = asked.get("gt", [("id", "")])
            return [p for p in people if p["id"] > after][:asked["limit"][0][0]]

        fake = FakeDb(answer)
        monkeypatch.setattr(sb, "get_client", lambda: fake)
        monkeypatch.setattr(sb, "_run_sync", _inline)
        got = await READ_THE_PEOPLE()
        assert len(got) == 2001 and got[-1]["tunnel_scope"] == "support"
        assert not hasattr(sb, "QUEUE_ALERT_PEOPLE_MAX")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("last_id", ["u1", None])
    async def test_a_full_page_that_does_not_move_the_reading_on_ends_it_and_says_so(
            self, monkeypatch, caplog, last_id):
        """A database that answered the same full page for ever (or rows with no id) would otherwise never end."""
        from app.db import supabase as sb

        page = sb.QUEUE_ALERT_PEOPLE_PAGE
        fake = FakeDb(lambda asked: [{"id": last_id, "email": "a@example.org", "tunnel_scope": "all"}] * page)
        monkeypatch.setattr(sb, "get_client", lambda: fake)
        monkeypatch.setattr(sb, "_run_sync", _inline)
        with caplog.at_level("WARNING", logger="app.db.supabase"):
            got = await READ_THE_PEOPLE()
        assert len(fake.log) == (2 if last_id else 1) and len(got) == len(fake.log) * page
        assert any("did not move past the last id read" in r.getMessage() for r in caplog.records)


    @pytest.mark.asyncio
    async def test_a_later_page_of_rows_with_no_id_ends_the_reading_too(self, monkeypatch):
        from app.db import supabase as sb

        page = sb.QUEUE_ALERT_PEOPLE_PAGE

        def answer(asked):
            return [{"id": None if "gt" in asked else "u1", "email": "a@example.org", "tunnel_scope": "all"}] * page

        fake = FakeDb(answer)
        monkeypatch.setattr(sb, "get_client", lambda: fake)
        monkeypatch.setattr(sb, "_run_sync", _inline)
        assert len(await READ_THE_PEOPLE()) == 2 * page and len(fake.log) == 2


class TestStalledTunnelsPastTheSample:
    def _queue(self, monkeypatch, rows, beyond):
        """get_queue_stats over a fake database: `rows` is the queue read, `beyond(asked)` each tunnel's answer."""
        from app.db import supabase as sb

        def answer(asked):
            if asked["table"] == "agent_activity_log":
                return []
            if asked.get("select") == [("queued_at, tunnel",)]:
                return rows
            return beyond(asked)

        fake = FakeDb(answer)
        monkeypatch.setattr(sb, "get_client", lambda: fake)
        monkeypatch.setattr(sb, "_run_sync", _inline)
        monkeypatch.setattr(sb, "_queued_at_column_available", lambda: True)
        return sb, fake

    @staticmethod
    def _rows(n, tunnel, seconds=600):
        from datetime import datetime, timedelta, timezone

        at = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        return [{"queued_at": at, "tunnel": tunnel}] * n

    @pytest.mark.asyncio
    async def test_a_full_sample_of_one_tunnel_asks_for_the_other(self, monkeypatch):
        sb, fake = self._queue(monkeypatch, self._rows(200, "sales"), lambda asked: [{"id": "c1"}])
        out = await sb.get_queue_stats()
        assert out["waiting_now"] == 200 and out["stalled_by_tunnel"] == {"sales": 200, "support": 1}
        asked = [q for q in fake.log if q.get("select") == [("id",)]]
        assert len(asked) == 1 and asked[0]["eq"] == [("tunnel", "support")] and asked[0]["limit"] == [(1,)]
        (column, cutoff), = asked[0]["lte"]
        from datetime import datetime, timezone
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(cutoff)).total_seconds()
        assert column == "queued_at" and 119 <= age <= 125, "only a chat past the alert's threshold"
        assert asked[0]["is_"] == [("queued_at", "null"), ("assigned_agent_id", "null")] and "in_" in asked[0]

    @pytest.mark.asyncio
    async def test_the_sales_tunnel_is_asked_for_with_the_chats_that_have_no_tunnel(self, monkeypatch):
        sb, fake = self._queue(monkeypatch, self._rows(200, "support"), lambda asked: [])
        out = await sb.get_queue_stats()
        assert out["stalled_by_tunnel"] == {"support": 200}, "asked, and no sales chat has waited"
        asked = [q for q in fake.log if q.get("select") == [("id",)]]
        assert len(asked) == 1 and asked[0]["or_"] == [("tunnel.is.null,tunnel.eq.sales",)] and "eq" not in asked[0]

    @pytest.mark.asyncio
    async def test_a_sample_that_is_not_full_is_the_whole_queue_and_nothing_more_is_asked(self, monkeypatch):
        sb, fake = self._queue(monkeypatch, self._rows(199, "sales"), lambda asked: [{"id": "c1"}])
        out = await sb.get_queue_stats()
        assert out["stalled_by_tunnel"] == {"sales": 199}
        assert not [q for q in fake.log if q.get("select") == [("id",)]]

    @pytest.mark.asyncio
    async def test_a_full_sample_with_both_tunnels_stalled_asks_nothing(self, monkeypatch):
        rows = self._rows(150, "sales") + self._rows(50, "support")
        sb, fake = self._queue(monkeypatch, rows, lambda asked: [{"id": "c1"}])
        assert (await sb.get_queue_stats())["stalled_by_tunnel"] == {"sales": 150, "support": 50}
        assert not [q for q in fake.log if q.get("select") == [("id",)]]

    @pytest.mark.asyncio
    async def test_a_full_sample_of_young_chats_asks_for_both_tunnels(self, monkeypatch):
        sb, fake = self._queue(monkeypatch, self._rows(200, "sales", seconds=30), lambda asked: [])
        assert (await sb.get_queue_stats())["stalled_by_tunnel"] == {}
        assert len([q for q in fake.log if q.get("select") == [("id",)]]) == 2

    @pytest.mark.asyncio
    async def test_a_tunnel_that_could_not_be_asked_is_taken_as_stalled_and_logged(self, monkeypatch, caplog):
        def down(asked):
            raise ConnectionError("no route")

        sb, _ = self._queue(monkeypatch, self._rows(200, "sales"), down)
        with caplog.at_level("WARNING", logger="app.db.supabase"):
            out = await sb.get_queue_stats()
        assert out["stalled_by_tunnel"] == {"sales": 200, "support": 1} and out["waiting_now"] == 200
        assert any("support tunnel could not be asked" in r.getMessage() for r in caplog.records)

    def test_both_ages_are_read_off_one_clock(self):
        import inspect

        from app.db import supabase as sb

        src = inspect.getsource(sb.get_queue_stats)
        assert src.count("datetime.now(timezone.utc)") == 1 and "_stalled_by_tunnel(rows, now)" in src


class TestStalledByTunnel:
    def test_only_the_chats_past_the_threshold_are_counted_each_in_its_tunnel(self):
        from datetime import datetime, timedelta, timezone

        from app.db import supabase as sb

        now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)

        def at(seconds):
            return (now - timedelta(seconds=seconds)).isoformat()

        rows = [{"queued_at": at(500), "tunnel": "support"}, {"queued_at": at(120), "tunnel": "support"},
                {"queued_at": at(119), "tunnel": "support"}, {"queued_at": at(300), "tunnel": "sales"},
                {"queued_at": at(300), "tunnel": None}, {"queued_at": at(300)},
                {"queued_at": at(300).replace("+00:00", "Z"), "tunnel": "sales"},
                {"queued_at": "yesterday", "tunnel": "support"}, {"queued_at": None, "tunnel": "support"},
                {"queued_at": at(30), "tunnel": "sales"}]
        assert sb._stalled_by_tunnel(rows, now) == {"support": 2, "sales": 4}
        assert sb._stalled_by_tunnel([], now) == {}

    def test_the_queue_read_asks_for_the_tunnel(self):
        import inspect

        from app.db import supabase as sb

        src = inspect.getsource(sb.get_queue_stats)
        assert '.select("queued_at, tunnel")' in src and "_stalled_by_tunnel(rows" in src
        assert ".limit(QUEUE_SAMPLE_ROWS)" in src and sb.QUEUE_SAMPLE_ROWS == 200


class TestTheSwitchInUsersAndAccess:
    def _user(self, role):
        return {"id": "actor", "email": "owner@example.org", "role": role}

    async def _patch(self, monkeypatch, body, existing, role="owner"):
        from app.api import users
        from app.models.admin import UserUpdate

        update = AsyncMock(return_value={**existing, **body})
        audit = AsyncMock()
        monkeypatch.setattr(users.db, "get_user_by_id", AsyncMock(return_value=existing))
        monkeypatch.setattr(users.db, "update_user", update)
        monkeypatch.setattr(users.db, "log_audit", audit)
        monkeypatch.setattr(users.db, "log_user_access_audit", AsyncMock(), raising=False)
        result = await users.update_user("target", UserUpdate(**body), request=None, user=self._user(role))
        return result, update, audit

    @pytest.mark.asyncio
    async def test_an_owner_switches_it_on_and_it_is_written_and_audited(self, monkeypatch):
        existing = {"id": "target", "role": "supervisor", "tunnel_scope": "all", "queue_alerts": False}
        _result, update, audit = await self._patch(monkeypatch, {"queue_alerts": True}, existing)
        update.assert_awaited_once_with("target", {"queue_alerts": True})
        assert audit.await_args.kwargs["action"] == "queue_alerts_toggle"
        assert audit.await_args.kwargs["details"] == {"from": False, "to": True}

    @pytest.mark.asyncio
    async def test_setting_it_to_what_it_is_leaves_no_audit_row(self, monkeypatch):
        existing = {"id": "target", "role": "supervisor", "tunnel_scope": "all", "queue_alerts": True}
        _result, update, audit = await self._patch(monkeypatch, {"queue_alerts": True}, existing)
        update.assert_awaited_once()
        assert not any(c.kwargs.get("action") == "queue_alerts_toggle" for c in audit.await_args_list)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["supervisor", "sales", "support", "qa", "project_manager"])
    async def test_nobody_but_owner_admin_and_dev_switches_it(self, monkeypatch, role):
        from fastapi import HTTPException

        existing = {"id": "target", "role": "support", "tunnel_scope": "support", "queue_alerts": False}
        with pytest.raises(HTTPException) as refused:
            await self._patch(monkeypatch, {"queue_alerts": True}, existing, role=role)
        assert refused.value.status_code == 403

    @pytest.mark.asyncio
    async def test_before_migration_060_the_switch_says_so_instead_of_user_not_found(self, monkeypatch):
        from fastapi import HTTPException

        existing = {"id": "target", "role": "supervisor", "tunnel_scope": "all"}      # no such column yet
        with pytest.raises(HTTPException) as refused:
            await self._patch(monkeypatch, {"queue_alerts": True}, existing)
        assert refused.value.status_code == 409 and "060" in refused.value.detail

    @pytest.mark.asyncio
    async def test_before_migration_060_every_other_change_still_goes(self, monkeypatch):
        existing = {"id": "target", "role": "support", "tunnel_scope": "support", "name": "A"}
        _result, update, _audit = await self._patch(monkeypatch, {"name": "B"}, existing)
        update.assert_awaited_once_with("target", {"name": "B"})


class TestTheListTellsThePanelWhoHasItOn:
    async def _list(self, monkeypatch, flags, role="owner"):
        from app.api import users

        rows = [{"id": "u1", "role": "supervisor"}, {"id": "u2", "role": "support"}]
        monkeypatch.setattr(users.db, "get_users", AsyncMock(return_value=([dict(r) for r in rows], 2)))
        monkeypatch.setattr(users.db, "get_sign_in_facts", AsyncMock(return_value={}))
        monkeypatch.setattr(users.db, "get_team_ids_for_pm", AsyncMock(return_value=[]), raising=False)
        monkeypatch.setattr(users.db, "get_team_ids_for_supervisor", AsyncMock(return_value=[]), raising=False)
        read = AsyncMock(return_value=flags)
        monkeypatch.setattr(users.db, "get_queue_alert_flags", read)
        out = await users.list_users(role=None, search=None, limit=100, offset=0, user={"id": "actor", "role": role})
        return out["data"], read

    @pytest.mark.asyncio
    async def test_each_person_s_switch_is_in_the_list_an_owner_reads(self, monkeypatch):
        data, read = await self._list(monkeypatch, {"u1": True})
        assert [r["queue_alerts"] for r in data] == [True, False]
        read.assert_awaited_once_with(["u1", "u2"])

    @pytest.mark.asyncio
    async def test_when_it_cannot_be_told_the_rows_carry_no_switch_at_all(self, monkeypatch):
        data, _read = await self._list(monkeypatch, None)
        assert all("queue_alerts" not in r for r in data), "no switch beats one that reads off for everybody"


@pytest.mark.asyncio
async def test_the_flags_read_tells_a_missing_column_from_a_failed_read(monkeypatch, caplog):
    from app.db import supabase as sb

    assert await sb.get_queue_alert_flags([]) == {} and await sb.get_queue_alert_flags([None, ""]) == {}

    class NoSuchColumn(Exception):
        code = "42703"

    async def missing(*a, **kw):
        raise NoSuchColumn("column users.queue_alerts does not exist")

    async def down(*a, **kw):
        raise ConnectionError("no route")

    monkeypatch.setattr(sb, "get_client", lambda: None)
    for boom, level in ((missing, "INFO"), (down, "WARNING")):
        monkeypatch.setattr(sb, "_run_sync", boom)
        caplog.clear()
        with caplog.at_level("INFO", logger="app.db.supabase"):
            assert await sb.get_queue_alert_flags(["u1"]) is None
        assert [r.levelname for r in caplog.records] == [level]
    # The people of the alert, before 060: nobody can have asked, which is not a failed read (INFO, and []).
    for boom, level, answer in ((missing, "INFO", []), (down, "WARNING", None)):
        monkeypatch.setattr(sb, "_run_sync", boom)
        caplog.clear()
        with caplog.at_level("INFO", logger="app.db.supabase"):
            assert await READ_THE_PEOPLE() == answer
        assert [r.levelname for r in caplog.records] == [level]

    class AnotherColumn(Exception):
        code = "42703"

    async def other(*a, **kw):
        raise AnotherColumn("column users.is_active does not exist")

    monkeypatch.setattr(sb, "_run_sync", other)
    assert await READ_THE_PEOPLE() is None, "a column that should be there and is not is a failed read"

    async def timed_out(*a, **kw):
        raise TimeoutError("select ... where queue_alerts = true: timed out")

    monkeypatch.setattr(sb, "_run_sync", timed_out)
    assert await READ_THE_PEOPLE() is None, "a failure that only names the column is a failed read too"

    class Rows:
        data = [{"email": "a@example.org", "tunnel_scope": "all"}, {"email": " ", "tunnel_scope": "sales"},
                {"email": None, "tunnel_scope": "sales"}]

    async def rows(*a, **kw):
        return Rows()

    monkeypatch.setattr(sb, "_run_sync", rows)
    assert await READ_THE_PEOPLE() == [{"email": "a@example.org", "tunnel_scope": "all"}]


def test_migration_060_adds_the_column_off_for_everybody():
    from pathlib import Path

    sql = (Path(__file__).resolve().parent.parent / "migrations" / "060_users_queue_alerts.sql").read_text()
    assert "ADD COLUMN IF NOT EXISTS queue_alerts boolean NOT NULL DEFAULT false" in sql
    assert "APPLIED: da" in sql and "lock_timeout" in sql and sql.count("BEGIN;") == sql.count("COMMIT;") == 1



# ══════════════════════════════════════════════════════════════
# Nobody online: said once, and again when an agent is
# ══════════════════════════════════════════════════════════════

class TestNobodyOnline:
    """21 Dec 2026: a Messenger chat asked for a person at 07:42 UTC, hours before anyone's shift. The alert went
    every 15 minutes until the afternoon: twenty e-mails about a chat nobody could take."""

    @staticmethod
    def _online(monkeypatch, n):
        count = AsyncMock(return_value=n)
        monkeypatch.setattr(cron.db, "count_online_operators", count)
        return count

    @staticmethod
    def _later(minutes):
        from datetime import timedelta
        _QUEUE_ALERT["last_sent_at"] -= timedelta(minutes=minutes)

    @pytest.mark.asyncio
    async def test_with_nobody_online_the_alert_is_said_once_and_says_so(self, monkeypatch):
        _reset()
        count = self._online(monkeypatch, 0)
        before = dict(cron.QUEUE_ALERT_HEALTH)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"support": 1})):
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert email.await_args.kwargs == {"waiting": 1, "oldest_seconds": 200, "nobody_online": True}
            assert count.await_args.args[0] == ["support"], "the operators of the tunnel that stalled"
            # The cooldown is over three times, and the queue grows: still held, counted each minute.
            for waiting in (1, 1, 3):
                self._later(16)
                with patch.object(cron.db, "get_queue_stats", _stats(waiting, 200 + 960, {"support": waiting})):
                    assert await run_queue_stall_alert() == {"state": "suppressed", "waiting": waiting,
                                                             "nobody_online": True}
        assert email.await_count == 1
        delta = {k: cron.QUEUE_ALERT_HEALTH[k] - before[k] for k in before}
        assert delta["offline_held"] == 3 and delta["alerts_sent"] == 1

    @pytest.mark.asyncio
    async def test_the_minute_an_agent_is_online_it_is_said_again_inside_the_cooldown(self, monkeypatch):
        _reset()
        self._online(monkeypatch, 0)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            await run_queue_stall_alert()
            assert (await run_queue_stall_alert())["nobody_online"] is True
            self._online(monkeypatch, 2)
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert email.await_args.kwargs == {"waiting": 1, "oldest_seconds": 200}, "someone is online: not said"
            # From here the usual rule: nothing more inside the cooldown.
            assert await run_queue_stall_alert() == {"state": "suppressed", "waiting": 1}
        assert email.await_count == 2 and _QUEUE_ALERT["told_offline"] == ()

    @pytest.mark.asyncio
    async def test_a_recovery_only_super_heard_ends_the_hold_too(self, monkeypatch):
        """Said with nobody online, recovered (super@ told, one person's e-mail lost), stalled again with nobody
        online: for super@ a new alert, said once. The hold of the alert that is over must not swallow it."""
        _reset()
        self._online(monkeypatch, 0)
        people = AsyncMock(return_value=_many(21))
        monkeypatch.setattr(cron.db, "get_queue_alert_recipients", people)
        #                  alert: 2 e-mails   recovery: super@'s went, the one's did not   the new alert: 2
        email = AsyncMock(side_effect=[True, True, True, False, True, True])
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
                assert _QUEUE_ALERT["told_offline"] == ("sales",)
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                assert (await run_queue_stall_alert())["people_left"] == 1
                assert _QUEUE_ALERT["told_offline"] == ()
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
                again = await run_queue_stall_alert()
                assert again["state"] == "alerted", "a new stall, told"
                assert email.await_args.kwargs.get("nobody_online") is True
                assert (await run_queue_stall_alert()).get("nobody_online") is True, "and from here said once"
        assert email.await_count == 6

    @pytest.mark.asyncio
    async def test_with_someone_online_it_repeats_every_cooldown_as_before(self, monkeypatch):
        """Rule 5, the branch not taken."""
        _reset()
        count = self._online(monkeypatch, 1)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            await run_queue_stall_alert()
            asked = count.await_count
            assert await run_queue_stall_alert() == {"state": "suppressed", "waiting": 1}
            assert count.await_count == asked, "inside the cooldown with nothing held, nobody is asked for"
            self._later(16)
            assert (await run_queue_stall_alert())["state"] == "alerted"
        assert email.await_count == 2
        assert all("nobody_online" not in k.kwargs for k in email.await_args_list)

    @pytest.mark.asyncio
    async def test_an_alert_said_with_someone_online_is_said_once_more_when_they_all_leave(self, monkeypatch):
        _reset()
        self._online(monkeypatch, 1)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            await run_queue_stall_alert()
            self._online(monkeypatch, 0)
            self._later(16)
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert email.await_args.kwargs.get("nobody_online") is True
            self._later(16)
            assert (await run_queue_stall_alert())["nobody_online"] is True
        assert email.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", [None, 1])
    async def test_who_is_online_not_read_is_not_nobody(self, monkeypatch, answer):
        """Rule 7: a read that failed never makes the alert quieter."""
        _reset()
        self._online(monkeypatch, answer)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            await run_queue_stall_alert()
            self._later(16)
            assert (await run_queue_stall_alert())["state"] == "alerted"
        assert email.await_count == 2 and "nobody_online" not in email.await_args.kwargs

    @pytest.mark.asyncio
    async def test_the_switch_off_brings_the_old_cadence_back(self, monkeypatch):
        _reset()
        monkeypatch.setenv("QUEUE_ALERT_OFFLINE_ONCE", "false")
        count = self._online(monkeypatch, 0)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            await run_queue_stall_alert()
            self._later(16)
            assert (await run_queue_stall_alert())["state"] == "alerted"
        assert email.await_count == 2 and count.await_count == 0

    @pytest.mark.asyncio
    async def test_the_recovery_ends_the_hold_and_never_says_nobody_is_online(self, monkeypatch):
        _reset()
        self._online(monkeypatch, 0)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
                await run_queue_stall_alert()
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                assert await run_queue_stall_alert() == {"state": "recovered", "emailed": True}
            assert email.await_args.kwargs == {"waiting": 0, "oldest_seconds": 0, "recovered": True}
            assert _QUEUE_ALERT["told_offline"] == ()
            # The next stall, still with nobody online, is a new alert: said once again.
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
        assert email.await_count == 3

    @pytest.mark.asyncio
    async def test_a_tunnel_that_stalls_during_the_hold_is_said_once_too(self, monkeypatch):
        """Sales was said with nobody online. Support stalls an hour later: its people were not on the sales
        e-mail, and the hold must not keep it from them."""
        _reset()
        count = self._online(monkeypatch, 0)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1, "support": 0})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
                assert _QUEUE_ALERT["told_offline"] == ("sales",)
                assert (await run_queue_stall_alert()).get("nobody_online") is True
            with patch.object(cron.db, "get_queue_stats", _stats(2, 300, {"sales": 1, "support": 1})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
                assert count.await_args.args[0] == ["sales", "support"]
                assert email.await_args.kwargs["nobody_online"] is True
                assert _QUEUE_ALERT["told_offline"] == ("sales", "support")
                assert (await run_queue_stall_alert()) == {"state": "suppressed", "waiting": 2,
                                                           "nobody_online": True}
            # Sales alone again: held, it was said.
            with patch.object(cron.db, "get_queue_stats", _stats(1, 400, {"sales": 1})):
                assert (await run_queue_stall_alert()).get("nobody_online") is True
        assert email.await_count == 2

    @pytest.mark.asyncio
    async def test_the_hold_starts_only_when_everybody_meant_got_the_alert(self, monkeypatch):
        """A person whose e-mail was lost: the alert goes on every cooldown as before (their next try), it is not
        held on the word of an e-mail they never got."""
        _reset()
        self._online(monkeypatch, 0)
        monkeypatch.setattr(cron.db, "get_queue_alert_recipients", AsyncMock(return_value=_many(21)))
        #                  super@ + 20: went   the 21st: lost   |  after the cooldown: both went
        email = AsyncMock(side_effect=[True, False, True, True])
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert _QUEUE_ALERT["told_offline"] == (), "not everybody heard: no hold"
            assert await run_queue_stall_alert() == {"state": "suppressed", "waiting": 1}, "the cooldown still holds"
            self._later(16)
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert _QUEUE_ALERT["told_offline"] == ("sales",), "now everybody did"
            self._later(16)
            assert (await run_queue_stall_alert()).get("nobody_online") is True
        assert email.await_count == 4

    @pytest.mark.asyncio
    @pytest.mark.parametrize("unknown", ["unread", "switched_off"])
    async def test_who_is_online_not_known_is_not_someone_coming_online(self, monkeypatch, unknown):
        """During a hold, a count that could not be read (or the switch turned off) sent the alert again at once,
        inside the cooldown, as if an agent had come."""
        _reset()
        self._online(monkeypatch, 0)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            assert (await run_queue_stall_alert())["state"] == "alerted"
            if unknown == "unread":
                self._online(monkeypatch, None)
            else:
                monkeypatch.setenv("QUEUE_ALERT_OFFLINE_ONCE", "false")
            assert await run_queue_stall_alert() == {"state": "suppressed", "waiting": 1}, "inside the cooldown"
            assert _QUEUE_ALERT["told_offline"] == ("sales",), "the hold waits for the minute it is known"
            assert email.await_count == 1
            # The cooldown over: said as before, with no word about who is online.
            self._later(16)
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert "nobody_online" not in email.await_args.kwargs
            if unknown == "unread":
                # Not known is not "someone came": the hold it had is kept, and known again that nobody is
                # online, the same queue is not said once more.
                assert _QUEUE_ALERT["told_offline"] == ("sales",)
                self._online(monkeypatch, 0)
                assert (await run_queue_stall_alert()).get("nobody_online") is True
            else:
                assert _QUEUE_ALERT["told_offline"] == (), "the switch off: no hold"
        assert email.await_count == 2

    @pytest.mark.asyncio
    async def test_a_person_the_unknown_presence_alert_did_not_reach_is_tried_again(self, monkeypatch):
        """Held, then the cooldown alert goes while who is online is not known and one person's e-mail is lost:
        kept, the hold would have ended that person's tries for as long as nobody was online."""
        _reset()
        self._online(monkeypatch, 0)
        monkeypatch.setattr(cron.db, "get_queue_alert_recipients", AsyncMock(return_value=_many(21)))
        #                  held alert: both went | cooldown, unknown: the 21st lost | next cooldown: both went
        email = AsyncMock(side_effect=[True, True, True, False, True, True])
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert _QUEUE_ALERT["told_offline"] == ("sales",)
            self._online(monkeypatch, None)
            self._later(16)
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert _QUEUE_ALERT["told_offline"] == (), "not everybody heard: no hold"
            self._online(monkeypatch, 0)
            assert await run_queue_stall_alert() == {"state": "suppressed", "waiting": 1}
            self._later(16)
            assert (await run_queue_stall_alert())["state"] == "alerted", "their next try"
            assert _QUEUE_ALERT["told_offline"] == ("sales",)
        assert email.await_count == 6

    @pytest.mark.asyncio
    async def test_an_alert_sent_while_who_is_online_is_not_known_starts_no_hold(self, monkeypatch):
        _reset()
        self._online(monkeypatch, None)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert _QUEUE_ALERT["told_offline"] == (), "nobody was said to be offline: nothing to hold"
            self._later(16)
            assert (await run_queue_stall_alert())["state"] == "alerted", "every cooldown, as before"
        assert email.await_count == 2

    @pytest.mark.asyncio
    async def test_a_tunnel_that_recovered_leaves_the_hold_and_is_said_again_when_it_stalls(self, monkeypatch):
        _reset()
        self._online(monkeypatch, 0)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 1, "support": 1})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
                assert _QUEUE_ALERT["told_offline"] == ("sales", "support")
            # Support recovers, sales still waits: held, and support is out of the hold.
            with patch.object(cron.db, "get_queue_stats", _stats(1, 300, {"sales": 1, "support": 0})):
                assert (await run_queue_stall_alert()).get("nobody_online") is True
                assert _QUEUE_ALERT["told_offline"] == ("sales",)
            # Support stalls again: a new stall, said once, then held again.
            with patch.object(cron.db, "get_queue_stats", _stats(2, 400, {"sales": 1, "support": 1})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
                assert (await run_queue_stall_alert()).get("nobody_online") is True
            # The one tunnel said recovers while another stalls for the first time: said, not lost with the hold.
            with patch.object(cron.db, "get_queue_stats", _stats(1, 500, {"sales": 0, "support": 1})):
                assert (await run_queue_stall_alert()).get("nobody_online") is True
            _QUEUE_ALERT["told_offline"] = ("sales",)
            with patch.object(cron.db, "get_queue_stats", _stats(1, 500, {"sales": 0, "support": 1})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
                assert _QUEUE_ALERT["told_offline"] == ("support",)
        assert email.await_count == 3

    @pytest.mark.asyncio
    async def test_the_alert_for_a_tunnel_that_took_the_held_one_s_place_is_tried_again_when_it_does_not_go(
            self, monkeypatch):
        """Sales (held) recovers and support stalls in the same minute, the count unchanged, inside the cooldown.
        Its alert does not go: the next minute tries again, it does not wait out the 15 minutes."""
        _reset()
        self._online(monkeypatch, 0)
        email = AsyncMock(side_effect=[True, False, True])
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 0, "support": 1})):
                assert (await run_queue_stall_alert())["state"] == "email_failed"
                assert (await run_queue_stall_alert())["state"] == "alerted"
                assert _QUEUE_ALERT["told_offline"] == ("support",)
                assert (await run_queue_stall_alert()).get("nobody_online") is True
        assert email.await_count == 3

    @pytest.mark.asyncio
    async def test_a_recovered_tunnel_leaves_the_hold_also_while_who_is_online_is_not_known(self, monkeypatch):
        _reset()
        self._online(monkeypatch, 0)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 1, "support": 1})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
            self._online(monkeypatch, None)
            with patch.object(cron.db, "get_queue_stats", _stats(1, 300, {"sales": 1, "support": 0})):
                assert await run_queue_stall_alert() == {"state": "suppressed", "waiting": 1}
                assert _QUEUE_ALERT["told_offline"] == ("sales",)
            # Known again, and support stalls again: a new stall, said.
            self._online(monkeypatch, 0)
            with patch.object(cron.db, "get_queue_stats", _stats(2, 400, {"sales": 1, "support": 1})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
            # The only held tunnel recovers as another stalls, who is online not known: the recovered tunnel's
            # name goes, and the alert owed to the new one is kept for the minute it is known who is online.
            _QUEUE_ALERT["told_offline"] = ("sales",)
            self._online(monkeypatch, None)
            with patch.object(cron.db, "get_queue_stats", _stats(2, 500, {"sales": 0, "support": 2})):
                assert await run_queue_stall_alert() == {"state": "suppressed", "waiting": 2}
                assert _QUEUE_ALERT["told_offline"] == () and _QUEUE_ALERT["offline_pending"] is True
                self._online(monkeypatch, 0)
                assert (await run_queue_stall_alert())["state"] == "alerted"
                assert _QUEUE_ALERT["told_offline"] == ("support",) and _QUEUE_ALERT["offline_pending"] is False
        assert email.await_count == 3

    @pytest.mark.asyncio
    async def test_a_recovered_tunnel_s_name_is_not_left_to_hold_its_next_stall(self, monkeypatch):
        """Sales held. Sales recovers as support stalls, who is online not known, nothing sent. Then support
        recovers and sales stalls again, nobody online: a new stall, said. The name left behind held it."""
        _reset()
        self._online(monkeypatch, 0)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
            self._online(monkeypatch, None)
            with patch.object(cron.db, "get_queue_stats", _stats(1, 300, {"sales": 0, "support": 1})):
                assert await run_queue_stall_alert() == {"state": "suppressed", "waiting": 1}
            self._online(monkeypatch, 0)
            with patch.object(cron.db, "get_queue_stats", _stats(1, 400, {"sales": 1, "support": 0})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
                assert (await run_queue_stall_alert()).get("nobody_online") is True
        assert email.await_count == 2

    @pytest.mark.asyncio
    async def test_an_alert_owed_to_a_tunnel_that_then_recovers_is_not_sent_for_the_one_already_said(
            self, monkeypatch):
        _reset()
        self._online(monkeypatch, 0)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
            self._online(monkeypatch, None)
            with patch.object(cron.db, "get_queue_stats", _stats(2, 300, {"sales": 1, "support": 1})):
                assert await run_queue_stall_alert() == {"state": "suppressed", "waiting": 2}
                assert _QUEUE_ALERT["offline_pending"] is True
            self._online(monkeypatch, 0)
            with patch.object(cron.db, "get_queue_stats", _stats(1, 400, {"sales": 1, "support": 0})):
                assert (await run_queue_stall_alert()).get("nobody_online") is True, "sales was said: held"
                assert _QUEUE_ALERT["offline_pending"] is False
        assert email.await_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("people, lost", [(0, False), (21, True)])
    async def test_a_recovery_ends_the_alert_that_was_owed_too(self, monkeypatch, people, lost):
        """Whole, or heard by super@ alone: nothing of the alert that is over is left for the next one."""
        _reset()
        self._online(monkeypatch, 0)
        monkeypatch.setattr(cron.db, "get_queue_alert_recipients", AsyncMock(return_value=_many(people)))
        email = AsyncMock(side_effect=[True] * (2 if people else 1) + ([True, False] if lost else [True]))
        with patch("app.services.email.send_queue_alert_email", email):
            with patch.object(cron.db, "get_queue_stats", _stats(2, 200, {"sales": 2})):
                assert (await run_queue_stall_alert())["state"] == "alerted"
            self._online(monkeypatch, None)
            with patch.object(cron.db, "get_queue_stats", _stats(2, 300, {"sales": 1, "support": 1})):
                await run_queue_stall_alert()
                assert _QUEUE_ALERT["offline_pending"] is True
            with patch.object(cron.db, "get_queue_stats", _stats(0, 0)):
                assert (await run_queue_stall_alert())["state"] == "recovered"
        assert _QUEUE_ALERT["offline_pending"] is False and _QUEUE_ALERT["told_offline"] == ()

    @pytest.mark.asyncio
    async def test_people_who_could_not_be_read_are_not_everybody_having_heard(self, monkeypatch):
        """super@ alone was told because the people could not be read: held on that, the people were not looked
        for again for as long as nobody was online."""
        _reset()
        self._online(monkeypatch, 0)
        people = AsyncMock(side_effect=[None, _many(1), []])
        monkeypatch.setattr(cron.db, "get_queue_alert_recipients", people)
        email = AsyncMock(return_value=True)
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert _QUEUE_ALERT["told_offline"] == (), "not read is not heard: no hold"
            self._later(16)
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert email.await_args.kwargs["also_to"] == ("p0@example.org",)
            assert _QUEUE_ALERT["told_offline"] == ("sales",)
            # Read, and nobody asked for the alert: everybody (super@) heard, held.
            _reset()
            assert (await run_queue_stall_alert())["state"] == "alerted"
            assert _QUEUE_ALERT["told_offline"] == ("sales",)

    @pytest.mark.asyncio
    async def test_an_alert_that_did_not_go_is_not_held(self, monkeypatch):
        _reset()
        self._online(monkeypatch, 0)
        email = AsyncMock(side_effect=[False, True])
        with patch("app.services.email.send_queue_alert_email", email), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200, {"sales": 1})):
            assert (await run_queue_stall_alert())["state"] == "email_failed"
            assert _QUEUE_ALERT["told_offline"] == ()
            assert (await run_queue_stall_alert())["state"] == "alerted"

    @pytest.mark.asyncio
    async def test_with_no_stalled_tunnel_told_the_sales_operators_are_asked_for(self, monkeypatch):
        _reset()
        count = self._online(monkeypatch, 0)
        with patch("app.services.email.send_queue_alert_email", AsyncMock(return_value=True)), \
             patch.object(cron.db, "get_queue_stats", _stats(1, 200)):
            await run_queue_stall_alert()
        assert count.await_args.args[0] == ["sales"] and "timeout_seconds" in count.await_args.kwargs

    @pytest.mark.asyncio
    async def test_the_e_mail_says_nobody_is_online_and_that_it_is_not_repeated(self):
        from app.services import email as mail

        send = AsyncMock(return_value=True)
        with patch.object(mail, "_send_super_inbox_email", send):
            await mail.send_queue_alert_email(waiting=1, oldest_seconds=300, nobody_online=True)
            said = send.await_args.kwargs["text_body"]
            assert "No agent is online to take it." in said and "not repeated until an agent comes online" in said
            assert "No agent is online" in send.await_args.kwargs["html_body"]
            await mail.send_queue_alert_email(waiting=1, oldest_seconds=300)
            assert "No agent is online" not in send.await_args.kwargs["text_body"]
            await mail.send_queue_alert_email(waiting=0, oldest_seconds=0, recovered=True, nobody_online=True)
            assert "No agent is online" not in send.await_args.kwargs["text_body"]


class TestWhoIsOnline:
    @pytest.mark.asyncio
    async def test_the_operators_of_the_tunnels_and_those_who_see_all_within_the_heartbeat(self, monkeypatch):
        from datetime import datetime, timezone

        from app.db import supabase as sb

        fake = FakeDb(lambda asked: [{"id": "u1"}, {"id": "u2"}])
        monkeypatch.setattr(sb, "get_client", lambda: fake)
        monkeypatch.setattr(sb, "_run_sync", _inline)
        assert await COUNT_ONLINE(["support"], timeout_seconds=90) == 2
        asked, = fake.log
        assert asked["table"] == "users" and asked["eq"] == [("is_active", True)]
        assert ("tunnel_scope", ["all", "support"]) in asked["in_"]
        assert ("role", list(sb._OPERATOR_ROLES)) in asked["in_"]
        (column, cutoff), = asked["gt"]
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(cutoff)).total_seconds()
        assert column == "last_seen_at" and 89 <= age <= 95

    @pytest.mark.asyncio
    async def test_nobody_is_zero_and_a_read_that_failed_is_none(self, monkeypatch):
        from app.db import supabase as sb

        monkeypatch.setattr(sb, "get_client", lambda: FakeDb(lambda asked: []))
        monkeypatch.setattr(sb, "_run_sync", _inline)
        assert await COUNT_ONLINE(["sales"]) == 0

        async def down(*a, **kw):
            raise ConnectionError("no route")

        monkeypatch.setattr(sb, "_run_sync", down)
        assert await COUNT_ONLINE(["sales"]) is None


class TestAReopenedChatsAgeInTheLine:
    """21 Dec 2026: a chat queued on 16 Dec and closed was written in again; the alert said the oldest client had
    waited 118 hours."""

    @pytest.mark.asyncio
    async def test_the_age_starts_again_only_while_in_the_line_and_held_by_nobody(self, monkeypatch):
        from datetime import datetime, timezone

        from app.db import supabase as sb

        fake = FakeDb(lambda asked: [{"id": "c1"}])
        monkeypatch.setattr(sb, "get_client", lambda: fake)
        monkeypatch.setattr(sb, "_run_sync", _inline)
        monkeypatch.setattr(sb, "_queued_at_column_available", lambda: True)
        monkeypatch.setattr(sb, "_queue_cache", {("sales", None): {"at": 1.0, "rows": [{"id": "c1"}]}})
        assert await sb.restart_queue_age("c1") is True
        assert sb._queue_cache == {}, "the rows cached before the close carry the old age: the next read is new"
        asked, = fake.log
        (written,), = asked["update"]
        assert list(written) == ["queued_at"]
        assert (datetime.now(timezone.utc) - datetime.fromisoformat(written["queued_at"])).total_seconds() < 5
        assert asked["eq"] == [("id", "c1")]
        assert asked["is_"] == [("assigned_agent_id", "null"), ("queued_at", "null")]
        assert asked["negated"] == 1, "queued_at is NOT null: only a chat that was in the line"
        assert asked["negated_filters"] == [("is_", "queued_at", "null")], "that one, not the agent"
        # Not in the line, or held: nothing written, and it says so.
        monkeypatch.setattr(sb, "get_client", lambda: FakeDb(lambda asked: []))
        kept = {("sales", None): {"at": 1.0, "rows": []}}
        monkeypatch.setattr(sb, "_queue_cache", kept)
        assert await sb.restart_queue_age("c1") is False
        assert sb._queue_cache == kept and kept, "nothing written, nothing to read again"

    @pytest.mark.asyncio
    async def test_a_queue_read_that_began_before_the_reset_does_not_cache_its_old_rows(self, monkeypatch):
        from app.db import supabase as sb

        old = [{"id": "c1", "queued_at": "2026-12-16T10:00:00+00:00", "metadata": {}}]
        new = [{"id": "c1", "queued_at": "2026-12-22T12:00:00+00:00", "metadata": {}}]
        answers = [old, new]
        monkeypatch.setattr(sb, "get_client", lambda: FakeDb(lambda asked: [{"id": "c1"}]))
        monkeypatch.setattr(sb, "_queued_at_column_available", lambda: True)
        monkeypatch.setattr(sb, "_queue_cache", {})

        async def run(fn, **kw):
            res = fn()
            if kw.get("label") == "queue":
                res = type("R", (), {"data": answers.pop(0)})()
                if res.data is old:
                    # The client writes in the closed chat while this read is on its way.
                    assert await sb.restart_queue_age("c1") is True
            return res

        monkeypatch.setattr(sb, "_run_sync", run)
        first = await sb.get_queue_for_operator("sales", viewer_agent_id="a1")
        assert [r["queued_at"] for r in first] == [old[0]["queued_at"]], "this read is what it is"
        assert sb._queue_cache == {}, "and it is not kept"
        again = await sb.get_queue_for_operator("sales", viewer_agent_id="a1")
        assert [r["queued_at"] for r in again] == [new[0]["queued_at"]]
        assert list(sb._queue_cache) == [("sales", "")], "a read with no reset under it is cached as before"
        assert not answers

    @pytest.mark.asyncio
    async def test_a_write_that_fails_and_a_missing_column_write_nothing(self, monkeypatch, caplog):
        from app.db import supabase as sb

        asked = []
        monkeypatch.setattr(sb, "_queued_at_column_available", lambda: False)
        monkeypatch.setattr(sb, "get_client", lambda: asked.append(1))
        assert await sb.restart_queue_age("c1") is False and asked == [], "034 not applied: the database is not asked"

        async def down(*a, **kw):
            raise ConnectionError("no route")

        monkeypatch.setattr(sb, "_queued_at_column_available", lambda: True)
        monkeypatch.setattr(sb, "get_client", lambda: None)
        monkeypatch.setattr(sb, "_run_sync", down)
        monkeypatch.setattr(sb, "_downgrade_queued_at", lambda e: None)
        with caplog.at_level("WARNING", logger="app.db.supabase"):
            assert await sb.restart_queue_age("c1") is False
        assert any("restart_queue_age failed" in r.getMessage() for r in caplog.records)

    def test_the_reopen_restarts_it_for_a_chat_the_bot_has_and_not_for_an_agent_s(self):
        import inspect

        from app.api import chat as chat_api

        src = inspect.getsource(chat_api)
        at = src.index("client wrote again, reopening")
        block = src[at:at + 900]
        assert 'if reopen_mode == "ai":' in block and "await db.restart_queue_age(req.conversation_id)" in block
        assert block.index("await db.restart_queue_age(") < block.index("await db.update_conversation("), \
            "the age first: a queue read between the two writes must not cache the open chat with its old age"
