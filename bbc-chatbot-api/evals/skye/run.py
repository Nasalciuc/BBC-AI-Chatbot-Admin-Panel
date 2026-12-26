#!/usr/bin/env python3
"""Skye's conversation suite (4 Dec 2026, the reviewers' plan): real chats, anonymised, played through the normal
chat flow against an isolated database and a CRM that is not the real one.

What runs:
- Postgres: a database built here from ci/bootstrap_supabase.sql and every migration (the replay CI runs), on the
  server PGHOST/PGPORT/PGUSER name. It is dropped and built again at each run.
- PostgREST (the official binary, POSTGREST_BIN) in front of it, and a small proxy that serves it under /rest/v1 as
  Supabase does, so app.db.supabase talks to it unchanged.
- A fake CRM on localhost that records what it receives and answers with an id.
- The API itself, in this process, called through /api/chat/init and /api/chat as the widget calls them.

Nothing leaves the machine. Three locks, each enough on its own: the CRM base each brand names (SITE_CONFIGS in
app.ai.prompts keeps the production addresses) is replaced by the fake one; every HTTP request the API makes through
httpx or requests is refused unless its host is local or the model's; and the run refuses to start if a CRM address still
resolves outside localhost. With --model none (the default) no model is called: Skye answers from its templates,
which is how a turn without the model reads. --model real calls Claude with ANTHROPIC_API_KEY (a test key).

Two suites (--suite):
- scenarios (the default): the chats of scenarios/, step by step.
- answers: real questions, each the first message of a chat (answers.json, answers.py). With --kb local the KB
  search runs too: production's own search code, answered on this machine by the model production names, over the
  snapshot of the KB (evals/kb). With --judge a second model reads each reply (judge.py; needs --model real).
  --max-cost stops the run once the model calls have cost that many dollars. --summary writes the page.

Usage (from bbc-chatbot-api/):
  POSTGREST_BIN=/path/to/postgrest PGHOST=127.0.0.1 PGPORT=5432 PGUSER=postgres \\
      python evals/skye/run.py [--model none|real] [--runs 3] [--only 4126] [--label master]
      python evals/skye/run.py --suite answers --kb local [--model real --judge --max-cost 4] [--summary FILE]
Writes out/skye_suite_<label>.json (gitignored) and prints a table; exits 1 when a step fails or blocks (a known gap
and a measured rule do not count), 2 when the stack cannot start, a file of the run is wrong or the report cannot
be written.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
API = HERE.parent.parent
sys.path.insert(0, str(API))
sys.path.insert(0, str(HERE))

import answers  # noqa: E402
import judge as second_model  # noqa: E402
from checks import StepState, run_checks, verdict  # noqa: E402

DB_NAME = "skye_eval"
JWT_SECRET = "skye-eval-local-only-not-a-secret-0123456789"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
MODEL_HOSTS = {"api.anthropic.com"}
OUT = API / "out"


# ── The database ─────────────────────────────────────────────────────────────

def _psql(sql: Optional[str] = None, *, db: str = DB_NAME, file: Optional[Path] = None) -> str:
    cmd = ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-q", "-At", "-d", db]
    cmd += ["-f", str(file)] if file else ["-c", sql or ""]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"psql failed ({file.name if file else 'sql'}): {res.stderr.strip()[:400]}")
    return res.stdout


_GRANTS = """
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'skye_eval_authenticator') THEN
    CREATE ROLE skye_eval_authenticator LOGIN NOINHERIT PASSWORD 'skye-eval-local';
  END IF;
END $$;
GRANT anon, authenticated, service_role TO skye_eval_authenticator;
GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role;
GRANT ALL ON ALL TABLES IN SCHEMA public TO service_role;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO service_role;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO service_role;
"""


def build_database() -> None:
    """The schema production has, from the files: bootstrap, then every migration in order (ci/replay_migrations.sh)."""
    _psql(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)", db="postgres")
    _psql(f"CREATE DATABASE {DB_NAME}", db="postgres")
    _psql(file=API / "ci" / "bootstrap_supabase.sql")
    for f in sorted((API / "migrations").glob("[0-9][0-9][0-9]_*.sql")):
        _psql(file=f)
    _psql(_GRANTS)


def db_rows(sql: str) -> list[dict]:
    out = _psql(f"SELECT coalesce(json_agg(t), '[]') FROM ({sql}) t")
    return json.loads(out.strip() or "[]")


# ── PostgREST, and the /rest/v1 proxy in front of it ─────────────────────────

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_port(port: int, seconds: float = 20.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        with socket.socket() as s:
            s.settimeout(0.3)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False


def start_postgrest(binary: str, tmp: Path) -> tuple[subprocess.Popen, int]:
    port = _free_port()
    host = os.environ.get("PGHOST", "127.0.0.1")
    pgport = os.environ.get("PGPORT", "5432")
    conf = tmp / "postgrest.conf"
    conf.write_text(
        f'db-uri = "postgres://skye_eval_authenticator:skye-eval-local@{host}:{pgport}/{DB_NAME}"\n'
        'db-schemas = "public"\n'
        'db-anon-role = "anon"\n'
        f'jwt-secret = "{JWT_SECRET}"\n'
        f"server-port = {port}\n"
        'server-host = "127.0.0.1"\n'
        'log-level = "error"\n'
    )
    proc = subprocess.Popen([binary, str(conf)], stdout=subprocess.DEVNULL, stderr=open(tmp / "postgrest.log", "w"))
    if not _wait_port(port):
        proc.kill()
        raise RuntimeError(f"PostgREST did not start; see {tmp / 'postgrest.log'}")
    return proc, port


class _Proxy(BaseHTTPRequestHandler):
    """/rest/v1/* → PostgREST at /, everything else 404: the address Supabase's client expects."""
    upstream = 0

    def log_message(self, *_a):  # noqa: D401 - quiet
        return

    def _forward(self):
        if not self.path.startswith("/rest/v1"):
            self.send_error(404)
            return
        path = self.path[len("/rest/v1"):] or "/"
        body = None
        if int(self.headers.get("Content-Length") or 0):
            body = self.rfile.read(int(self.headers["Content-Length"]))
        req = urllib.request.Request(f"http://127.0.0.1:{self.upstream}{path}", data=body, method=self.command)
        for k, v in self.headers.items():
            if k.lower() not in ("host", "content-length", "connection", "accept-encoding"):
                req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                status, headers, payload = r.status, r.headers.items(), r.read()
        except urllib.error.HTTPError as e:  # noqa: silent — the upstream's error answer is passed on as it is
            status, headers, payload = e.code, e.headers.items(), e.read()
        self.send_response(status)
        for k, v in headers:
            if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = do_HEAD = _forward


# ── The fake CRM ─────────────────────────────────────────────────────────────

class FakeCRM(BaseHTTPRequestHandler):
    """Records every request; a new request gets a new id, as the CRM's own endpoints answer."""
    received: list[dict] = []
    lock = threading.Lock()

    def log_message(self, *_a):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:  # noqa: silent — a body that is not JSON is recorded as an empty one
            body = {}
        with self.lock:
            n = len(self.received) + 1
            crm_id = f"EVAL-{n}"
            self.received.append({"path": self.path, "id": crm_id, "body": body})
        if self.path.startswith("/leads-api"):
            answer = {"success": True, "flight_request_id": crm_id}
        else:
            answer = {"data": {"id": crm_id}}
        payload = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self.send_response(404)
        self.end_headers()


def _serve(handler) -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


# ── The locks ────────────────────────────────────────────────────────────────

class OutboundRefused(RuntimeError):
    pass


def install_outbound_guard(allowed: set[str]) -> list[str]:
    """Every request the API makes through httpx or requests goes only to `allowed` hosts; others raise. Returns the
    list the refusals are written to (the report shows them)."""
    import httpx

    refused: list[str] = []

    def check(url) -> None:
        host = (httpx.URL(str(url)).host or "").lower()
        if host not in allowed:
            refused.append(host)
            raise OutboundRefused(f"the eval refuses a request to {host}")

    orig_send, orig_asend = httpx.Client.send, httpx.AsyncClient.send

    def send(self, request, *a, **k):
        check(request.url)
        return orig_send(self, request, *a, **k)

    async def asend(self, request, *a, **k):
        check(request.url)
        return await orig_asend(self, request, *a, **k)

    httpx.Client.send, httpx.AsyncClient.send = send, asend
    try:
        import requests

        orig_rsend = requests.Session.send

        def rsend(self, request, *a, **k):
            check(request.url)
            return orig_rsend(self, request, *a, **k)

        requests.Session.send = rsend
    except ImportError:  # noqa: silent — requests not installed: nothing of the API can use it
        pass
    return refused


def point_crm_at(fake_base: str) -> None:
    """The brands name the production CRM in code (app.ai.prompts); every CRM address resolves to the fake one, and
    the run stops if one still does not."""
    from app.ai.prompts import SITE_CONFIGS
    from app.services import crm

    crm._resolve_crm_base = lambda site_id=None: fake_base
    crm._crm_client = None
    for site in list(SITE_CONFIGS) + [None, "bbc", "bct"]:
        host = urllib.parse.urlparse(crm._resolve_crm_base(site)).hostname or ""
        if host not in LOCAL_HOSTS:
            raise RuntimeError(f"the CRM for {site} still resolves to {host}: not run")


def service_jwt() -> str:
    import jwt

    return jwt.encode({"role": "service_role", "iss": "skye-eval", "exp": 4102444800}, JWT_SECRET, algorithm="HS256")


# ── One scenario ─────────────────────────────────────────────────────────────

def _lead_of(conversation_id: str) -> dict:
    rows = db_rows(f"SELECT * FROM leads WHERE conversation_id = '{conversation_id}' ORDER BY created_at DESC LIMIT 1")
    return rows[0] if rows else {}


def _phone_known(conversation_id: str) -> bool:
    rows = db_rows(f"SELECT visitor_phone FROM conversations WHERE id = '{conversation_id}'")
    return bool(rows and rows[0].get("visitor_phone"))


@dataclass
class Options:
    """How a run plays. `judge_systems`: the second model's system prompt for each site, when it reads the replies
    (the prompt holds what that site's company says of itself). `kb`: the stand-in the KB search is answered by,
    when it runs. `max_cost`: dollars of model calls after which no further chat is started."""
    model: str = "none"
    judge_systems: Optional[dict[str, str]] = None
    kb: Optional[object] = None
    max_cost: Optional[float] = None


def site_of(scenario: dict) -> str:
    """The site a scenario's chat is on (its init.metadata.site), as the widget would send it."""
    return ((scenario.get("init") or {}).get("metadata") or {}).get("site") or "bbc"


_RUN_COLUMNS = "steps, intent_detected, kb_entries_used, model_used, latency_ms, cost, had_fallback"
_RUN_WAIT_S = 6.0


def _runs_of(conversation_id: str) -> list[dict]:
    return db_rows(f"SELECT {_RUN_COLUMNS} FROM pipeline_runs WHERE conversation_id = '{conversation_id}' "
                   "ORDER BY created_at")


async def _run_after(conversation_id: str, known: int) -> Optional[dict]:
    """The pipeline_runs row of the turn just played. The API writes it in the background after the reply went
    out, so it is waited for; None when it never came."""
    end = time.monotonic() + _RUN_WAIT_S
    while True:
        rows = _runs_of(conversation_id)
        if len(rows) > known:
            return rows[-1]
        if time.monotonic() >= end:
            return None
        await asyncio.sleep(0.2)


def _ai_messages(conversation_id: str) -> list[dict]:
    return db_rows(f"SELECT id, content FROM messages WHERE conversation_id = '{conversation_id}' AND role = 'ai' "
                   "ORDER BY created_at")


async def _stored_reply(conversation_id: str, seen: set) -> str:
    """What the AI stored in this turn, the rows not `seen` before it: the text the client ends up reading.

    A reply the model streams travels on the stream, and the HTTP answer's `message` is empty (`streaming` is
    true). The stream's end replaces the chunks with the stored row (app.pipeline.orchestrator), so the row is the
    reply. Waited for like the run row; "" when none came."""
    end = time.monotonic() + _RUN_WAIT_S
    while True:
        new = [row for row in _ai_messages(conversation_id) if row.get("id") not in seen]
        if new:
            return "\n".join(str(row.get("content") or "") for row in new).strip()
        if time.monotonic() >= end:
            return ""
        await asyncio.sleep(0.2)


def _kb_lines(run: Optional[dict], kb) -> list[str]:
    """The KNOWLEDGE BASE lines the model read in this turn, for the judge: the entries the search delivered, each
    as the prompt shows it."""
    lines = []
    for candidate in answers.delivered(run):
        entry = kb.entry(candidate.get("id")) if kb is not None else None
        if entry is not None:
            lines.append(second_model.as_shown(entry.title, entry.content))
        elif candidate.get("title"):
            lines.append(str(candidate["title"]))
    return lines


def _prices_removed() -> int:
    """How many priced sentences the delivery guard has dropped in this process (the API runs in it). Read before
    and after a turn: the difference is what the guard took out of that turn's reply."""
    from app.ai.output_guard import OUTPUT_GUARD_HEALTH

    return int(OUTPUT_GUARD_HEALTH.get("prices_removed", 0))


def spent() -> float:
    """What the model calls of this process have cost so far: the replies, the classifier, the judge.

    The larger of the ledger's two counts. The tally by task is the whole story, but it is kept only while the
    ledger is on (AI_LEDGER_ENABLED); the budget's own count is kept always, and starts again at midnight UTC.
    The cost cap reads this: with one of the two off or reset, the other still stops the run."""
    from app.ai import ledger

    by_task = sum(row["cost_usd"] for row in ledger.LEDGER_HEALTH["by_task"].values())
    budget = ledger.today_cost() + sum(ledger.task_cost_today(task) for task in ledger.OUTSIDE_CHAT_BUDGET)
    return round(max(by_task, budget), 6)


def cost_report() -> dict:
    from app.ai.ledger import LEDGER_HEALTH

    return {"total": spent(), "by_task": {k: dict(v) for k, v in LEDGER_HEALTH["by_task"].items()},
            "by_model": {k: dict(v) for k, v in LEDGER_HEALTH["by_model"].items()}}


_PASSED_ON = ("question", "group", "topic", "kb_expected")      # what an answers scenario says of its question


async def play(client, scenario: dict, options: Optional[Options] = None) -> dict:
    """The scenario's chat, step by step: what Skye answered, the lead after it, and each check."""
    from checks import Outcome

    options = options or Options()
    visitor_id = f"eval-{uuid.uuid4().hex[:12]}"
    init = dict(scenario.get("init") or {})
    init.setdefault("tunnel", "sales")
    init["visitor_id"] = visitor_id
    r = await client.post("/api/chat/init", json=init)
    r.raise_for_status()
    started = r.json()
    cid = started["conversation_id"]
    token = started.get("visitor_token")
    steps_out = []
    before_lead: dict = {}
    # Scenarios and runs play one after another against one fake CRM: what this run sent is what came after here.
    baseline = len(FakeCRM.received)
    for i, step in enumerate(scenario["steps"], 1):
        crm_before = len(FakeCRM.received)
        expect = step.get("expect") or {}
        # The turn's run row is read when the step asks about its trace, or when a judge needs what the search gave.
        wants_run = bool(expect.get("trace_kept") or expect.get("kb_available") or options.judge_systems)
        runs_before = len(_runs_of(cid)) if wants_run else 0
        dropped_before = _prices_removed()
        ai_before = {row.get("id") for row in _ai_messages(cid)}
        body = {"message": step["say"], "conversation_id": cid, "visitor_id": visitor_id,
                "tunnel": init["tunnel"], "metadata": init.get("metadata") or {}}
        if step.get("button"):
            body["button"] = step["button"]
        headers = {"x-visitor-token": token} if token else {}
        resp = await client.post("/api/chat", json=body, headers=headers)
        answer = resp.json() if resp.status_code == 200 else {}
        reply = answer.get("message", "") if resp.status_code == 200 else f"(HTTP {resp.status_code})"
        await asyncio.sleep(float(step.get("settle_s", 0.3)))     # the turn's background writes
        streamed = resp.status_code == 200 and bool(answer.get("streaming"))
        if streamed:
            # The model's reply went out on the stream and `message` is empty: checked as it stands, every rule
            # would pass on nothing (CodeRabbit #343). The stored row is what the client ends up reading.
            reply = await _stored_reply(cid, ai_before)
        run = await _run_after(cid, runs_before) if wants_run and resp.status_code == 200 else None
        lead = _lead_of(cid)
        sent = FakeCRM.received[baseline:]
        state = StepState(reply=reply, lead=lead, crm_requests=len(sent),
                          crm_ids=[x["id"] for x in sent], phone_known=_phone_known(cid), run=run,
                          prices_removed=_prices_removed() - dropped_before)
        models_own = answer.get("type") == "ai"
        if options.model == "real" and step.get("measure_model") and not models_own:
            # The measured rules are the model's: a template's reply is left out of them, or one fallback that
            # asks nothing would raise the share of replies that "keep" one question a reply (CodeRabbit #343).
            # The gates stay: whatever wrote the reply, a client must read no price.
            left_out = set(expect.get("measured") or ()) | {"measured"}
            expect = {name: value for name, value in expect.items() if name not in left_out}
        outcomes = run_checks(expect, state, before_lead)
        if resp.status_code != 200:
            # A turn the API failed is a failed step, whatever the lead and the CRM still show.
            outcomes.insert(0, Outcome("http_200", False, f"/api/chat answered HTTP {resp.status_code}", blocking=True))
        elif streamed and not reply:
            outcomes.insert(0, Outcome("reply_read", False, "the reply was streamed and its stored text could not "
                                       "be read: the checks on the reply looked at nothing", blocking=True))
        elif (not reply.strip() and expect.get("reply_present") is not False
              and not any(o.check == "reply_present" for o in outcomes)):
            # Asked for or not, in every suite: a step whose checks are all of the "the reply does not say X"
            # kind passes on an empty reply. A turn that may stay silent says "reply_present": false: the API
            # keeps a thanks and answers nothing once the request is with the CRM (type post_sale), or once it
            # holds the contact and our last message asked nothing (type ack).
            outcomes.insert(0, Outcome(
                "reply_present", False, f"the turn answered with no text (type: {answer.get('type') or 'none'}); "
                'a turn that may stay silent says "reply_present": false'))
        if options.model == "real" and step.get("measure_model"):
            # A reply a template wrote (the model failed, or the turn never asked it) says nothing of the model:
            # counted beside the rules the model is measured on, so a run of fallbacks cannot pass for a result.
            outcomes.append(Outcome("model_replied", models_own, "" if models_own else
                                    f"the reply is a template (type: {answer.get('type') or 'none'})",
                                    advisory=True))
        judged = None
        if options.judge_systems and resp.status_code == 200 and reply.strip() and models_own:
            # Only what the model wrote is read: the rules are the prompt's, and a template never saw the prompt.
            # In a thread: the call blocks, and the API's background work shares this loop.
            reading = await asyncio.to_thread(second_model.judge, step["say"], reply, _kb_lines(run, options.kb),
                                              system=options.judge_systems[site_of(scenario)])
            outcomes += reading.outcomes
            judged = {"cost": reading.cost, "unreadable": reading.unreadable,
                      "not_applicable": reading.not_applicable, "not_judged": reading.not_judged}
        record = {
            "step": i, "say": step["say"], "reply": reply, "verdict": verdict(outcomes),
            "crm_sent_this_step": len(FakeCRM.received) - crm_before,
            "checks": [o.__dict__ for o in outcomes],
        }
        if wants_run:
            record["run"] = run
        if judged is not None:
            record["judge"] = judged
        steps_out.append(record)
        before_lead = lead
    return {"id": scenario["id"], "source": scenario.get("source", ""),
            **{k: scenario[k] for k in _PASSED_ON if k in scenario}, "steps": steps_out}


def summarize(result: dict) -> str:
    worst = "pass"
    for s in result["steps"]:
        if s["verdict"] == "block":
            return "block"
        if s["verdict"] == "fail":
            worst = "fail"
    return worst


# ── Main ─────────────────────────────────────────────────────────────────────

def _load(only: Optional[str]) -> list[dict]:
    scenarios = []
    for f in sorted((HERE / "scenarios").glob("*.json")):
        s = json.loads(f.read_text())
        if only and only not in s["id"]:
            continue
        scenarios.append(s)
    return scenarios


async def _run_all(scenarios: list[dict], runs: int, options: Options) -> list[dict]:
    import httpx

    from app.main import app
    from app.security.rate_limiter import check_rate_limit

    # Every scenario comes from the same address: the per-IP limit is the widget's, not what is measured here.
    app.dependency_overrides[check_rate_limit] = lambda: None
    results = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        for scenario in scenarios:
            if scenario.get("needs_model") == "real" and options.model != "real":
                # Without the model Skye answers from its fallback templates, which never reach a summary to confirm:
                # this chat can only be read with the model.
                results.append({"id": scenario["id"], "source": scenario.get("source", ""), "run": 0,
                                "verdict": "skipped", "reason": "needs --model real", "steps": []})
                continue
            for run in range(1, runs + 1):
                if options.max_cost is not None and spent() >= options.max_cost:
                    # Money is the one thing a run cannot give back: no further chat is started.
                    results.append({"id": scenario["id"], "source": scenario.get("source", ""), "run": run,
                                    "verdict": "capped", "steps": [],
                                    "reason": f"${spent():.2f} spent, the cap is ${options.max_cost:.2f}"})
                    continue
                res = await play(client, scenario, options)
                res["run"] = run
                res["verdict"] = summarize(res)
                results.append(res)
    return results


def _print(results: list[dict], refused: list[str]) -> None:
    for res in results:
        if res["verdict"] in ("skipped", "capped"):
            print(f"\n{res['id']}: {res['verdict'].upper()} ({res['reason']})")
            continue
        print(f"\n{res['id']} (run {res['run']}): {res['verdict'].upper()}")
        for s in res["steps"]:
            print(f"  {s['step']}. «{s['say'][:60]}» → {s['verdict']}")
            for c in s["checks"]:
                if not c["passed"]:
                    mark = ("known gap" if c["known_gap"] else "measured" if c.get("advisory")
                            else "BLOCK" if c["blocking"] else "fail")
                    print(f"       [{mark}] {c['check']}: {c['detail']}")
                elif c["known_gap"]:
                    print(f"       [now passes, was a known gap] {c['check']}")
    if refused:
        print(f"\nRequests refused by the outbound lock: {sorted(set(refused))}")


def local_kb(cache_dir: Optional[str], offline: bool):
    """The KB search's far end, on this machine: the model production names, run here, over the snapshot of the KB
    and the FAQ seeded beside it (evals/kb). Built before the outbound lock goes on: a first run downloads the
    model's file. Raises evals.kb.engine.EngineUnavailable (a RuntimeError) when it cannot be."""
    from evals.kb import dataset, engine

    corpus = dataset.load_corpus()
    return engine.LocalQdrant(corpus.entries, engine.FastEmbedder(cache_dir=cache_dir, local_files_only=offline))


def use_local_kb(stand_in) -> None:
    """Every KB search the API makes is answered by the stand-in: production's own search code (its request, its
    threshold, its trace), another far end. The run stops if the API's settings would not search at all."""
    from app.db import qdrant
    from config.settings import settings

    if not (settings.qdrant_enabled and settings.qdrant_url):
        raise RuntimeError("the API's settings have the KB search off (QDRANT_ENABLED, QDRANT_URL): not run")
    qdrant._get_client = lambda: stand_in


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--suite", choices=("scenarios", "answers"), default="scenarios")
    ap.add_argument("--model", choices=("none", "real"), default="none")
    ap.add_argument("--kb", choices=("none", "local"), default="none",
                    help="local: the KB search runs, answered on this machine (needs evals/kb/requirements.txt)")
    ap.add_argument("--kb-cache", default=None, help="where the embedding model's file is kept (--kb local)")
    ap.add_argument("--offline", action="store_true", help="never download the embedding model (--kb local)")
    ap.add_argument("--judge", action="store_true", help="a second model reads each reply (needs --model real)")
    ap.add_argument("--max-cost", type=float, default=None,
                    help="dollars of model calls after which no further chat is started")
    ap.add_argument("--summary", default=None, help="append the answers suite's page (Markdown) to this file")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--only", default=None, help="run the scenarios (or questions) whose id contains this")
    ap.add_argument("--label", default="local")
    args = ap.parse_args()

    binary = os.environ.get("POSTGREST_BIN") or shutil.which("postgrest")
    if not binary:
        print("POSTGREST_BIN is not set and postgrest is not on PATH: nothing run.")
        return 2
    if args.model == "real" and not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        print("--model real needs ANTHROPIC_API_KEY (a test key): nothing run.")
        return 2
    if args.judge and args.model != "real":
        print("--judge reads the model's replies: it needs --model real. Nothing run.")
        return 2
    if args.summary and args.suite != "answers":
        # Refused, not skipped: a page asked for and never written is found out only by whoever goes looking.
        print("--summary writes the answers suite's page: it needs --suite answers. Nothing run.")
        return 2

    tmp = Path(tempfile.mkdtemp(prefix="skye-eval-"))
    postgrest = None
    try:
        try:
            build_database()
            postgrest, pg_port = start_postgrest(binary, tmp)
        except OSError as e:
            # psql or the PostgREST binary is not there to run: the stack that cannot start, said the same way
            # and with the same exit code (2), not a traceback whose exit code reads as "a turn failed".
            raise RuntimeError(f"{type(e).__name__}: {e}") from e
        _Proxy.upstream = pg_port
        proxy, proxy_port = _serve(_Proxy)
        crm_server, crm_port = _serve(FakeCRM)
        fake = f"http://127.0.0.1:{crm_port}"

        # The API's settings, before it is imported: everything local, nothing pointing out.
        os.environ.update({
            "SUPABASE_URL": f"http://127.0.0.1:{proxy_port}", "SUPABASE_KEY": service_jwt(),
            "CRM_API_URL": fake, "CRM_CHAT_API_URL": f"{fake}/leads-api", "CRM_CHAT_API_KEY": "eval",
            "REDIS_URL": "", "QDRANT_URL": "", "POSTMARK_TOKEN": "", "LIVE_SERVICE_URL": "",
            "MESSENGER_GATEWAY_URL": "", "TURNSTILE_SECRET": "",
            # The harness is an HTTP tool (python-httpx) on the chat's routes: the tool_client jail would refuse it.
            "FAIL2BAN_ENFORCE": "false",
        })
        if args.kb == "local":
            # The search is on, and its address is one nothing listens on: the stand-in answers in its place
            # (use_local_kb), and a search that ever went past it would fail in the open, not reach a server.
            os.environ.update({"QDRANT_ENABLED": "true", "QDRANT_URL": "http://127.0.0.1:9", "QDRANT_API_KEY": "eval"})
        if args.model == "none":
            os.environ["ANTHROPIC_API_KEY"] = ""
        kb = local_kb(args.kb_cache, args.offline) if args.kb == "local" else None
        allowed = set(LOCAL_HOSTS) | (MODEL_HOSTS if args.model == "real" else set())
        refused = install_outbound_guard(allowed)
        point_crm_at(fake)
        if kb is not None:
            use_local_kb(kb)

        if args.suite == "answers":
            from evals.kb import dataset

            try:
                doc = answers.load()
                questions = dataset.load_questions()
            except (OSError, ValueError) as e:  # noqa: silent — a CLI: the reason is printed, the exit code is 2
                # A file that cannot be read is the run's own input being wrong: exit 2, like a stack that
                # cannot start, never the 1 that means a turn failed.
                print(f"The answers suite's files could not be read ({type(e).__name__}: {e}): nothing run.")
                return 2
            wrong = answers.problems(doc, questions)
            if wrong:
                print("answers.json is not sound: nothing run.\n  " + "\n  ".join(wrong))
                return 2
            scenarios = answers.scenarios(doc, questions, model=args.model, kb=args.kb, only=args.only)
        else:
            scenarios = _load(args.only)
        if not scenarios:
            print("No scenario matches: nothing run.")
            return 2
        # The judge's prompts are built before the first chat, one for each site the scenarios are on (a chat on
        # BCT is read against what BCT says of itself): if one cannot be built, nothing has been spent yet.
        judge_systems = ({site: second_model.system_prompt(site) for site in sorted({site_of(s) for s in scenarios})}
                         if args.judge else None)
        options = Options(model=args.model, kb=kb, max_cost=args.max_cost, judge_systems=judge_systems)
        results = asyncio.run(_run_all(scenarios, args.runs, options))
        _print(results, refused)

        report = {"label": args.label, "suite": args.suite, "model": args.model, "kb": args.kb, "judge": args.judge,
                  "runs": args.runs, "at": datetime.now(timezone.utc).isoformat(),
                  "refused_hosts": sorted(set(refused)), "results": results}
        broken: list[str] = []
        page = None
        if args.suite == "answers":
            summary = answers.summarize(
                results, label=args.label, model=args.model, kb=args.kb, judge=args.judge,
                cost=cost_report() if args.model == "real" else None,
                capped=sum(1 for r in results if r["verdict"] == "capped"), whole=args.only is None)
            report["summary"] = summary
            page = answers.render(summary)
            print("\n" + page)
            # A run that measured nothing is broken, not green (the page says so too).
            broken = answers.broken_run(summary)
        path = OUT / f"skye_{'answers' if args.suite == 'answers' else 'suite'}_{args.label}.json"
        try:
            OUT.mkdir(exist_ok=True)
            if page is not None and args.summary:
                with open(args.summary, "a", encoding="utf-8") as f:
                    f.write(page + "\n")
            path.write_text(json.dumps(report, indent=2, default=str))
        except OSError as e:  # noqa: silent — a CLI: the reason is printed, the exit code is 2
            # The results are printed above; it is the files that could not be kept. The run's surroundings:
            # exit 2, never the 1 that means a turn failed.
            print(f"The report or the summary could not be written ({type(e).__name__}: {e}).")
            if args.model == "real":
                print(f"Model calls cost ${spent():.4f}.")
            return 2
        print(f"\nReport: {path}")
        if args.model == "real":
            print(f"Model calls cost ${spent():.4f}.")
        for line in broken:
            print(f"{line} That is a broken run, not a result.")
        bad = [r for r in results if r["verdict"] in ("fail", "block", "capped")]
        return 1 if bad or broken else 0
    except RuntimeError as e:  # noqa: silent — a CLI: the reason is printed, the exit code is 2
        print(f"The stack could not start: {e}")
        return 2
    finally:
        if postgrest:
            postgrest.terminate()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
