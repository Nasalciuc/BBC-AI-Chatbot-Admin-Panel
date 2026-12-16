# bbc-gen3-scoring

Scores a site visit at second t (0, 15, 30, 60, 120) with the gen-3 contact models: the probability that the visit ends
with a contact (quote form, partial email, chat contact, contact-link click). Its folder builds alone: `gen3_tracker.js`,
`gen3_onnx.js` and `models/` are copies of `gen3/gen3_tracker.js`, `gen3/onnx/gen3_onnx.js` and the site models in
`gen3/onnx/site/`, and `check_service.py` (CI's `gen3` job) fails when one differs: the two scripts and each model file
byte for byte, and `models/models.json` field by field against `gen3/onnx/models.json`, every field it holds (the
version, the vocabulary, the population note, the periods, ...) and every field of each of its five models but the path
of the model's file, which is this folder's own. Railway still builds it from the branch `gen3-scoring`.

## API

```
POST /score   {"t": 15, "seq": snap.seq, "static": snap.static}      // snap = tracker.snapshotAt(15): one read, sent
                                                                     // only when snap !== null && snap.eligible, while
                                                                     // snap.sid is the session posthog-js names, and
                                                                     // once snap.at >= 15.1
           -> {"model": "live_safe_t15", "eligible": true, "p": 0.43, "version": "gen3-bc-2026-12-10"}
GET  /health  -> {"ok": true, "version": ..., "models": [...]}
```

- `eligible: false` (and `p: null`) when the visit already has a contact by t. The service sees the codes by t alone,
  and so does `snap.seq`, the sequence the page sends: a contact made since (a timer that ran late; at t = 15, one at
  15.06 s, which rounds to 15.1) is not in it. The snapshot's `eligible` reads every code of the read, that contact
  too, and is then false, so the page checks it before it sends (CodeRabbit #321). `eligible` holds every contact
  written before its read's last look at that contact's row; one written in the read's last moments the next read
  holds, and the score at t stands, as the models were trained. The cutoff is that of the writes: a tab writes a
  contact as it captures it, so such a contact came after t, unless the capture in its tab ran late (a page in the
  background) (CodeRabbit #321).
- `seq` is read as the tracker keeps a sequence: past the 200th code only the contact codes count, so a 201st code
  that is no contact changes no score, while a contact still ends eligibility, the 201st code or a later one (`D:10`
  past the 200th scored at 15 s gives `eligible: false`) (CodeRabbit #321, round 51). The shipped models were trained
  on sequences cut at 200 codes, before training also read a later contact: for a visit whose first contact comes
  after its 200th code, their training and their test results kept the frames after that contact, which the service
  never scores (`models/models.json`, `population`) (CodeRabbit #321).
- 400 when the body is no JSON in UTF-8 (a byte that is no UTF-8 is refused, not read as U+FFFD), `t` is not one of the five numbers, `seq` is not text (`""` for a visit with no codes yet), its times go
  back, or a field of `static` has the wrong type (a click-id flag other than 0, 1 or a Boolean among them, and a `start_unix` that is no whole number of seconds: the
  browser and the export send whole seconds, and the hour of a fraction could differ from the Python reference's) (CodeRabbit #321); 413 for a body over 20,000 bytes, chunked or not, and a body of 20,000 bytes is read. Both are counted
  as `bad_request` on `/health`, with one exception: a request whose `Content-Length` is over 80,000 bytes gets its 413
  from Bun itself (`maxRequestBodySize`), before the service sees it, so `/health` does not count it. A request whose
  `Content-Length` says more than 20,000 bytes, up to 80,000, gets the service's 413 before a byte of its body is read.
  One that sends no length, a chunked body, gets it once its 20,001st byte is read, the rest never read: read whole
  first, such a body was taken up to 80,000 bytes (CodeRabbit #321, rounds 49 and 52). So a chunked body that grows
  past 80,000 bytes gets the service's 413 too, and is counted. Past 80,000 bytes Bun closes the connection without
  reading the rest, so a client still sending may see it closed instead of the 413.
- CORS only for the origins in `ALLOWED_ORIGINS` (default: buybusinessclass.com and businessclass-tickets.com, with and without www).
- Request bodies are neither logged nor stored. The request carries event codes, their times and only the entry fields
  the site models read: start time, site, device, OS, browser, viewport, whether the link had a gclid or msclkid, and
  the first page's UTM source, UTM campaign and path. The timezone and every other field stay in the page. The last
  three are copied from the link the visitor came by, so they can carry whatever a link put there, personal data included.
  They are screened twice. The tracker screens them before it stores them in the browser (`keptEntry`): a value that
  looks like personal data is stored as the stand-in below, listed in the vocabulary or not, and no other parameter of
  the link is stored. `visitStatic()` and `scoringStatic()` are both made from these stored fields, so neither gives
  the link's own value back. Then
  `scoringStatic()` sends them only as values the models know: a source among `site_sources`, a campaign among
  `campaign_top`, a path among `landing_top` (each shorter than the export keeps of it, 80 and 120 characters, since the
  rest of a longer one is not known), and otherwise `#unlisted` or a stand-in of the path's group
  (`/lp/#unlisted`, `/flight/#unlisted`, ...). A stand-in holds `#`, which no value read from a URL holds, so no
  vocabulary lists one. The models read these exactly as the raw values (`tests/test_js_vs_python.js` checks it on
  every parity visit, on links with an email in each field, and with a vocabulary that lists `/lp/` or a campaign
  `unlisted`), and nothing else a link wrote leaves the page.
  `visitStatic()` is the stored form, screened but not cut to the vocabulary, for the tracker's own checks; do not send
  it.

## Inside

- `gen3_tracker.js`: the feature code the site runs (`featuresAt`), checked equal to the training code on 14,646 feature vectors.
- `gen3_onnx.js`: turns the feature object into the model input.
- `package.json` is `"type": "commonjs"`, so Node loads both copies with `require`, as it loads the repository's
  (`tests/test_js_vs_python.js` loads these two), and Bun runs `index.ts` as a module all the same.
- `models/`: the five site models (`live_safe`) as ONNX, and `models.json` with their feature order, category codes and test results.
- The models were trained on the browser-clock export (event times from each event's UUIDv7, the clock the site uses), visits of
  25 Nov - 8 Dec 2026, and tested on 9 Dec 00:00 - 10 Dec 07:00 UTC: AUC 0.724 / 0.791 / 0.827 / 0.823 / 0.823 at 0 / 15 / 30 / 60 / 120 s.
  These test days were not fully held out: no model was fitted on them, but the vocabulary lists the features use were
  counted on the whole export, those days included, so these AUCs may be a little optimistic (`gen3/onnx/README.md`,
  Test; `models.json` → `periods_utc.test` says so too) (CodeRabbit #321).
  The features the site sends are the ones the models were trained on.

## Run

```
bun install && PORT=3000 bun index.ts
```

Railway builds the `Dockerfile`, health check `/health`, region US East. The image pins Bun 1.4.5, the release with
the security fixes of its HTTP server (`Bun.serve` and HTTP/1.1 among them), the version CI checks the service on
(`bun-version` in `.github/workflows/tests.yml`, the body limits of `check_service.py` too, chunked or not), and
`check_local.sh` refuses to run on another: change both together, as `test_health_probe.py` fails while they
differ (CodeRabbit #321). It reads the workflow's pin with a YAML parser, as the whole value GitHub passes to the step
(`pyyaml==6.0.3`, which CI's gen3 job installs beside onnxruntime) (CodeRabbit #321). To run that test elsewhere,
install it for the Python that runs the test isolated, in a virtual environment of its own: `python3 -m venv
/tmp/gen3-venv && /tmp/gen3-venv/bin/python -m pip install pyyaml==6.0.3`, then `/tmp/gen3-venv/bin/python -I
gen3/scoring/test_health_probe.py`; a pip that installs into the user's site puts it where `python -I` never looks
(CodeRabbit #321). Requests are served concurrently, yet with onnxruntime-web 1.31.1 no inference starts
while another runs: a build that counted them saw at most one in flight over 1,000 requests sent 64 at a time, all
scored (measured once, on Bun 1.4.4, not in CI).
The check sends 40 at once and wants each scored as alone, which a later version of either must keep. It reports how
many of the 40 answers alone no other request has, as a mix-up shows only between requests whose answers differ; a
model set is not refused for scores that differ less (CodeRabbit #321). To update the
models after a retrain, first update the bundle as its own procedure says (`gen3/onnx/README.md`, Checks, "Which
LightGBM models"): the run's LightGBM models in `gen3/models/lightgbm.tar.gz` and `gen3/models/models.json`, the
converted bundle in `gen3/onnx/` and `gen3/frozen_vocab.json`, and the fixtures made again
(`gen3/onnx/tests/make_fixture.py`, which writes `end_to_end.json` too). `gen3/onnx/tests/test_python.py` compares the
ONNX models' `lightgbm_sha256` pins with that archive, so a bundle whose pins changed beside the old archive fails it,
however well the service's copies below agree (CodeRabbit #321, round 49). A repackaging keeps the archive and the
fixtures only when the pins, the vocabulary's fingerprint and the models' layout fingerprints the fixtures name are all
unchanged: `test_python.py` checks each apart, so a new `campaign_top` beside the same LightGBM files fails it. If any
differs, make the fixtures again as above (CodeRabbit #321, round 50). Then copy the five site models here and update
this folder's
`models/models.json`, and copy `gen3/onnx/gen3_onnx.js` over this folder's `gen3_onnx.js` (`gen3/scoring/gen3_onnx.js`)
when the new bundle changes it (`check_service.py` compares the two byte for byte; a bundle that brings new models
alone keeps the adapter) (CodeRabbit #321), and copy `gen3/gen3_tracker.js` over this folder's `gen3_tracker.js`
whenever it changed, a model update or not (`check_service.py` compares those two byte for byte too) (CodeRabbit #321,
round 51), and run `check_service.py` against the service started from this folder. The bundle's
`gen3/onnx/models.json` is no copy for here: it also indexes the five offline models, and its paths are the bundle's
(`site/live_safe_t15.onnx`), so a copy would send `index.ts` to files this folder has not. Copy
`gen3/onnx/site/live_safe_t{0,15,30,60,120}.onnx` to
`models/` under the same names. In `models/models.json`, give each field it holds (`version`, `vocab`, `trained_on`,
`periods_utc`, `timing`, `label`, `population`) the bundle's value, and in each of its five `live_safe_t*` entries
each field but `file` (`moment_s`, `features`, `categorical`, `trees`, `test_9_10_dec`) the value of the bundle's entry
of that name; `file` stays this folder's own (`models/live_safe_t15.onnx`), the one path the image holds a model at
(`COPY models ./models`), and `check_service.py` refuses any other: one that led out of the folder had the check
compare the checkout's file with itself, a file the image has not (CodeRabbit #321). `check_service.py` checks the
result: each model file byte for byte the bundle's of the same model, each of those fields the bundle's, each
required on both
sides, so a manifest without the population note or a model's test results fails as a changed one does
(CodeRabbit #321), the five site models
named in `models/models.json` itself, every one, since a service elsewhere answers `/health` for its own bundle, not
this folder's (CodeRabbit #321), and the five models on `/health` (CodeRabbit #321). `check_local.sh` does it as CI
does: it starts the service on a port the system picks (`PORT=0`), bound to 127.0.0.1 alone (`GEN3_HOST`, which only
this launch sets: unset, as deployed, the service binds as Bun does by default) (CodeRabbit #321), reads the port it
bound from its startup line, runs the check (with no proxy for it) only once that
process answers `/health` there (and stops if it exits first, also once its port has answered, as another process
could have taken the port it left (CodeRabbit #321), each with a message of its own, so a run shows which one stopped
it (CodeRabbit #321), or once a minute has passed, `HEALTH_WAIT` seconds, a
finite number above 0, checked before anything starts (CodeRabbit #321): each
request is cut to the time left, and an answer after that does not count), fails the run when that process is gone
once the check's result is in, whatever the check found, as another process could have answered in its place
(CodeRabbit #321), and stops it after. `SCORING_LOG`, when set, names the file the service's output is written to as
the run ends; a folder of that name, or one that cannot be written, puts the end of the output on stderr instead
(CodeRabbit #321). Each request is made
by `health_probe.py`, which records the time its answer was read in full in its own process, on the deadline's clock:
an answer counts once that time is recorded by the deadline, so one sent at once counts, one sent 0.1 s after the
deadline does not, and one whose read the timer cuts off before its time is recorded counts as none, however close to
the deadline its last byte came; the timer's signal in the probe's own handling of the timer is caught like any other
(`test_health_probe.py`, in CI) (CodeRabbit #321). The check itself is Python: `check_service.py` imports numpy and onnxruntime (through
`gen3_onnx.py`), so install them first, in the Python that `python3` names, with pip run by that same Python (the
versions CI installs). That Python must be one `onnxruntime==1.29.0` has a wheel for, as it publishes no source to
build from: CPython 3.12, 3.13 or 3.14 (`numpy==2.5.3` needs 3.12 or later, and the onnxruntime wheels stop at 3.14),
on Linux on x86-64 or ARM64 (glibc 2.28 or later) or on macOS 14 or later on Apple silicon. It has none for an Intel
Mac, where pip stops before the check starts. CI runs 3.13 on Linux x86-64; on a machine with no such wheel, run the
check on Linux (a container or a VM will do) with Python 3.13 (CodeRabbit #321). Make the virtual environment with
such a Python, which `python3` then names inside it (CodeRabbit #321). `check_local.sh` runs it with `python3 -I`,
which leaves out user site-packages: a `pip install --user` is not seen, while a virtual environment's packages are
(CodeRabbit #321). `tzdata` gives the time zones `gen3_features.py` reads as it loads (America/New_York) where the
system has none, a slim container among them, where the check stopped before it started; it is not pinned, so the
newest zone rules come with it (CodeRabbit #321, round 48):

```
python3.13 -m venv .venv && . .venv/bin/activate   # 3.12-3.14 on Linux or an Apple silicon Mac (above)
python3 -m pip install numpy==2.5.3 onnxruntime==1.29.0 tzdata
bun install && bash check_local.sh
```
