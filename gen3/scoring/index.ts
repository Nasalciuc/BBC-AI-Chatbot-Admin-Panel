// gen-3 contact scoring API (Bun). Scores a visit at second t with the site models in ./models (ONNX).
//
// POST /score {"t": 15, "seq": "<tracker.sequenceAt(t)>", "static": <tracker.visitStatic()>}
//   -> {"model": "live_safe_t15", "eligible": true, "p": 0.43, "version": "..."}
// GET /health -> {"ok": true, "version": ..., "models": [...]}
// Features are computed by gen3_tracker.js, the same code the site runs, checked equal to the training code.
// Only origins in ALLOWED_ORIGINS get CORS headers. Request bodies are never logged.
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
// every outcome is counted and shown on /health, so a failure that nobody sees still shows up there
const counts = { scored: 0, not_eligible: 0, bad_request: 0, errors: 0 };

function cors(req: Request): Record<string, string> {
  const origin = req.headers.get("origin") ?? "";
  return ALLOWED.includes(origin)
    ? { "Access-Control-Allow-Origin": origin, "Vary": "Origin", "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "content-type", "Access-Control-Max-Age": "86400" }
    : {};
}

async function score(body: any): Promise<{ status: number; json: unknown }> {
  const t = Number(body?.t);
  if (!MOMENTS.includes(t)) return { status: 400, json: { error: "t must be one of " + MOMENTS.join(", ") } };
  const seq = typeof body?.seq === "string" ? body.seq.trim() : "";
  if (seq.length > 6000 || (seq && !seq.split(" ").every((x: string) => TOKEN.test(x)))) return { status: 400, json: { error: "bad seq" } };
  const st = body?.static;
  if (!st || typeof st !== "object" || !Number.isFinite(Number(st.start_unix))) return { status: 400, json: { error: "static.start_unix is required" } };
  const name = "live_safe_t" + t;
  const tokens = Gen3.parseSequence(seq);
  if (!Gen3.eligibleAt(tokens, t)) return { status: 200, json: { model: name, eligible: false, p: null, version: META.version } };
  const x = Gen3Onnx.toModelInput(Gen3.featuresAt(tokens, t, st, null, META.vocab), META.models[name]);
  const out = await sessions[name].run({ features: new ort.Tensor("float32", x, [1, x.length]) });
  return { status: 200, json: { model: name, eligible: true, p: Number((out.probabilities.data as Float32Array)[1]), version: META.version } };
}

Bun.serve({
  port: Number(Bun.env.PORT ?? 3000),
  async fetch(req) {
    const h = cors(req);
    const url = new URL(req.url);
    if (req.method === "OPTIONS") return new Response(null, { status: 204, headers: h });
    if (url.pathname === "/health") return Response.json({ ok: true, version: META.version, models: Object.keys(sessions), counts }, { headers: h });
    if (url.pathname === "/score" && req.method === "POST") {
      if (Number(req.headers.get("content-length") ?? 0) > 20000) { counts.bad_request += 1; return Response.json({ error: "body too large" }, { status: 413, headers: h }); }
      let body: unknown;
      try { body = await req.json(); } catch { counts.bad_request += 1; return Response.json({ error: "body must be JSON" }, { status: 400, headers: h }); }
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
console.log(`gen3 scoring ${META.version} on :${Bun.env.PORT ?? 3000}, models: ${Object.keys(sessions).join(", ")}`);
