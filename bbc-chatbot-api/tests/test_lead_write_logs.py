"""A failed lead write is counted and logged without the client's data.

Nov 2026: a refused premium_economy write logged the database's whole error, and for a refused row that
error carries the row ("Failing row contains (…)"): a client's phone went to the logs, at ERROR, with the
traceback printing it a second time, and the payload line a third. Rule 7 (bbc-chatbot-api/CLAUDE.md): never
an email, a phone or a name in the logs at INFO or above.

The line now names the operation, the error's type, the database's code, the tables, columns or constraints
the database named, and the fields the write carried. The /health counter (lead_writes) still moves.
Everything here is invented.
"""

import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from postgrest.exceptions import APIError

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.services import lead_service  # noqa: E402

CID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
EMAIL = "ana.popescu@example.com"
PHONE = "+1 305 555 0101"
NAME = "Ana Popescu"
SECRETS = (EMAIL, "555 0101", "5550101", NAME, "Failing row", "Rome trip for our anniversary")


def _refused_row() -> APIError:
    """What PostgREST raises for a row a check constraint refuses: the row rides in the details."""
    return APIError({
        "message": 'new row for relation "leads" violates check constraint "leads_cabin_class_check"',
        "code": "23514",
        "details": f"Failing row contains (L1, {CID}, premium_economy, {EMAIL}, {PHONE}, {NAME}, "
                   "Rome trip for our anniversary).",
        "hint": None,
    })


class _Res:
    def __init__(self, data):
        self.data = data


class _Table:
    def __init__(self, rows=None, refuse=None):
        self.rows, self.refuse, self._op = rows or [], refuse, None

    def select(self, *_a, **_k):
        self._op = "select"
        return self

    def update(self, payload):
        self._op = "update"
        return self

    def eq(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def execute(self):
        if self._op == "select":
            return _Res([dict(r) for r in self.rows])
        if self.refuse is not None:
            raise self.refuse
        return _Res([])


def _no_secret_in(caplog):
    for secret in SECRETS:
        assert secret not in caplog.text, f"{secret!r} reached the logs"
    assert not [r for r in caplog.records if r.exc_info], "a traceback prints the error's text again"


@pytest.mark.asyncio
async def test_a_refused_row_is_counted_and_logged_without_the_row(caplog):
    from app.db import supabase as db

    tables = {
        "leads": _Table([{"id": "L1", "score": 0, "notes": "Rome trip for our anniversary"}], refuse=_refused_row()),
        "conversations": _Table([{}]),
    }
    client = MagicMock()
    client.table.side_effect = lambda name: tables[name]

    async def _sync(fn, *_a, **_k):
        return fn()

    before = lead_service.LEAD_WRITE_HEALTH["errors_since_boot"]
    with patch.object(db, "get_client", return_value=client), patch.object(db, "_run_sync", _sync), \
         patch("app.services.lead_service._tell_the_panel", new=AsyncMock()), \
         caplog.at_level(logging.DEBUG):
        ok = await lead_service.update_lead_from_entities(CID, {
            "email": EMAIL, "phone": PHONE, "name": NAME, "cabin_class": "premium_economy", "passengers": 2,
        })
    assert ok is False
    assert lead_service.LEAD_WRITE_HEALTH["errors_since_boot"] == before + 1
    assert lead_service.LEAD_WRITE_HEALTH["last_error_at"]
    line = next(r.getMessage() for r in caplog.records if "LEAD WRITE FAILED" in r.getMessage())
    assert line.startswith(f"[{CID}] LEAD WRITE FAILED (update_lead_from_entities): APIError code=23514")
    assert "named=leads,leads_cabin_class_check" in line
    # The fields in flight, by name: enough to see it was the cabin.
    assert "cabin_class" in line and "visitor_email" in line and "passengers" in line
    assert [r.levelname for r in caplog.records if "LEAD WRITE FAILED" in r.getMessage()] == ["ERROR"]
    _no_secret_in(caplog)


@pytest.mark.asyncio
async def test_a_failed_lead_creation_logs_the_code_and_not_the_row(caplog):
    from app.db import supabase as db

    class _Failing(_Table):
        def execute(self):
            raise _refused_row()

    client = MagicMock()
    client.table.side_effect = lambda name: _Failing()

    async def _sync(fn, *_a, **_k):
        return fn()

    before = lead_service.LEAD_WRITE_HEALTH["errors_since_boot"]
    with patch.object(db, "get_client", return_value=client), patch.object(db, "_run_sync", _sync), \
         caplog.at_level(logging.DEBUG):
        row = await lead_service.ensure_lead(CID)
    assert row is None
    assert lead_service.LEAD_WRITE_HEALTH["errors_since_boot"] == before + 1
    assert f"[{CID}] LEAD WRITE FAILED (ensure_lead): APIError code=23514" in caplog.text
    _no_secret_in(caplog)


@pytest.mark.asyncio
async def test_an_error_that_is_not_the_databases_logs_its_type_only(caplog):
    with patch("app.db.supabase.get_client", side_effect=RuntimeError(f"down while writing {EMAIL}")), \
         caplog.at_level(logging.DEBUG):
        ok = await lead_service.update_lead_from_entities(CID, {"email": EMAIL, "origin": "JFK"})
    assert ok is False
    assert f"[{CID}] LEAD WRITE FAILED (update_lead_from_entities): RuntimeError fields=email,origin" in caplog.text
    _no_secret_in(caplog)


def test_only_the_databases_own_names_are_read():
    """A value never has the shape the reader takes: an identifier right after constraint, column or relation."""
    assert lead_service._schema_names(_refused_row()) == ["leads", "leads_cabin_class_check"]
    not_null = APIError({"message": 'null value in column "conversation_id" of relation "leads" violates '
                                    'not-null constraint', "code": "23502", "details": "Failing row contains …"})
    assert lead_service._schema_names(not_null) == ["conversation_id", "leads"]
    bad_date = APIError({"message": f'invalid input syntax for type date: "{NAME}"', "code": "22007"})
    assert lead_service._schema_names(bad_date) == []
    assert lead_service._schema_names(RuntimeError(f'constraint "{EMAIL}"')) == []


def test_a_code_that_is_not_the_databases_is_not_logged_as_it_is():
    err = RuntimeError("x")
    err.code = "ANA"  # an exception that is not the database's can carry anything in .code
    line = lead_service._lead_write_failure(CID, "ensure_lead", err)
    assert "ANA" not in line
    assert "code=unrecognised-code" in line
