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

Usage (from bbc-chatbot-api/):
  POSTGREST_BIN=/path/to/postgrest PGHOST=127.0.0.1 PGPORT=5432 PGUSER=postgres \\
      python evals/skye/run.py [--model none|real] [--runs 3] [--only 4126] [--label master]
Writes out/skye_suite_<label>.json (gitignored) and prints a table; exits 1 when a step fails or blocks (a known gap
does not count), 2 when the stack cannot start.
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
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
API = HERE.parent.parent
sys.path.insert(0, str(API))
sys.path.insert(0, str(HERE))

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
        except urllib.error.HTTPError as e:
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
        except ValueError:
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


async def play(client, scenario: dict) -> dict:
    """The scenario's chat, step by step: what Skye answered, the lead after it, and each check."""
    from checks import Outcome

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
        body = {"message": step["say"], "conversation_id": cid, "visitor_id": visitor_id,
                "tunnel": init["tunnel"], "metadata": init.get("metadata") or {}}
        if step.get("button"):
            body["button"] = step["button"]
        headers = {"x-visitor-token": token} if token else {}
        resp = await client.post("/api/chat", json=body, headers=headers)
        reply = resp.json().get("message", "") if resp.status_code == 200 else f"(HTTP {resp.status_code})"
        await asyncio.sleep(float(step.get("settle_s", 0.3)))     # the turn's background writes
        lead = _lead_of(cid)
        sent = FakeCRM.received[baseline:]
        state = StepState(reply=reply, lead=lead, crm_requests=len(sent),
                          crm_ids=[x["id"] for x in sent], phone_known=_phone_known(cid))
        outcomes = run_checks(step.get("expect") or {}, state, before_lead)
        if resp.status_code != 200:
            # A turn the API failed is a failed step, whatever the lead and the CRM still show.
            outcomes.insert(0, Outcome("http_200", False, f"/api/chat answered HTTP {resp.status_code}", blocking=True))
        steps_out.append({
            "step": i, "say": step["say"], "reply": reply, "verdict": verdict(outcomes),
            "crm_sent_this_step": len(FakeCRM.received) - crm_before,
            "checks": [o.__dict__ for o in outcomes],
        })
        before_lead = lead
    return {"id": scenario["id"], "source": scenario.get("source", ""), "steps": steps_out}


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


async def _run_all(scenarios: list[dict], runs: int, model: str) -> list[dict]:
    import httpx

    from app.main import app
    from app.security.rate_limiter import check_rate_limit

    # Every scenario comes from the same address: the per-IP limit is the widget's, not what is measured here.
    app.dependency_overrides[check_rate_limit] = lambda: None
    results = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        for scenario in scenarios:
            if scenario.get("needs_model") == "real" and model != "real":
                # Without the model Skye answers from its fallback templates, which never reach a summary to confirm:
                # this chat can only be read with the model.
                results.append({"id": scenario["id"], "source": scenario.get("source", ""), "run": 0,
                                "verdict": "skipped", "reason": "needs --model real", "steps": []})
                continue
            for run in range(1, runs + 1):
                res = await play(client, scenario)
                res["run"] = run
                res["verdict"] = summarize(res)
                results.append(res)
    return results


def _print(results: list[dict], refused: list[str]) -> None:
    for res in results:
        if res["verdict"] == "skipped":
            print(f"\n{res['id']}: SKIPPED ({res['reason']})")
            continue
        print(f"\n{res['id']} (run {res['run']}): {res['verdict'].upper()}")
        for s in res["steps"]:
            print(f"  {s['step']}. «{s['say'][:60]}» → {s['verdict']}")
            for c in s["checks"]:
                if not c["passed"]:
                    mark = "known gap" if c["known_gap"] else ("BLOCK" if c["blocking"] else "fail")
                    print(f"       [{mark}] {c['check']}: {c['detail']}")
                elif c["known_gap"]:
                    print(f"       [now passes, was a known gap] {c['check']}")
    if refused:
        print(f"\nRequests refused by the outbound lock: {sorted(set(refused))}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", choices=("none", "real"), default="none")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--only", default=None, help="run the scenarios whose id contains this")
    ap.add_argument("--label", default="local")
    args = ap.parse_args()

    binary = os.environ.get("POSTGREST_BIN") or shutil.which("postgrest")
    if not binary:
        print("POSTGREST_BIN is not set and postgrest is not on PATH: nothing run.")
        return 2
    if args.model == "real" and not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        print("--model real needs ANTHROPIC_API_KEY (a test key): nothing run.")
        return 2

    tmp = Path(tempfile.mkdtemp(prefix="skye-eval-"))
    postgrest = None
    try:
        build_database()
        postgrest, pg_port = start_postgrest(binary, tmp)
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
        if args.model == "none":
            os.environ["ANTHROPIC_API_KEY"] = ""
        allowed = set(LOCAL_HOSTS) | (MODEL_HOSTS if args.model == "real" else set())
        refused = install_outbound_guard(allowed)
        point_crm_at(fake)

        scenarios = _load(args.only)
        if not scenarios:
            print("No scenario matches: nothing run.")
            return 2
        results = asyncio.run(_run_all(scenarios, args.runs, args.model))
        _print(results, refused)

        OUT.mkdir(exist_ok=True)
        report = {"label": args.label, "model": args.model, "runs": args.runs,
                  "at": datetime.now(timezone.utc).isoformat(), "refused_hosts": sorted(set(refused)),
                  "results": results}
        path = OUT / f"skye_suite_{args.label}.json"
        path.write_text(json.dumps(report, indent=2, default=str))
        print(f"\nReport: {path}")
        bad = [r for r in results if r["verdict"] in ("fail", "block")]
        return 1 if bad else 0
    except RuntimeError as e:
        print(f"The stack could not start: {e}")
        return 2
    finally:
        if postgrest:
            postgrest.terminate()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
