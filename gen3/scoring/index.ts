// gen-3 contact scoring API (Bun). Scores a visit at second t with the site models in ./models (ONNX).
//
// POST /score {"t": 15, "seq": snap.seq, "static": snap.static}, with snap = tracker.snapshotAt(15): one read, sent
//   only when snap !== null && snap.eligible && Gen3.sameSession(snap.sid, posthog.get_session_id()) && snap.at >= 15.1
//   (the tracker keeps a UUIDv7 session id in small letters, posthog-js can name it in capitals). The service
//   sees the codes by t alone, so a contact made since (a timer that ran late) is the snapshot's to stop (CodeRabbit
//   #321), up to its read's last look at the contact rows: one written in the read's last moments the next read
//   holds, and the score at t stands, as the models were trained; the cutoff is that of the writes, and a tab writes a
//   contact as it captures it, so such a contact came after t, unless the capture in its tab ran late (CodeRabbit #321)
//   -> {"model": "live_safe_t15", "eligible": true, "p": 0.43, "version": "..."}
// GET /health -> {"ok": true, "version": ..., "models": [...]}
// Features are computed by gen3_tracker.js, the same code the site runs, checked equal to the training code.
// Only origins in ALLOWED_ORIGINS get CORS headers. Request bodies are never logged. A body over 20,000 bytes gets 413
// once its 20,001st byte is read (bodyWithin),
// and a t, seq or static of the wrong type (a click-id flag other than 0, 1 or a Boolean), or a seq whose times go
// back, gets 400 (counted as bad_request on /health).
// A Content-Length over 4 x MAX_BODY gets its 413 from Bun before fetch runs, so /health cannot count it.
import * as ort from "onnxruntime-web";
import Gen3 from "./gen3_tracker.js";
import Gen3Onnx from "./gen3_onnx.js";

const META = await Bun.file(new URL("./models/models.json", import.meta.url)).json();
const MOMENTS = [0, 15, 30, 60, 120];
ort.env.wasm.numThreads = 1;
const sessions: Record<string, ort.InferenceSession> = {};
for (const [name, m] of Object.entries<any>(META.models)) {
  const bytes = new Uint8Array(await Bun.file(new URL("./" + m.file, import.meta.url)).arrayBuffer());
  sessions[name] = await ort.InferenceSession.create(bytes);
}

const ALLOWED = (Bun.env.ALLOWED_ORIGINS ??
  "https://buybusinessclass.com,https://www.buybusinessclass.com,https://businessclass-tickets.com,https://www.businessclass-tickets.com")
  .split(",").map((s) => s.trim()).filter(Boolean);
const TOKEN = /^[A-Za-z0-9]{1,8}:\d{1,6}(\.\d)?$/;
const MAX_BODY = 20_000;   // bytes received, chunked or not; Bun itself refuses a body past 4 x MAX_BODY
// every outcome is counted and shown on /health, so a failure that nobody sees still shows up there
const counts = { scored: 0, not_eligible: 0, bad_request: 0, errors: 0 };
const STATIC_TEXT = ["utm_source", "utm_campaign", "landing_path", "site", "device", "os", "browser", "channel_type", "country"];

// The times the Python reference turns into an hour and a weekday in New York (gen3_features.static_features: datetime,
// years 1 to 9999): from the first instant of year 1 there, in the zone's local mean time (-4:56:02, so 04:56:02 UTC),
// to the end of 9999 in UTC, the time Python reads first. A JS Date reaches past both, and a start_unix of 2 Jan 10000
// was scored here while the reference refused it (CodeRabbit #321).
const START_UNIX_MIN = -62135579038;   // 0001-01-01T00:00:00-04:56:02
const START_UNIX_END = 253402300800;   // 10000-01-01T00:00:00Z, not included
// The visit's entry fields, checked before the features read them: a wrong type is the caller's error (400), never a
// failure of ours (500). A field left out keeps its default; start_unix must be a time the Python reference reads, in
// whole seconds, as the browser and the export send it: a JS Date drops what is finer than a millisecond, where Python
// keeps the time to the microsecond, so a fraction could be another hour here than there (-0.0005 was 19:00 here, 18:59
// there) (CodeRabbit #321).
function badStatic(st: any): string | null {
  if (!st || typeof st !== "object" || Array.isArray(st)) return "static must be an object";
  if (typeof st.start_unix !== "number" || !Number.isInteger(st.start_unix) || st.start_unix < START_UNIX_MIN
      || st.start_unix >= START_UNIX_END) {
    return "static.start_unix must be a time in whole seconds";
  }
  for (const k of STATIC_TEXT) if (st[k] != null && typeof st[k] !== "string") return `static.${k} must be text`;
  // a click-id flag is 0 or 1 (or a Boolean): any other number would reach the model as a click id
  for (const k of ["has_gclid", "has_msclkid"]) {
    if (st[k] != null && st[k] !== 0 && st[k] !== 1 && typeof st[k] !== "boolean") return `static.${k} must be 0 or 1`;
  }
  const vw = st.viewport_width;
  if (vw != null && vw !== "" && (typeof vw !== "number" || !Number.isFinite(vw))) return "static.viewport_width must be a number";
  return null;
}

function cors(req: Request): Record<string, string> {
  const origin = req.headers.get("origin") ?? "";
  return ALLOWED.includes(origin)
    ? { "Access-Control-Allow-Origin": origin, "Vary": "Origin", "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "content-type", "Access-Control-Max-Age": "86400" }
    : {};
}

async function score(body: any): Promise<{ status: number; json: unknown }> {
  const t = body?.t;   // a JSON number: null, "15" or a missing t is no moment
  if (typeof t !== "number" || !MOMENTS.includes(t)) return { status: 400, json: { error: "t must be one of " + MOMENTS.join(", ") } };
  if (typeof body?.seq !== "string") return { status: 400, json: { error: "seq must be text (\"\" for no codes)" } };
  const seq = body.seq.trim();
  if (seq.length > 6000 || (seq && !seq.split(" ").every((x: string) => TOKEN.test(x)))) return { status: 400, json: { error: "bad seq" } };
  const times = seq ? seq.split(" ").map((x: string) => Number(x.slice(x.lastIndexOf(":") + 1))) : [];
  // the tracker writes codes in time order; one out of it is not a sequence the models read
  if (times.some((x: number, i: number) => i > 0 && x < times[i - 1])) return { status: 400, json: { error: "seq times go back" } };
  const bad = badStatic(body?.static);
  if (bad) return { status: 400, json: { error: bad } };
  const st = body.static;
  const name = "live_safe_t" + t;
  // the tracker's rule, applied here too (Gen3.keptTokens): past the 200th code only the contact codes count. The
  // shipped models were trained on sequences cut at 200 codes: for a visit whose first contact is its 201st code or
  // later, their training kept frames after the contact that this rule never scores (models.json, population)
  const tokens = Gen3.keptTokens(Gen3.parseSequence(seq));
  if (!Gen3.eligibleAt(tokens, t)) return { status: 200, json: { model: name, eligible: false, p: null, version: META.version } };
  const x = Gen3Onnx.toModelInput(Gen3.featuresAt(tokens, t, st, null, META.vocab), META.models[name]);
  const out = await sessions[name].run({ features: new ort.Tensor("float32", x, [1, x.length]) });
  // a number from 0 to 1, or an Error: an output with none is a 500, counted as errors on /health, not a score of null
  // counted as scored (CodeRabbit #321, round 44)
  const p = Gen3Onnx.probabilityOf(out);
  return { status: 200, json: { model: name, eligible: true, p, version: META.version } };
}

// The body as it is read, its bytes counted as they come: null once they pass `max`, the rest never read. Read whole
// first (req.arrayBuffer()), a chunked body, which has no Content-Length to refuse it by, was taken up to Bun's own
// limit, 4 x MAX_BODY, before its size was looked at (CodeRabbit #321, round 49)
async function bodyWithin(req: Request, max: number): Promise<Uint8Array | null> {
  if (req.body === null) return new Uint8Array(0);
  const reader = req.body.getReader();
  const parts: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > max) {
      // the request is answered 413 whatever the cancel gives: a reader that cannot be cancelled changes nothing
      await reader.cancel().catch(() => undefined);
      return null;
    }
    parts.push(value);
  }
  const all = new Uint8Array(size);
  let at = 0;
  for (const part of parts) { all.set(part, at); at += part.byteLength; }
  return all;
}

// PORT=0 lets the system pick a free port; the line below gives the one bound (check_local.sh reads it). GEN3_HOST, when
// set, is the address it binds: check_local.sh binds its own launch to 127.0.0.1 alone; unset, as deployed, Bun's
// default (CodeRabbit #321)
const server = Bun.serve({
  port: Number(Bun.env.PORT ?? 3000),
  ...(Bun.env.GEN3_HOST ? { hostname: Bun.env.GEN3_HOST } : {}),
  maxRequestBodySize: 4 * MAX_BODY,
  async fetch(req) {
    const h = cors(req);
    const url = new URL(req.url);
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: h });
    if (url.pathname === "/health") return Response.json({ ok: true, version: META.version, models: Object.keys(sessions), counts }, { headers: h });
    if (url.pathname === "/score" && req.method === "POST") {
      const tooLarge = () => { counts.bad_request += 1; return Response.json({ error: "body too large" }, { status: 413, headers: h }); };
      if (Number(req.headers.get("content-length") ?? 0) > MAX_BODY) return tooLarge();
      let bytes: Uint8Array | null;
      try { bytes = await bodyWithin(req, MAX_BODY); } catch {
        counts.bad_request += 1;
        return Response.json({ error: "body could not be read" }, { status: 400, headers: h });
      }
      if (bytes === null) return tooLarge();
      let body: unknown;
      // fatal: a body that is no UTF-8 is refused, not read with U+FFFD for its bytes (CodeRabbit #321)
      try { body = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)); } catch { counts.bad_request += 1; return Response.json({ error: "body must be JSON in UTF-8" }, { status: 400, headers: h }); }
      try {
        const r = await score(body);
        if (r.status === 400) counts.bad_request += 1;
        else if ((r.json as any).eligible === false) counts.not_eligible += 1;
        else counts.scored += 1;
        return Response.json(r.json, { status: r.status, headers: h });
      } catch (e) {
        counts.errors += 1;
        console.error("score failed:", (e as Error).message);
        return Response.json({ error: "internal" }, { status: 500, headers: h });
      }
    }
    return Response.json({ error: "not found" }, { status: 404, headers: h });
  },
});
console.log(`gen3 scoring ${META.version} on :${server.port}, models: ${Object.keys(sessions).join(", ")}`);
