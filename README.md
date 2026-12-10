# bbc-gen3-scoring

Scores a site visit at second t (0, 15, 30, 60, 120) with the gen-3 contact models: the probability that the visit ends
with a contact (quote form, partial email, chat contact, contact-link click). This branch holds only this service; it shares
nothing with the admin panel on `master`.

## API

```
POST /score   {"t": 15, "seq": tracker.sequenceAt(15), "static": tracker.visitStatic()}
           -> {"model": "live_safe_t15", "eligible": true, "p": 0.43, "version": "gen3-live_safe-2026-12-10"}
GET  /health  -> {"ok": true, "version": ..., "models": [...]}
```

- `eligible: false` (and `p: null`) when the visit already has a contact by t.
- CORS only for the origins in `ALLOWED_ORIGINS` (default: buybusinessclass.com and businessclass-tickets.com, with and without www).
- Request bodies are not logged. The request carries event codes, times and entry fields (device, UTM source/campaign, landing path); no personal data.

## Inside

- `gen3_tracker.js`: the feature code the site runs (`featuresAt`), checked equal to the training code on 14,646 feature vectors.
- `gen3_onnx.js`: turns the feature object into the model input.
- `models/`: the five site models (`live_safe`) as ONNX, and `models.json` with their feature order, category codes and test results.
- The models were trained on visits of 25 Nov - 7 Dec 2026 (early stop on 8 Dec). They were tested on 9 Dec 00:00 - 10 Dec 07:00 UTC: AUC 0.717 / 0.786 / 0.814 / 0.815 / 0.830 at 0 / 15 / 30 / 60 / 120 s.
- They use the server-time export, while the site gives browser-clock times. Small score differences are expected until a retrain on the browser-clock export. Run in shadow mode first.

## Run

```
bun install && PORT=3000 bun index.ts
```

Railway builds the `Dockerfile`, health check `/health`, region US East. To update the models, replace `models/` (ONNX + models.json) and push this branch.
