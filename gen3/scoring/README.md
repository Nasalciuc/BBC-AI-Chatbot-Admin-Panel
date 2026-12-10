# bbc-gen3-scoring

Scores a site visit at second t (0, 15, 30, 60, 120) with the gen-3 contact models: the probability that the visit ends
with a contact (quote form, partial email, chat contact, contact-link click). Its folder builds alone: `gen3_tracker.js`,
`gen3_onnx.js` and `models/` are copies of `gen3/gen3_tracker.js`, `gen3/onnx/gen3_onnx.js` and the site models in
`gen3/onnx/site/`, and `check_service.py` (CI's `gen3` job) fails when one differs. Railway still builds it from the branch
`gen3-scoring`.

## API

```
POST /score   {"t": 15, "seq": tracker.sequenceAt(15), "static": tracker.scoringStatic()}
           -> {"model": "live_safe_t15", "eligible": true, "p": 0.43, "version": "gen3-bc-2026-12-10"}
GET  /health  -> {"ok": true, "version": ..., "models": [...]}
```

- `eligible: false` (and `p: null`) when the visit already has a contact by t.
- 400 when `t` is not one of the five numbers, `seq` is not text (`""` for a visit with no codes yet), its times go
  back, or a field of `static` has the wrong type; 413 for a body over 20,000 bytes, chunked or not. Both are counted
  as `bad_request` on `/health`, with one exception: a request whose `Content-Length` is over 80,000 bytes gets its 413
  from Bun itself (`maxRequestBodySize`), before the service sees it, so `/health` does not count it. A chunked body
  that grows past 80,000 bytes also gets Bun's 413, and is counted, because the service's read of it fails.
- CORS only for the origins in `ALLOWED_ORIGINS` (default: buybusinessclass.com and businessclass-tickets.com, with and without www).
- Request bodies are neither logged nor stored. The request carries event codes, their times and only the entry fields
  the site models read: start time, site, device, OS, browser, viewport, whether the link had a gclid or msclkid, and
  the first page's UTM source, UTM campaign and path. The timezone and every other field stay in the page. The last
  three are copied from the link the visitor came by, so they can carry whatever a link put there, personal data included.
  `scoringStatic()` sends them only as values the models know: a source among `site_sources`, a campaign among
  `campaign_top`, a path among `landing_top`, and otherwise `unlisted` or the path's first segment (`/lp/`,
  `/flight/`, ...). The models read these exactly as the raw values (`tests/test_js_vs_python.js` checks it on every
  parity visit and on links with an email in each field), and nothing else a link wrote leaves the page.
  `visitStatic()` is the raw form, for the tracker's own checks; do not send it.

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
