# gen-3 contact models, ONNX (10 Dec 2026, browser clock)

Version `gen3-bc-2026-12-10`, the bundle in this folder and in `gen3/scoring`. The service on Railway still builds from
the branch `gen3-scoring` until it is moved (`gen3/README.md`); its `/health` names the version it runs.

Ten LightGBM models converted to ONNX. Each one gives the probability that a visit still open at second t, with no
contact yet, ends with a contact: quote form sent, partial email, chat contact or contact-link click. In training and
in the tests below, "still open at t" means the visit sent an event after second t. The site scores every open page with
no contact, including one left idle that sends nothing more, so measure calibration on live visits in the shadow run
before setting thresholds.

| Folder | Models | Use |
|---|---|---|
| `site/` | `live_safe_t0`, `_t15`, `_t30`, `_t60`, `_t120` | On the site. Every feature can be computed in the browser. |
| `offline/` | `full_t0` … `full_t120` | Offline only. They also need the IP country, PostHog's channel type and the visitor's earlier visits. |

## How they were trained and how good they are

- Data: the browser-clock export of 10 Dec (13 Nov – 10 Dec 09:00 UTC), robots removed. Event times come from each
  event's UUIDv7, the clock the site has, and the entry fields from the URL on the visit's first event, if present, raw
  (URL-encoded): a first event without a URL leaves them empty, even when a later pageview has one.
- Number of trees: early stopping on 6–8 Dec, fitting on 25 Nov 01:00 – 5 Dec.
- Final models: fit on 25 Nov 01:00 – 8 Dec with max(20, round(1.1 × that number)) trees requested: the floor of 20
  holds even when 1.1 × the number rounds lower, and Python's `round` takes halves to even (`train_final.py`;
  `models.json` → `periods_utc.final_fit`). A fit can save fewer trees than it was asked for, when no split improves
  the model: each model's `trees` in `models.json` is the count saved, and the training run's `lgb_models.json` gives
  both (`trees_requested`, `trees`) (CodeRabbit #321).
- Test: 9 Dec 00:00 – 10 Dec 07:00 UTC. No model was fitted on these days, but the vocabulary lists the features use
  (`frozen_vocab.json`) were counted on the whole export, these days included, so the test AUC may be a little
  optimistic. The lists take no label, only how often a code, page or campaign occurs. Retraining with lists counted
  only on the visits that start before the test days (`build_vocab.py --until`) removes this (`gen3/README.md`):
  `--until` goes by the visit's start, as the split into periods does, so a visit that starts before the cutoff counts
  whole, its codes after the cutoff too, and no test visit counts at all.

Site models on the test days:

| Moment | Visits | Contacts | AUC (95% CI) | Contact rate, top 10% by score | Contact rate, all | Mean score |
|---|---|---|---|---|---|---|
| 0 s | 2,100 | 212 | 0.724 (0.684–0.761) | 36% | 10% | 9.5% |
| 15 s | 1,376 | 208 | 0.791 (0.758–0.823) | 61% | 15% | 14.1% |
| 30 s | 1,013 | 190 | 0.827 (0.793–0.861) | 76% | 19% | 17.2% |
| 60 s | 604 | 126 | 0.823 (0.774–0.866) | 80% | 21% | 19.7% |
| 120 s | 285 | 47 | 0.823 (0.742–0.890) | 71% | 16% | 14.7% |

Offline models:

| Moment | Visits | Contacts | AUC (95% CI) | Contact rate, top 10% by score | Contact rate, all | Mean score |
|---|---|---|---|---|---|---|
| 0 s | 2,100 | 212 | 0.720 (0.683–0.759) | 36% | 10% | 9.8% |
| 15 s | 1,376 | 208 | 0.790 (0.757–0.822) | 59% | 15% | 14.0% |
| 30 s | 1,013 | 190 | 0.830 (0.794–0.862) | 76% | 19% | 17.2% |
| 60 s | 604 | 126 | 0.821 (0.773–0.864) | 82% | 21% | 19.7% |
| 120 s | 285 | 47 | 0.819 (0.740–0.884) | 75% | 16% | 13.9% |

The site models' scores run 6–11% below the real contact rate on the test visits. Use them to rank visits, or set
thresholds from the shadow run, on live visits.

Both tables count the test visits as training did: a visit whose first contact came after its 200th code (the 201st or later) kept its
frames after the contact (`models.json` → `population`). The site scores none of those frames, since it stops at the
contact.

## Input and output

- Input `features`: float32 `[N, n]`. The columns come in the order `models.json` → `models.<name>.features` gives.
  - A categorical value becomes its position in `models.<name>.categorical.<feature>`.
  - An unknown category, or a missing number, is `NaN`, which LightGBM treats as missing, as in training. So is a
    number the float32 input cannot hold (beyond ±3.4e38, an infinity among them): a width of 1e39 is no width, in
    `gen3_onnx.js` and `gen3_onnx.py` alike (CodeRabbit #321).
  - A number written as a string is read by one grammar in both adapters: a decimal number in ASCII digits, with
    ASCII spaces, tabs and line ends around it (`"390"`, `" 390 "`, `"1e3"`). Any other string is a missing number:
    `"0x186"` and `"Infinity"`, which `Number()` would read, `"3_90"` and other scripts' digits, which `float()`
    would (`tests/number_strings.json`, both runners) (CodeRabbit #321). The viewport width of a visit's static
    fields is read by the same grammar before it reaches the adapter, in `gen3_features.static_features`
    (`width_number`, where the grammar is defined, `DECIMAL_RE`) and in `gen3_tracker.js` `staticFeatures`, so
    `score_visit` takes `"3_90"` for no width, as the JavaScript scorer does (CodeRabbit #321).
- Output `probabilities`: `[N, 2]`. Column 1 is P(contact). `label` is a 0/1 cut at 0.5; do not use it.
- The features are those of `gen3_features.features_at` (Python) and `featuresAt` in `gen3_tracker.js` (browser).
  Both are in `gen3/`, one folder up, with the frozen code lists they need (`frozen_vocab.json`).
- Score at t = 0, 15, 30, 60, 120 s, and only while the visit has no contact and the page is open. A timer can run
  late, so a contact made since t ends the visit too: `snapshotAt(t).eligible` is false once the visit has any
  contact, as the site example in `gen3/README.md` uses it. A contact made before the visit's start, on another host,
  ends nothing, as in training. The read is no snapshot of one instant: a contact written in its last moments may be
  held only by the next read, and the score at t stands, as the models were trained. The cutoff is that of the
  writes: a tab writes a contact as it captures it, so such a contact came after t, unless the capture in its tab ran
  late (a page in the background) (CodeRabbit #321).

Python (`pip install numpy onnxruntime tzdata`: `gen3_features.py` reads America/New_York's time zone as it loads,
which `tzdata` gives a host without the system's, Windows or a slim container), from the repository root.
`score_visit(t, ...)` checks the codes up to second t, and refuses a code at a time that is no number (`D:nan`,
`q:inf`), and codes out of time order (`V:0 q:8 K:4`), with a `ValueError`, as the scoring service refuses them
(CodeRabbit #321). Historical scoring (an export's sequence) has two uses, with two rules (CodeRabbit #321):
- **Current eligibility, and a retrain:** a row at t is a visit that still sent an event after t (`t_exit_s > t`) and
  has no contact by t, in its sequence or in the export's `t_first_contact_s`: `gen3_features.in_training_frame`
  checks all three. An export that keeps the contact codes after the 200th, as `sql/full_visits_browser_clock.sql` does
  now, holds the contact in the sequence; one cut at 200 codes (the browser-clock export of 10 Dec, the server-time
  one) can have lost a later contact, which `t_first_contact_s` holds (`gen3_features.no_contact_by`).
- **An exact replay of the tables above:** they were counted with the rule the shipped models were trained with:
  `t_exit_s > t`, and no contact code by t in the sequence cut at 200 codes (`gen3_features.eligible_at` on that
  sequence), so a visit whose first contact came after its 200th code kept its frames after the contact. Leave
  `t_first_contact_s` out of that replay: it removes those frames, and the population is no longer the tables'.

Either way, give `score_visit` an export's sequence cut to what the tracker sends at t, `sequence_at(seq, t)` (from
`gen3_onnx`): the codes kept by t, up to the first contact. For the exact replay, give `sequence_at` the same sequence
cut at 200 codes that the rows were chosen on: given the whole one, it keeps a contact after the 200th code, and
`score_visit` leaves out a row the tables count (CodeRabbit #321, round 46). For current eligibility and a retrain,
the whole sequence, its later contact codes too. `score_visit` takes what the scoring service takes, at most
6,000 characters, and a whole visit of hundreds of contacts after its 200th code is past that; cut, the score is the
same as the whole sequence's for one the service takes (CodeRabbit #321, round 43).

A row whose `country` is blank (its IP gave none) goes to the `full` models with `"country": "unknown"`: `score_visit`
refuses a blank one, and training read the blank as `"unknown"` is read, not US (`is_us = 0`), so a replay that left
those rows out would score another population than the tables'. A written code, `"US"` or `"GB"`, goes as it is
(CodeRabbit #321, round 44).

Live scoring checks neither the exit time, which it cannot know yet, nor `t_first_contact_s`. Live, read
`snap = tracker.snapshotAt(t)` once and score only when `snap !== null && snap.eligible` (null: no visit yet),
`snap.sid` is the session posthog-js names, since a contact made after t (a timer that ran late) is in the snapshot,
not in t's codes, and `snap.at >= t + 0.1`: a read made earlier, a second into the visit say, holds only part of t's
codes. A read that fails a check is no score; a caller that reads again checks the new snapshot, all three, before it
scores it. Historical scoring needs none of these, its sequence being whole.

```python
from gen3.onnx.gen3_onnx import Gen3Onnx
# live, both inputs come from one snapshot that passed the checks above: seq is its snap.seq and static its
# snap.static, never fields of another read, which could be of another visit (CodeRabbit #321)
seq = "V:0 q:4.1 K:4.1 Fe:9.8"                              # snap.seq
static = {"start_unix": 1796585132, "site": "main", "device": "Desktop", "os": "Windows", "browser": "Chrome",
          "viewport_width": 1920, "landing_path": "/", "utm_source": "google", "utm_campaign": "", "has_gclid": 1,
          "has_msclkid": 0}                                 # snap.static, of that same snapshot
scorer = Gen3Onnx("gen3/onnx")                              # the five site models
scorer.score_visit(15, seq, static)
# {'model': 'live_safe_t15', 'eligible': True, 'p': 0.1589...}
scorer.score_visit(15, "V:0 q:4.1 D:9.8", static)           # a contact by t: not scored
# {'model': 'live_safe_t15', 'eligible': False, 'p': None}
full = Gen3Onnx("gen3/onnx", "full")                        # offline: history, country and channel type required
full.score_visit(15, seq, dict(static, country="US", channel_type="Paid Search"), {"visit_no": 1, "prior_contact": 0})
# {'model': 'full_t15', 'eligible': True, 'p': 0.1542...}
```

Browser or Node (`onnxruntime-web` or `onnxruntime-node`):

```js
// -- example --
const model = meta.models['live_safe_t15'];                          // meta = models.json
// the model's path: in a browser, the URL the site serves it at; in Node, a path the process opens, which is relative
// to its working folder, so from the repository's root it is 'gen3/onnx/site/live_safe_t15.onnx', and
// 'site/live_safe_t15.onnx' only from gen3/onnx (CodeRabbit #321)
const session = await ort.InferenceSession.create('site/live_safe_t15.onnx');
// one read of the visit once the model has loaded, so that a contact made while it loaded stops the score, and the
// features from that read, as the scoring service builds them (gen3/scoring/index.ts). The guards of gen3/README.md:
// a visit with no contact, of the session posthog-js names, and 15.1 s old when the read began, so that the second's
// codes were captured before it; a read made earlier is no score, and a later read is checked again, all three,
// before it is scored. The age does not make every tab write its codes by then: a code another tab captured by 15 s
// and wrote after the read is not in it, as the read's own limits say (above) (CodeRabbit #321). The session by
// Gen3.sameSession: the tracker keeps a UUIDv7 id in small letters, and posthog-js can name it in capitals (CodeRabbit
// #321, round 44)
const snap = tracker.snapshotAt(15);
const sameSession = () => Gen3.sameSession(snap.sid, posthog.get_session_id());
if (snap !== null && snap.eligible && sameSession() && snap.at >= 15.1) {
  const features = Gen3.featuresAt(Gen3.parseSequence(snap.seq), 15, snap.static, null, meta.vocab);
  const x = Gen3Onnx.toModelInput(features, model);
  const out = await session.run({ features: new ort.Tensor('float32', x, [1, x.length]) });
  // the session can change while the model runs: a score of the read's session is not logged in another, as the
  // site example drops a score after its request (gen3/README.md) (CodeRabbit #321)
  if (sameSession()) {
    const p = Gen3Onnx.probabilityOf(out);   // a number from 0 to 1, or an Error
  }
}
// -- end of example --
```

## Checks

- **ONNX vs LightGBM:** the largest difference is 2.8e-7 (float32 precision), on all 10,756 test rows of the ten models
  through `gen3_onnx.py` with onnxruntime, unknown categories and missing numbers included; 1.8e-7 through `gen3_onnx.js`
  with onnxruntime-web on the test fixture.
- **End to end:** the same 10,756 rows went from the export's sequence and first-event fields through
  `Gen3Onnx.score_visit` to a score; the largest difference from the training pipeline is 2.8e-7.
- **Rerun:** `python -I gen3/onnx/tests/test_python.py` and `node gen3/onnx/tests/test_js.js`, on 50 rows per model
  (CI's `gen3` job runs both). `test_python.py` also takes one made-up visit through `score_visit` from end to end, against
  the probability in `tests/end_to_end.json`.
- **Which LightGBM models:** each model's `lightgbm_sha256` in `models.json` is the sha256 of the LightGBM text model
  it was converted from, the one in `gen3/models/lightgbm.tar.gz` (`test_python.py` checks it). A retrain writes it to
  `lgb_models.json` and the conversion copies it here; `tests/make_fixture.py` then takes test rows only from those
  models, so a fixture it makes holds no rows of another run. It first checks that each model in `models.json` lays
  out its inputs as the run's (`lgb_models.json`): the features in order, and the levels of each categorical one in
  order; a conversion that left one out kept the hash, and it writes nothing then (CodeRabbit #321). Make the fixture
  again with every retrain, once the
  vocabulary in `models.json` is final. `tests/fixture.json` names, beside its rows, the LightGBM model each model's
  rows were scored with (`lightgbm_sha256`: for each of the ten models, the sha256 its test rows were checked against)
  and the vocabulary their features were built with (`vocab_sha256`: the sha256 of the lists `dyn_codes`,
  `landing_top` and `campaign_top`, the rest of the vocabulary aside). `test_python.py` refuses a fixture whose ten
  pins are not the archive's, or whose vocabulary is not `models.json`'s, however close the probabilities on its rows
  come out; `test_js.js` reads the rows alone and checks neither, so an old fixture passes it wherever the new models
  give its rows the same probabilities within the tests' tolerance (CodeRabbit #321). `make_fixture.py` then writes
  `tests/end_to_end.json` (`tests/make_end_to_end.py`, which also runs alone): the probability the text models in
  `lightgbm.tar.gz` give the made-up visit, with the sha256 of each model that gave one. `test_python.py` refuses a
  case whose model is no longer the one the archive holds, even when its probability comes out the same. The cases
  use three models (`full_t15`, `live_safe_t15`, `live_safe_t30`), so this check covers those three: a retrain that
  changes only another model leaves those three checks passing. The file still fails beside a `fixture.json` made
  again, which it no longer names (its `fixture_sha256`, below) (CodeRabbit #321, round 50). Make both again with
  every retrain; run alone,
  `make_end_to_end.py` stops, writing nothing, beside a `fixture.json` whose pins or vocabulary are not the bundle's.
  Both scripts move their files under one lock (`tests/.make_fixture.lock`) and, under it, check that `models.json`
  and the archive are still those they read: a run that read an older bundle stops without writing, so it never
  replaces a newer run's files (CodeRabbit #321).

## The site computes the training features

- The models are trained on the browser-clock export, so the features `gen3_tracker.js` computes on the site are the
  ones they were trained on: 31 visits pulled fresh from PostHog gave the same sequence and visit start in tracker,
  Python and export, and the same first-event fields read from the events (UTM source and campaign, landing path,
  gclid and msclkid). The site field matched too, but it checks the export's fallback, not the events' own hosts:
  that sample has no host per event, and `tests/parity_data.py` gives each event its entry URL's host. Device, OS,
  browser and viewport width come from the export in that sample, so they are not checked against PostHog either.
  14,667 of 14,667 feature vectors were identical in JS and Python.
- Those checks compare the tracker, Python and the export with each other. They do not cover one difference from the
  models' training data: the tracker and the export now keep the contact codes after the 200th code, and the models
  were trained on sequences cut at 200. For a visit whose first contact comes after its 200th code (the 201st or later), the site stops scoring
  at the contact, while training kept its frames after it (`gen3/README.md`). The frames the site does score have the
  same features either way.
- Against the models trained on server time, on the same test visits, no paired AUC difference is significant: every
  95% interval includes 0, the widest being −0.016 to +0.018 at 120 s. That does not show the two are equally
  accurate; intervals this wide leave room for a difference of about 0.02 either way.
- Before acting on scores, run them in shadow mode: log them, take no action, compare with outcomes, set thresholds,
  and check `gen3/sql/live_parity_monitor.sql`.

Internal use only.
