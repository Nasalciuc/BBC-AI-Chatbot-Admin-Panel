# bbc-gen3-scoring

Scores a site visit at second t (0, 15, 30, 60, 120) with the gen-3 contact models: the probability that the visit ends
with a contact (quote form, partial email, chat contact, contact-link click). Its folder builds alone: `gen3_tracker.js`,
`gen3_onnx.js` and `models/` are copies of `gen3/gen3_tracker.js`, `gen3/onnx/gen3_onnx.js` and the site models in
`gen3/onnx/site/`, and `check_service.py` (CI's `gen3` job) fails when one differs. Railway still builds it from the branch
`gen3-scoring`.

## API

```
POST /score   {"t": 15, "seq": tracker.sequenceAt(15), "static": tracker.visitStatic()}
           -> {"model": "live_safe_t15", "eligible": true, "p": 0.43, "version": "gen3-bc-2026-12-10"}
GET  /health  -> {"ok": true, "version": ..., "models": [...]}
```

- `eligible: false` (and `p: null`) when the visit already has a contact by t.
- 400 when `t` is not one of the five numbers, `seq` is not text (`""` for a visit with no codes yet) or a field of
  `static` has the wrong type; 413 for a body over 20,000 bytes, chunked or not. Both are counted as `bad_request` on
  `/health`.
- CORS only for the origins in `ALLOWED_ORIGINS` (default: buybusinessclass.com and businessclass-tickets.com, with and without www).
- Request bodies are neither logged nor stored. The request carries event codes, their times and the entry fields
  `visitStatic()` gives: device, OS, browser, viewport, timezone, and the first page's UTM source (lower-cased), UTM
  campaign (up to 80 characters) and path (up to 120), none of them cleaned. Those three are copied from the link the
  visitor came by, so they carry whatever the link put there, personal data included if a link ever holds some (PostHog
  stores the same URL). To keep such data from the service, filter the three fields in the page before sending: the
  model reads a source outside its `src` categories as missing, a campaign or path outside its vocabulary
  (`campaign_top`, `landing_top` in `models/models.json`) as "other", and the path's group from its first segment
  (`/lp/`, `/flight/`, `/business-class-flights/`).

## Inside

- `gen3_tracker.js`: the feature code the site runs (`featuresAt`), checked equal to the training code on 14,646 feature vectors.
- `gen3_onnx.js`: turns the feature object into the model input.
- `models/`: the five site models (`live_safe`) as ONNX, and `models.json` with their feature order, category codes and test results.
- The models were trained on the browser-clock export (event times from each event's UUIDv7, the clock the site uses), visits of
  25 Nov - 8 Dec 2026, and tested on 9 Dec 00:00 - 10 Dec 07:00 UTC: AUC 0.724 / 0.791 / 0.827 / 0.823 / 0.823 at 0 / 15 / 30 / 60 / 120 s.
  The features the site sends are the ones the models were trained on.

## Run

```
bun install && PORT=3000 bun index.ts
```

Railway builds the `Dockerfile`, health check `/health`, region US East. To update the models, replace `gen3/onnx/` and
`gen3/frozen_vocab.json`, copy the five site models and their `models.json` here, and run `check_service.py` against the
service started from this folder:

```
PORT=3999 bun index.ts &
for i in $(seq 1 60); do curl -sf http://127.0.0.1:3999/health > /dev/null && break; sleep 1; done   # at most a minute
python -I check_service.py http://127.0.0.1:3999
```
