# gen3: the contact model

The gen-3 contact model's features, computed the same way in training and on the live site. The model reads event
codes such as `q`, `K` and `Fe`, the visit's first-event fields, and the time of each code. These are defined in
`gen3_features.py`, the training and reference implementation, and ported line by line to `gen3_tracker.js`, the
serving one: the browser runs it, and the scoring service computes the features with its copy of it,
`scoring/gen3_tracker.js` (CodeRabbit #321). A change to a feature goes into both files, and into that copy. Tests
check both against each other and against what PostHog stores.

**Status (10 Dec 2026):**
- The code is ready, and the checks below pass as their rows say. One row is a measure from before its rule was made
  stricter, not a pass of the current test: the encoder against server-time timing (`tests/test_posthog_parity.py`)
  was measured while it let codes of one tenth of a second come in any order, and has not been rerun on the
  server-time export since. The two-tab check in the supported browsers (Going live, step 3) is not done yet.
- `frozen_vocab.json` and `models/` now come from the **browser-clock export** of 10 Dec (`full_visits_browser_clock.csv.gz`,
  56,362 visits, 13 Nov – 10 Dec 09:00 UTC), so the features the site computes are the ones the models were trained on.
- The five live_safe models of `gen3-bc-2026-12-10` are what `gen3/scoring` serves. The service on Railway still builds
  from the branch `gen3-scoring` until it is moved (below): its `/health` names the version it runs. Nothing calls it yet.
- Naming: in PostHog, `bbc_gen3_full_visits` (and `_p0`, `_p1`) version 1 (to 8 Dec) and version 2 (to 10 Dec 09:00, made
  10 Dec) both run the **server-time** query. The browser-clock export was run from `sql/full_visits_browser_clock.sql`
  without changing the endpoints; as an endpoint it would be version 3.

## In this repository

| Folder | What |
|---|---|
| `gen3/` | The features (Python and browser), the SQL, the parity sample, training and its tests: this README |
| `gen3/onnx/` | The ten models as ONNX: `site/` (live_safe, what the site's scores come from) and `offline/` (full); `onnx/README.md` |
| `gen3/scoring/` | The scoring service (Bun + onnxruntime-web); Railway builds it from the branch `gen3-scoring` until it is moved; `scoring/README.md` |

- The service folder builds alone, so it keeps its own copies of `gen3_tracker.js`, `onnx/gen3_onnx.js` and the five
  site models. `scoring/check_service.py` fails if a copy differs from the one here, then scores the 31 parity visits
  through the running service, compares each score with `onnx/gen3_onnx.py`, and checks that wrong input gets 400 and a
  big body is refused: a body over 20,000 bytes gets 413; one over 80,000 bytes gets 413 from Bun, or, as timing
  decides, the connection closed (a reset or a broken pipe) while it is still being sent. Either is a refusal, and the
  check tells who refused by the `bad_request` count on `/health`: a `Content-Length` over 80,000 is not counted (Bun
  refuses it before the service sees it), a chunked body that grows past it is (scoring/README.md, API).
- CI's `gen3` job runs the checks that need no export: the event codes, the Python and browser features on the 31
  parity visits, ONNX against LightGBM in both runtimes, and the service.
- A score is the `gen3_scored` event of the contract (`contracts/events/registry.json`), and a request for one that
  failed the `gen3_score_failed` event (no answer, an HTTP status other than 2xx, or an answer that is no score, the
  answer and its body within 10 s), so an outage of the service shows apart from visits it finds not eligible, which
  log nothing (CodeRabbit #321). The site sends them to PostHog once the tracker is in (Going live, step 3), and the
  engine's `/e` takes them with their props, so the scores reach ClickHouse beside the events once the site sends to
  the engine.
- Railway still builds the service from the branch `gen3-scoring`; moving it to `gen3/scoring` of `master` is a change on
  Railway, made only with the owner's OK. That branch lacks the service's input checks made here (400, 413); they reach
  Railway with the move. The tracker's fixes (a contact after the 200th code, events seen twice, failed storage writes)
  are for the page that runs `gen3_tracker.js`.

## Why the browser clock

Measured on all 10,809 site visits of 4–7 Dec, with read-only PostHog queries:

| Gap between the browser and the server-time export | Size | Fix in the browser-clock export |
|---|---|---|
| **Clock.** The server-time export times codes with PostHog `timestamp`, which PostHog shifts per request by network delay. The browser cannot know the shift. | 78% of codes in the first 120 s land on a different tenth of a second. The feature vector differs for 29% of visits at 0 s and for 66–72% from 15 s on. On a sample of 207 visits, live_safe scores moved by a mean of 0.0006–0.005, by more than 0.01 for 1–11% of visits, and by up to 0.29. | Time comes from the event uuid. posthog-js makes every id a UUIDv7 at capture, and its first 48 bits are the browser clock in ms. PostHog stores it unchanged, so browser and export read the same number. All events checked were UUIDv7. |
| **Tabs.** A visit is a PostHog session, which spans tabs. A per-tab tracker misses the other tabs' events. | Codes from a second tab appear by 15 s in 2.4% of visits, by 60 s in 6.6%, by 120 s in 10.2%, and in 14.3% overall. No visit spans both domains. | The tracker keeps one localStorage key per tab and merges them on read, beside rows of its own: each session's own row, which names the session's tabs, so that a read takes each tab's row by its key whatever the listing of the keys gives; a mark that the session's own row was written (`!born`), which stays until the session's other rows go, so that a row removed when a contact could not be written is never written anew; a mark that a tab's row of the session was stored in full (`!pub`), so that a session whose every row gave way to the value below stays the newer once published, and one never published leaves the older session readable; a row per contact code the session has, holding that code's earliest contact made at or after a start its tab knew (an earlier one is not replaced by a later one; two tabs writing the row at once can leave the later, Open decisions), written before the tab's row and read by its key, so that a contact is read whatever the session's own row names (two tabs can write that row at once, the later with an older copy) and whatever the listing gives, and ends eligibility whatever start the read finds; a row per tab for a contact it made before every start it knew (on another host, `!early:<window>`), which only that tab writes, so that no contact takes the place of a later one in a code's row or in another tab's; and 4,096 characters of room for a row that must be written when the storage is full. It lists localStorage's keys in one step (`Object.keys`), so a read never misses a row there throughout it, whatever another tab writes meanwhile; and a tab whose contact cannot be written gives its own key a value that is no row, which only it writes, so no read takes its older row, without the contact, nor the visit without the tab: in the space the storage has, in the room kept, or, with no space, in the space the session's own row leaves once given the value in place (a write that always fits, over which no tab writes that row again), also when the contact is the tab's first event, or over another tab's stored row of the session, which that tab then leaves as it is; when no tab's key can take it, the session's own row keeps the value (CodeRabbit #321); the value withholds its own session's visit alone, so an older session stays readable beside it, and a session is newer for it only once a tab's row of it was stored in full (its `!pub` mark, or the value written over that row, `1`, where it is `0` over no stored row); an older session's rows go only once a row of the new session is stored in full, never beside that value; a read looks at the session's own row and its tabs' rows once more after the contact rows; and between session ids that are not both UUIDv7, no session is the newer, in the events a tab keeps as in the session a read chooses. All of this is shown in the tests' stand-ins for the storage (`tests/test_js_vs_python.js`), which play the tabs' writes in a set order: how one tab's write reaches another is the browser's, which the HTML standard leaves unspecified, so whether a contact in one tab ends another tab's scores in time is shown only by the two-tab check in each supported browser (Going live, step 3). |
| **Entry fields.** The server-time export reads utm/landing from PostHog's sessions table. | It matched the first URL in 31 of 31 sampled visits, but nothing guarantees it. | They are read from the first event's `$current_url` with `extractURLParameter`/`path`. The JS mirrors those functions; values stay URL-encoded (`google+`, `USA-Europe%20(Cities)`). A tab keeps only the entry fields, read once and kept as values (`keptEntry`): no other parameter, no click id's value, no fragment as a field of its own, and a field that looks like personal data only as the stand-in `scoringStatic` sends for it (`#unlisted`, or its path group's). The path is ClickHouse's `path()`, as the export gives it (`urlPath`): with no path before them, it starts at the first `/` of a query or a fragment, so `https://a.com#/lp/europe` and `https://a.com?next=/lp/europe` both give `landing_path` `/lp/europe`, read from that text, and kept as the export kept it (CodeRabbit #321). |
| Server-side events | None. Every event type in site sessions comes from posthog-js (`$lib = web`). | nothing needed |

## Checks

| Check | Result |
|---|---|
| Encoder + server-time timing vs raw PostHog events (`tests/test_posthog_parity.py`) | 31 of 31 visits identical (412 events, 320 codes), measured when the test let codes of one tenth of a second come in any order; it now allows that only within one millisecond, and has not been rerun on the server-time export since |
| `gen3_features.Visit` vs the browser-clock query on the same visits (`tests/test_browser_clock_parity.py`) | sequence 31/31 in order, visit start 31/31, first-event fields 31/31 (device, OS, browser and viewport are copied from the query's values into the events of this sample, so they are reported, not compared; a new raw sample holds them per event, and they are read from there: `tests/parity_data.py`); a file of one row per visit that holds a visit twice is refused; on a made-up raw sample with each event's host (two visits), the same hosts load the same visits, an event on another host does not start its visit, two rows of one millisecond and event are refused on different hosts and loaded on the same, and a visit with an empty entry URL loads only with the host column |
| `gen3_tracker.js` vs the browser-clock query (`tests/test_js_vs_python.js`) | 31/31 in order; the same string as Python 31/31; the same events spread over 3 tabs give the same result 31/31; on made-up visits, a contact after the 200th code, 250 codes before the start, codes delivered out of order, codes of a tab whose visit another tab started, in either delivery order, a session another tab started, a newer session another tab stored while this tab's rows of the old one stayed in its memory, also while its posthog-js names the old one, a late event of the old session in the tab still on it, also when the old session's own row never named that tab, a new session whose rows cannot be stored (the old one's stay until they can), session ids that are not UUIDv7 (no session retires another's rows, nor keeps a newer UUIDv7 session from replacing the one posthog-js names), a storage too full for two sessions' rows (the new session's tab frees the room the tracker keeps for its first row and writes the row there, and the old rows go only once it is written; with no room kept, a row bigger than the room, a storage that takes no new value, or another tab taking the freed room at once, every old row stays as it was; a contact the old session's tab writes at any call of the rotation stays read; a tab writes only its own key, so a row another tab kept in memory hides no newer session; a reader in another tab meanwhile sees the old visit whole or the new one, also when the rotation runs through the read itself, at any of its storage calls, with the keys listed oldest or newest first), a listing that misses a tab's row and still looks whole (the session's own row names the tab, whose row is read by its key: the visit keeps its codes and its contact, also beside a contact before the start, which ends nothing and is kept in the session's early row; a contact before the start of the same code as a later one, written after it, beside a listing that misses the later one's row (the later one stays in its code's row: not eligible); a contact whose tab's row was never stored, made before the start the read finds (not eligible); a listing by key(i) that misses a row without a contact, in a Web Storage object (the visit whole, from the one-step listing; with `length` leaving the row out too, no visit); a session's own row written back from a copy read before a contact that could not be written (no visit, until the tab's row with the contact is written); two tabs' contacts before any start they knew, the later one's row never stored, in either order (not eligible); a row key(i) misses named at the next event, from the one-step listing; a session's own row not written again while a contact is only in a tab's memory (no visit); with an older copy of that row written over the one that names the tab, the contact is read from its own row, and the tab's codes come back at any tab's next event, the tab closed or not), a session's own row that cannot take a new name (it stays as it was, and the other tabs read the visit as before), that is no row (no visit, until a tab writes it again, naming the tabs whose rows it meets), or that is stored alone, without its tab's row (no visit moved on), a tab it names whose row was never stored (the visit as stored, also once that tab is closed), a contact row that cannot be written (no visit) or read (no visit), also as a tab's first event beside a copy of the session's own row written back (no visit, or the contact read), an older session's rows beside a key that holds no row (kept), and a read of that session and its next event (kept), a contact beside a row of a session whose id is no UUIDv7 (kept), a contact that cannot be written during a read's last pass over the contact rows (no visit), a value that is no row written over another tab's row when its own key has no space (no visit, then and after that tab's next event), an older session's rows removed its own row first, rows that are no rows (a code that is no pair, or whose id is no UUIDv7 in lower case: no visit, and no error), failed storage writes, a tab's own row that cannot be read (its events wait, the row stored kept as it is, and are recorded at the tab's next event or at its next score's read), a contact's row that cannot be read (no visit), an early row past its 50 contacts (no visit when the one it left out comes after the start), a contact before the start whose early row cannot be written (kept in its tab's row, placed against the start the read finds), events forwarded without a window id (one key per tracker), a session's own row removed by another tab, not written again by a tab it named, fields from the first event alone (a start without a URL, an empty viewport width read as none), the width of the static fields read by the one grammar of the ONNX adapters (43 strings), a start that comes after a tab left out codes of the visit (no visit to score), the URL a tab keeps (the entry fields as values, a '?' in the source changing no field, personal data only as stand-ins); `snapshotAt` (its session, the start it found, logged for the monitor to read the stored codes from, a visit that started after the read began (none), and the monitor's rebuild when other tabs capture two codes during the read, at any two points of it, with the tabs' rows met in any order, a contact among them always ending eligibility, and in the millisecond the read began); `scoringStatic` with a vocabulary that lists the old stand-ins, or values that look like personal data (never sent); the rule for those values, against Python's on every value `tests/make_fixtures.py` lists, some encoded more than once, a phone number with its area code in brackets, an email address with a '+' before its '@' and one whose domain is an IP address in brackets among them |
| JS vs Python feature vectors, on the browser-clock export (`tests/make_fixtures.py`) | 14,667 of 14,667 (3,000 visits at each moment they are scored, every key); in CI, without the export, 7 made-up visits at the features' edges (a code exactly 10 s before t, a code at t and one after it, the US Eastern hour at midnight and at both daylight-saving changes, values outside the vocabulary, a link carrying personal data) |
| Models: export fields → `Gen3Onnx.score_visit` (gen3-models-onnx) vs the training pipeline | 10,756 test rows of the ten models, largest difference 2.8e-7; in CI, one made-up visit against the probability the shipped LightGBM text models give it (`onnx/tests/end_to_end.json`, refused when written from other models) |
| Scoring service (Bun) vs `Gen3Onnx.score_visit` | 1,219 scores on 250 test visits, difference 0; in CI, 40 different requests at once each scored as alone, a sequence past its 200th code read as the tracker keeps one, a width the float32 input cannot hold (1e39) scored as a missing width, as in Python, a score that is no number from 0 to 1 a failure, and each model file the service loads, by its `models.json`, the repository's byte for byte (`scoring/check_service.py`) |
| Rounding | all 1,000 ties from 0.05 s to 99.95 s as ClickHouse returns them (half to even) |
| URL functions | 16 cases as HogQL `extractURLParameter` and `path` return them |
| Event codes | 72 unit cases (`tests/test_encode_event.py`), the site's events of 21 Dec 2026 among them: no codes, so the sequences are as before |

## How it works

```
posthog-js ──before_send──▶ gen3_tracker.js ──featuresAt(t)──▶ model ──▶ action at second t
                             codes, UUIDv7 time, all tabs             │
                                                                      └─ posthog.capture('gen3_scored', {gen3_t, gen3_seq, ...})
PostHog events ──sql/full_visits_browser_clock.sql──▶ export ──build_vocab.py, train_final.py──▶ models/ ──▶ ONNX ──▶ scoring service
                └─sql/live_parity_monitor.sql (daily): gen3_seq vs the stored visit ──▶ identical_pct
```

Definition of a visit in the browser-clock export, the same in SQL, Python and JS:
- The visit is the PostHog session. It starts at its earliest event (smallest uuid) on a `businessclass` host, of any kind.
- Device, OS, browser, viewport, timezone, host and entry URL come from that first event, the only one the page has at
  second 0: a field it lacks stays empty, even when a later event has it. (Until 10 Dec the export took each field from
  the earliest event that had it; over the 56,362 visits of the 10 Dec export the two rules give the same value for
  every field, so the models were trained on exactly these.)
- Codes come from `event_codes.md`. They are ordered by uuid: by browser time, then, within one millisecond, by capture
  order in one tab; between two tabs the rest of the uuid breaks the tie, the same way every time, not by capture order,
  and can decide which of two such codes is the 200th (CodeRabbit #321). They are counted from the start, and only the first 200 are kept, plus the contact codes (D, U, H, O) that come after them: a contact after the 200th code still ends the visit's eligibility. The models in `models/` and `onnx/` were trained before that rule, on sequences cut at 200; for visits whose first contact comes after their 200th code (the 201st or later), training also kept the frames after the contact.
- Each code's time is `round((uuid_ms − start_ms) / 1000, 1)`, with ties to even.
- Events without a UUIDv7 id are left out, and so are the site's own `gen3_*` events.

Features at second t (`features_at`): see `event_codes.md` and `gen3_features.py`. **live_safe** drops `channel_type`,
`is_us`, visitor history and `n_Cf`/`n_Co`. On the server-time export it gave up about 0.011 AUC at 0 s (CI −0.017…−0.005). From 15 s on, the difference had a confidence interval that includes zero:

| Test AUC, 4–7 Dec | 0 s | 15 s | 30 s | 60 s | 120 s |
|---|---|---|---|---|---|
| full | 0.741 | 0.785 | 0.812 | 0.837 | 0.809 |
| live_safe | 0.731 | 0.781 | 0.809 | 0.837 | 0.811 |

Hyperparameter search gave no gain over these settings.

Out-of-time check on 9 Dec 00:00 – 10 Dec 07:00 UTC (2,244 visits no model was fitted on; the vocabulary lists were
counted with them): live_safe AUC 0.711 / 0.787 / 0.808 / 0.810 / 0.821,
within the 95% intervals of the 4–7 Dec values. Retraining on 25 Nov – 7 Dec (twice the data, early stop on 8 Dec) gave
+0.006 / −0.001 / +0.006 / +0.005 / +0.009, none significant: no sign that the data volume is the limit. Between the 9 Dec and
10 Dec server-time exports, 901 old visits changed their sequence (same codes, other times), another sign that PostHog
`timestamp` is not a stable clock.

**The models in `models/`** (`train_final.py`, browser-clock export): trees chosen by early stopping on 6–8 Dec, final fit
on 25 Nov 01:00 – 8 Dec, test 9 Dec 00:00 – 10 Dec 07:00 UTC.

| Test AUC, 9–10 Dec | 0 s | 15 s | 30 s | 60 s | 120 s |
|---|---|---|---|---|---|
| live_safe, browser clock (`models/`) | 0.724 | 0.791 | 0.827 | 0.823 | 0.823 |
| full, browser clock | 0.720 | 0.790 | 0.830 | 0.821 | 0.819 |
| live_safe, server time, trained the same way | 0.721 | 0.787 | 0.825 | 0.826 | 0.823 |
| Test visits (browser clock) | 2,100 | 1,376 | 1,013 | 604 | 285 |

On the same visits, none of the 95% intervals of the browser-clock minus server-time differences excludes 0 (the
widest, −0.016 to +0.018, at 120 s): no difference was detected, but these test sets cannot rule out a loss of up to
that size, and no margin of equal accuracy was set. What the browser clock does give is event times on the clock the
live read keeps, so no server-time shift stands between them: it does not make the live features equal to the
training ones, as a code captured in another tab can still be missing from the read (Tabs, above; CodeRabbit #321,
round 52). The live_safe
scores run 6–11% below the observed contact rate; in the top 10% by score at 30 s, 76% of visits made a contact, against 19% overall.

## On the site

Consent comes first: the site loads this script only once the visitor has consented to analytics, by its own consent
check (the consent manager's analytics category), never before. `posthog.init` captures the visit, `gen3.onEvent` writes
its codes to localStorage, and `scoreWhenDue` sends its features to the scoring service; none of them runs before that
consent (CodeRabbit #321, round 52).

```html
<script src="/js/gen3_tracker.js"></script>
<script>
  // Run only once the visitor has consented to analytics (the site's consent check, above): this script captures the
  // visit, writes its codes to localStorage and sends its features to be scored.
  // GEN3_VOCAB: the contents of frozen_vocab.json (featuresAt and scoringStatic use it; the service has its own copy).
  // The tracker reads posthog-js's session id through the getter, and so reads the session posthog-js names beside a
  // row of another one whose id is no UUIDv7; it is no capture hook (before_send below is the one) (CodeRabbit #321)
  const gen3 = Gen3.createGen3Tracker({ get_session_id: () => posthog.get_session_id() }, GEN3_VOCAB);
  posthog.init('<project key>', {
    api_host: 'https://eu.i.posthog.com',
    // Last in the before_send chain, so the tracker sees exactly what is sent, from the first pageview on.
    before_send: (event) => gen3.onEvent(event),
  });

  // t = 0, 15, 30, 60, 120: call it once the visit is t + 0.1 s old (a read's `at` tells how far it is, across page
  // loads and tabs), so that every code rounding to t, up to t + 0.05 s, was captured before the read. The timer is
  // bound to the session that read names: one that runs late, once another session has begun and grown older than t,
  // scores nothing, as that session's own timers score it (CodeRabbit #321). scoreAt logs a failed request itself
  // (gen3_score_failed, below); the catch is for a fault of the page's own.
  // scoreWhenDue is a timer, not a scheduler: it schedules nothing until the site calls it. Every tab and page load
  // calls it for each t; the visit is scored once at each t all the same, by the first caller whose timer comes due,
  // as scoreAt takes the turn of the (session id, t) before it asks (gen3.takeTurn): two callers scored one visit
  // twice, each logging gen3_scored, as both passed the session checks (CodeRabbit #321). The wait is rounded
  // up to a whole millisecond: setTimeout drops a fraction, and a wait of 99.9999 ms ran 99, before the visit was
  // t + 0.1 s old, and the score's read then gave up, the visit unscored at t (CodeRabbit #321).
  function scoreWhenDue(t) {
    const now = gen3.snapshotAt(t);   // one read: the session and its age together; null until the visit has an event
    if (now === null) return false;
    setTimeout(() => { scoreAt(t, now.sid).catch((err) => console.warn('gen3: score at', t, err)); },
      Math.ceil(Math.max(0, t + 0.1 - now.at) * 1000));
    return true;
  }

  async function scoreAt(t, sid) {
    // one read of the visit, so that every part is of the same visit: the codes by second t (the service recomputes
    // the features from them with the same code), the entry fields (snap.static, scoringStatic(): only those the
    // models read, no timezone, with the link's UTM source, campaign and path cut to values the models know, so
    // nothing else a link carries leaves the page; the models' input is the same as from visitStatic()), the second
    // the read began, whether there is a contact yet (a timer can run late: a contact made since t ends the visit
    // too, up to the read's last look at the contact rows; one written in its last moments the next read has, and
    // the score at t stands, the contact made after t, unless the capture in its tab ran late), and the session the
    // read is of
    const snap = gen3.snapshotAt(t);
    // ... null also for a read that met another tab's write midway: this attempt ends there, unscored and unlogged.
    // Trying the same (session id, t) again is for the integration that owns it (Going live, step 3) (CodeRabbit #321)
    if (snap === null || !snap.eligible) return;   // no visit yet, or already a contact
    // the session the timer was set for (scoreWhenDue): a timer that ran late can read a session another tab started
    // since, old enough by then, which its own timers score, and a score here would be a second one for it
    // (CodeRabbit #321)
    if (snap.sid !== sid) return;
    // the visit the inputs come from must be the one posthog-js logs in: just after another tab started a new
    // session, the tracker reads the new session's rows while this tab's posthog-js may still name the old one. The
    // tracker keeps a UUIDv7 session id in small letters, so the two are compared by Gen3.sameSession, which takes the
    // same UUIDv7 in either case for one session (CodeRabbit #321)
    if (!Gen3.sameSession(posthog.get_session_id(), snap.sid)) return;
    // the read can be of a session another tab started after this timer's check: that visit is younger than t, its
    // codes do not reach t yet, and it is scored by its own timers, which count from its own start (CodeRabbit #321)
    if (snap.at < t + 0.1) return;
    // one score of the visit at t, across tabs and page loads: the turn of the (session id, t), taken here by the first
    // caller whose timer comes due, before the request, whatever its outcome (gen3.takeTurn). The other callers end
    // here, unscored and unlogged
    if (!(await gen3.takeTurn(snap.sid, t))) return;
    // a request that fails is logged as gen3_score_failed: no answer (network), an HTTP status other than 2xx
    // (status), or an answer that is no score (body). A visit the service finds not eligible logs nothing, so an
    // outage of the service shows apart from shadow mode at work (CodeRabbit #321). The request and the answer's body
    // have 10 s, then the request is cut: no answer by then is network, a body not read by then is body, so a service
    // that stops sending without closing the connection is logged too, never left waiting (CodeRabbit #321). A score
    // that is no probability, outside 0 to 1, is an answer that is no score too (CodeRabbit #321). An answer with an
    // HTTP status other than 2xx is cut at once, its body never read: the deadline is cleared once the request
    // settles, and a body that never ended would hold the connection open past it (CodeRabbit #321). A redirect is
    // refused (redirect: 'error'): fetch rejects, and the request is logged as network. Followed, a redirect to
    // another deployment that scores logged its answer as gen3_scored, a 307 or 308 sending the body on
    // (CodeRabbit #321, round 46). The 10 s are read on the page's own clock too (performance.now()), once the answer
    // comes and once its body is read: the timer cuts a request that stalls, but it can run late (a busy page, a tab
    // in the background), and an answer whole after 10 s, before the timer ran, was logged as gen3_scored. One late so
    // is logged as network or body, as one the timer cut is (CodeRabbit #321, round 49).
    const cut = new AbortController();
    const deadline = setTimeout(() => cut.abort(), 10000);
    const sent = performance.now();
    const late = () => performance.now() - sent > 10000;
    let answered = false;
    let r;
    try {
      const res = await fetch('https://gen3-scoring-production.up.railway.app/score', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ t, seq: snap.seq, static: snap.static }), signal: cut.signal, redirect: 'error',
      });
      if (late()) { cut.abort(); return scoreFailed(snap, t, 'network', null); }
      answered = true;
      if (!res.ok) { cut.abort(); return scoreFailed(snap, t, 'status', res.status); }
      r = await res.json();
      if (late()) return scoreFailed(snap, t, 'body', null);
    } catch (err) {
      return scoreFailed(snap, t, answered ? 'body' : 'network', null);
    } finally {
      clearTimeout(deadline);
    }
    // an eligible answer is a score in 0 to 1 with the model and version that made it, the event's two strings, the
    // model the one of the moment asked for: a score of another moment's model is an answer that is no score, never
    // logged as this moment's (CodeRabbit #321, round 50)
    if (r === null || typeof r !== 'object' || typeof r.eligible !== 'boolean'
        || (r.eligible && !(Number.isFinite(r.p) && r.p >= 0 && r.p <= 1))
        || (r.eligible && (typeof r.model !== 'string' || typeof r.version !== 'string'))
        || (r.eligible && r.model !== `live_safe_t${t}`)) {
      return scoreFailed(snap, t, 'body', null);
    }
    // a session that changed during the request would log the score in another visit: drop it
    if (!r.eligible || !Gen3.sameSession(posthog.get_session_id(), snap.sid)) return;
    // captured at once, in the session the inputs came from (the one posthog-js stamps, checked just above; named
    // as well). gen3_at: the second the read began, and gen3_start the visit's start that read found, which seq's
    // times and gen3_at count from, so the monitor rebuilds the codes seq holds from the same start (CodeRabbit #321)
    posthog.capture('gen3_scored', { $session_id: snap.sid, gen3_t: t, gen3_seq: snap.seq, gen3_at: snap.at,
      gen3_start: snap.start, gen3_model: r.model, gen3_version: r.version, gen3_score: r.p });
  }

  // a failed request, logged as a score is: in the session the inputs came from, while posthog-js still names it
  function scoreFailed(snap, t, reason, status) {
    if (!Gen3.sameSession(posthog.get_session_id(), snap.sid)) return;
    posthog.capture('gen3_score_failed', { $session_id: snap.sid, gen3_t: t, gen3_reason: reason,
      gen3_status: status });
  }
</script>
```

- `onEvent` returns the event unchanged. If the site already has a `before_send`, pass an array with this one last.
- Events forwarded to `onEvent` by hand need their `$window_id`, as posthog-js gives every event: without one, the
  tracker files them under an id of its own, made at random for that tracker, so two such tabs never write one row
  (CodeRabbit #321).
- `posthog.on('eventCaptured', gen3.onEvent)` also works, but only if it is registered before the first pageview (inside `loaded`).
- A session's first own row is written after a mark of the session (`!born`), which stays until the session's other
  rows go. A session whose own row is gone beside its mark had it removed when a contact could not be written anywhere:
  no tab writes that row anew, and the session gives no visit, however soon after it began. A tab whose first own row
  of a session cannot be written never takes the mark away: the mark stays as that tab's own, and the tab writes the
  first row at a later event, unless another tab's row of the session or a contact's value is there by then; until
  then no tab gives a visit of the session (CodeRabbit #321). A contact that could not be written removes the claim
  (`!claim`, below) and the session's own row and leaves the mark, the one sign left that the row may not be written
  anew. A tab that took the mark away around that removal, whatever it looked at first, let a fresh tab publish the
  session without the contact, and a mark put back could not be written where writes failed (CodeRabbit #321, rounds
  42 and 43). It writes the row only while the session's claim, which it wrote before the
  mark, still holds its token: a tab whose contact cannot be written
  removes the claim with the session's own row, a removal that works where the storage takes no write, so no tab, the
  unfinished one included, writes that row anew after it (CodeRabbit #321). A session's own row that is no row the
  tracker reads (an older tracker's, or garbled) is never written over: it could hold a contact, and the session gives no
  visit (CodeRabbit #321). Only that tab finishes it:
  closed or reloaded first, it leaves a mark no tab finishes, and the session gives no visit from then on. Its claim
  still there tells that mark from one whose row a contact removed (the removal takes the claim too), but another tab
  that took the claim over could race the tab that holds it, which may yet finish, and a contact's removal of it, so no
  tab writes the row in that tab's place without a lock across tabs: the visit is lost, never scored past a contact
  (an owner's decision, Open decisions, CodeRabbit #321). A session one of whose tabs' rows
  was stored in full is marked so too (`!pub`): only then does it stay the newer session once every tab's row of it gave
  way to the value a contact that could not be written leaves, and one never published leaves the older session readable
  (CodeRabbit #321). That value says so too: written over a row stored in full it is `1`, where it is `0`, so a session
  whose mark could not be written stays the newer one when its row gives way (CodeRabbit #321). A
  session with no row stored and no mark gives a tab whose first event of it comes more than 5 s after the session
  began (the session id's time: posthog-js makes the id, a UUIDv7, with the event that starts the session) no visit,
  and that tab writes no row of it (`FRESH_MS` in `gen3_tracker.js`): an earlier tab may have stored nothing, and hold
  a contact. The tab's first event is the earliest of the session it has seen, whatever order they reached it in: the
  session's start delivered after a later event makes the tab write the first row, as in time order (CodeRabbit #321).
  In PostHog, of the 31,184 site sessions of 27 Nov – 9 Dec, 99% had their first event within 88 ms of the id, and
  0.54% more than 5 s after it. What is left: a tab that could store nothing at all, not even the mark, and captured a
  contact it could not write, beside a tab whose storage works and whose first event comes within those 5 s (for an id
  that is no UUIDv7, at any time): that tab writes the first row, and the visit lacks the contact (CodeRabbit #321).
- In staging, `gen3.diagnostics()` should show `notUuidV7: 0` and `storageErrors: 0`.
  `chainFallbacks` counts autocapture events that came without `$elements_chain` and were rebuilt from `$elements`.
  The monitor below shows whether a rebuilt chain ever changes a code.

## Going live

1. **Browser-clock export.** Done for 10 Dec. `sql/full_visits_browser_clock.sql` as written gives that export again:
   visits with an event from 13 Nov to the cutoff of 10 Dec 09:00 UTC, each made of the events its browser captured
   before the cutoff (their uuid time), one row of each, whatever day it runs (salt filled in; two parts with the split
   line from its header), or as version 3 of `bbc_gen3_full_visits`, `_p0` and `_p1` with
   `python export_full_visits.py --version 3 --expect <rows>`. Run on 11 Dec, it gave the 10 Dec export's 56,362 visits
   with the same starts, sequences, labels, times and first-event fields as the query before those two rules (a
   checksum, no row read out) (CodeRabbit #321), and again once a visit's start, person and first-event fields came
   from those rows alone (counted, no row read out): 2 of those visits have events of two persons, and a visit's
   person (`visitor_key`) is now its first event's, where the query before took either, by the order it read them, so
   theirs could change from one run to the next. A rerun reads what PostHog holds when it runs: it gives that export
   again only while no event of the days it reads reached PostHog after 11 Dec (from a browser that was offline, say)
   and the sessions table's channel and referring domain stay as they were. Check it before training on it: run
   `SELECT count(), sum(cityHash64(visit_key, visitor_key, site, start_unix, device, os, browser,
   coalesce(toString(viewport_width), 'null'), country, timezone, channel_type, utm_source, utm_medium, utm_campaign,
   has_gclid, has_msclkid, referring_domain, landing_path, seq_tokens_n, sequence_from_start, t_contact_step_s,
   y_form_sent, y_partial_email, y_chat_contact, y_contact_click, t_first_contact_s, t_exit_s)) FROM (<the query>)`
   and the same over the export the models were trained on, every column the query gives, in its order, the width's
   null written alike on both sides (no row read out): where the two differ, the rerun is a new export, and a model
   trained on it a new model. A sum of fewer columns left a width changed from 390 to 414, which the t=0 model reads,
   unseen (CodeRabbit #321). Then add the `bot_rule` column with `bot_rules.py`, which names, for
   each visit a robot made, the rule that caught it, the cross-visit `swarm` rule among them, and leaves the others
   empty. Neither `export_full_visits.py` nor `bot_rules.py` is in this repository (Open decisions): an export without
   the column is refused by `build_vocab.py`, both trainers and `tests/make_fixtures.py`, and so is one where no visit
   is flagged, as a column filled with blanks would train on robots (CodeRabbit #321). The columns are the same. To
   refresh it with later visits, move its dates together, in each place: the window (`s`, `timestamp >= <first day>
   AND timestamp < <cutoff>`); the two reads of the events (`eu`, which names the visits' events, and `ev`, which
   keeps one row of each and which `v` reads in turn), which start a day before the first day and end two days after
   the cutoff's day (`timestamp >= <first day - 1> AND timestamp < <cutoff's day + 2>`: 12 Dec for the cutoff of 10
   Dec 09:00), so that a visit keeps its real start and the events its browser captured before the cutoff; the cutoff
   by uuid time in `eu`, the same moment as the window's end in ms since 1970 UTC (`1796893200000` for 10 Dec 09:00
   UTC: `python3 -c 'from datetime import datetime, timezone;
   print(int(datetime(2026, 12, 10, 9, tzinfo=timezone.utc).timestamp() * 1000))'` with the new date), which
   `tests/test_encode_event.py` checks against the window's end, so a refresh that moves one of the two alone fails it
   (CodeRabbit #321), and the same figure in `sql/parity_sample.sql` (`v`), which `tests/test_browser_clock_parity.py`
   checks against it (CodeRabbit #321, round 48); the dates that test checks; and the header's dates. Run it once those
   two days are past. Retrain
   on the new export (step 2), with the splits and the vocabularies' `--until` days moved as well.
2. **Vocabulary and models.** Done for 10 Dec. To retrain, count two vocabularies in a working folder of your own,
   beside the shipped ones, which stay as they are until the new models replace theirs (below): `mkdir work`, then
   `python -I build_vocab.py <export> work/frozen_vocab.json --until <first test day>` and `python -I build_vocab.py
   <export> work/vocab_trees.json --until <first early-stopping day>`, so that no visit of those days shapes the lists,
   then `python -I train_final.py <export> . out/ work/frozen_vocab.json work/vocab_trees.json`. Written in place, the
   new vocabulary replaced the shipped one before training started: a run that then stopped (an `out/` there, say) left
   the shipped models beside lists they were not trained with (CodeRabbit #321, round 47). `build_vocab.py` writes
   each in a folder of its own beside its place, its owner's alone, and so is refused on Windows by a Python whose
   `os.mkdir` makes no folder private there, as a run is (below) (CodeRabbit #321, round 51). On Windows the
   vocabulary is published with the access list of that folder, its owner's alone, whether it is new or replaces one:
   the access the file it replaces gave other users is not kept, nor does a new one take what its folder passes on.
   Give them access to it once it is published (icacls), as for a run (CodeRabbit #321, round 52). (Each vocabulary is
   refused without an `until_utc` no later than its day; `out/`
   must be new, an empty folder refused too, whose group and access list the run would not keep, and neither a name
   ending in `.partial` nor a folder inside one: the run writes into `out.partial/`, its owner's alone and its owner's
   to write in whatever the umask (CodeRabbit #321), and renames it
   to `out/` in one step once every file is there, a rename that refuses a folder put there meanwhile (renameat2 on
   Linux, renamex_np on macOS, Windows' own; a system with none refuses the run before it starts), so a run that stops
   leaves no `out/` to take for a finished one; only then does `out/` take the access a new folder gets there, its
   parent's default access list where it has one (Linux), the umask's mode where it has none (`run_output.py`)
   (CodeRabbit #321), and only when that step works: a list that cannot be read or set, or a parent whose list or
   group changed during the run, leaves `out/` published, whole, and its owner's alone (0700), said on stderr, the
   run's exit still 0; read stderr, and give access to the finished `out/` by hand rather than run again into it,
   which is there now (CodeRabbit #321, round 45), and so on a system where a folder does not open to set it through,
   where it is not set by name (CodeRabbit #321, round 47); on Windows `out/` keeps the stage's access list, its owner's
   alone, as the run says, and a Python whose `os.mkdir` makes no folder private there, before 3.11.10, 3.12.4 and
   3.13, is refused before the run starts (CodeRabbit #321); a run that stops removes its `out.partial/` through the
   folder's own descriptor (Linux, macOS), and on Windows, where a folder does not open so, leaves it there, as it
   says, for you to remove once no other run writes there (CodeRabbit #321)). Training
   rows end at the visit's first contact, read from `t_first_contact_s` as well as from the sequence, so an export that
   cut its sequences at 200 codes trains the same way (`in_training_frame`); an export whose `t_exit_s` is no finite
   number, or whose `t_first_contact_s` is neither blank nor one, is refused before any row is used (CodeRabbit #321).
   Check that the AUC table holds, convert to
   ONNX into a new manifest beside the shipped one (copying each model's `lightgbm_sha256` from `lgb_models.json` into
   it, the text models into a new archive, and the ten `.onnx` files into new `site/` and `offline/` folders beside
   it, at the paths each model's `file` gives). Then finish the vocabulary there, in this order: `site_sources` comes
   from the site models, so it can only be set now, and `build_vocab.py` wrote the vocabulary without it. Set
   `site_sources` in `work/frozen_vocab.json` to the sorted union of the five `live_safe_t*` models' `src` categories in
   that new manifest, then write that final vocabulary, whole, as `vocab` in it and in `scoring/models/models.json`.
   Only then replace `onnx/models.json` and `models/lightgbm.tar.gz` with the new two, the ten `.onnx` files with the
   new ones (`onnx/site/`: `live_safe_t0` … `live_safe_t120`; `onnx/offline/`: `full_t0` … `full_t120`), and
   `frozen_vocab.json` and `vocab_trees.json` with the two of `work/`, together, while you hold
   `onnx/tests/.make_fixture.lock`. The service loads each model at its path, and the manifest pins the text models
   and the vocabulary, not the `.onnx` files: one left from before ran the old model with the new manifest and
   vocabulary, and nothing said so (CodeRabbit #321, round 48). The lock:
   `make_fixture.py` and `make_end_to_end.py` check the bundle under that lock, and a replacement, or an edit of the
   manifest, made beside one of their runs, without it, could leave that run's fixtures those of the bundle before; an
   edit after the lock was given up was one (CodeRabbit #321, round 45). Take it as the runs do, in one step that
   fails when the file is there (`(set -C; : > onnx/tests/.make_fixture.lock)`, or Python's `open(path, "x")`). If it
   fails, a run holds the lock: replace nothing, wait for that run to end and take it again, and remove a lock that is
   there only once you know no run is going, as the runs' own message says. Remove the lock once both files are in
   place, and only the one you made: one a run made is that run's to remove (CodeRabbit #321, round 46).
   The JS test checks
   `site_sources` against the models and `onnx/models.json` against `frozen_vocab.json`, and `scoring/check_service.py`
   the two manifests against each other. Then, the lock removed, `python -I onnx/tests/make_fixture.py out/` writes
   the ONNX tests' rows
   and `onnx/tests/end_to_end.json` from the new models and the final vocabulary (`onnx/README.md`, Checks). Run
   `python -I onnx/tests/test_python.py` and `node onnx/tests/test_js.js` then, before anything ships: they score the
   new fixture's rows through the `.onnx` files, against the probabilities of the new text models, so a model file
   left from before fails them (CodeRabbit #321, round 48). Ship `frozen_vocab.json` and the `live_safe_t*` models to
   the service together. The vocabulary of the models of 10 Dec was counted on the whole export, the test days 9–10
   Dec included: a
   campaign or landing path frequent only then could have entered the lists, so their test AUC may be a little high.
   Each model now takes its categories from the rows it is fitted on, and the export of a refresh starts a visit
   that began before the window where the browser starts it, and counts only the contacts from that start on; the
   models of 10 Dec had neither (on 8 Dec, 4 of 2,007 visits began the day before; no label had a contact before the
   start).
3. **Site.** Install the tracker and call the service as above, first in shadow mode (log `gen3_scored` and
   `gen3_score_failed`, take no action). Each (session id, t) is scored once, by the first tab or page load whose
   timer comes due: `scoreAt` takes its turn before the request (`takeTurn`, a key per session and moment in
   localStorage, read back after 100 ms so that of two tabs that write it at once one scores). One tab owning a
   session's scores, the tab that started it, would score less: on the site, 76% of the sessions of two page views
   (3 days to 16 Dec 2026) had a `$window_id` for each, a page load in the same tab with a new id among them, and
   such a session would go unscored after its first page (CodeRabbit #321).
   A read can also give a session that a newer one has replaced: a read that chose it before another tab published the
   new session, and ended before that tab retired the old rows, scores the old session, and two tabs can then score one
   time under two session ids, each its own turn. Whether the read's last look refuses a session a newer one has
   replaced is the owner's decision (CodeRabbit #321, round 52).
   The owner also decides whether a moment whose read gives null is tried again: a read that meets another tab's
   write midway gives null, and the example ends that attempt unscored, with nothing logged; a retry is bounded, and
   of the same (session id, t) (CodeRabbit #321).
   Before leaving shadow mode, check two tabs in each supported browser (desktop and mobile Chrome, Safari, Firefox,
   Edge): a contact in one tab must end the other tab's scores of the visit (its next `snapshotAt` not eligible, or
   null), and `Object.keys(localStorage)` must list every key of the tracker there. The monitor (step 4) compares
   sequences only, and a matching sequence does not show that a contact in another tab was seen in time.
4. **Monitor.** Run `sql/live_parity_monitor.sql` daily (scores of the test cohort are left out, as its visits are).
   `identical_pct` should be 100. Below it, read `not_rebuilt` first: a scored visit the query cannot rebuild counts as
   different, with no sequence compared (CodeRabbit #321). The rest of the gap means the codes the model saw live differ
   from the ones PostHog stored, and the `examples` column shows how. A code within 50 ms after t rounds to t, and the
   browser has it only if it captured it before reading the sequence. `gen3_at` is the second the read began
   (`snapshotAt`), on the clock posthog-js makes the event uuids with: the score used the codes rounding to t or less
   whose uuid time is before it, and the query keeps the stored codes before it as well. `gen3_start` is the visit's
   start that read found, in milliseconds on the same clock, which `gen3_at` and every time in the sequence count from:
   the query reads each score's codes from it, and counts in `start_moved` the scores whose stored visit starts
   elsewhere (an earlier event on a businessclass host stored after the score, say). Each of those is compared from the
   start its read found, and training's export reads that visit from the stored one, so its features there differ from
   the live ones: `start_moved` should be 0, and `moved_examples` gives the session, t and the stored start's distance
   from the read's, in ms (CodeRabbit #321). The read goes over the tabs' rows one after another while other tabs go on
   capturing, so what it happens to see of their new codes would be no boundary; the clock is, and a code of the
   millisecond the read began is left out by both. `read_early` counts the scores read by t + 0.05 s, which may lack
   codes that round to t, identical or not: it should be 0. For a score logged without `gen3_at`, a live sequence counts
   as identical when it is the stored codes up to t exactly followed by none, some or all of those that round to t, in
   their order; that only bounds what the browser had. A scored visit the query cannot rebuild counts as different
   (`not_rebuilt`). Expected causes:
   - an event the browser captured but PostHog never stored (network loss, a blocker that started mid-visit);
   - a hook registered too late;
   - with the visit open in several tabs, a code another tab captured just before the read began, whose write had
     not reached this tab's storage yet (browsers share `localStorage` between tabs without a lock);
   - a tab whose storage writes fail (`diagnostics().storageErrors`) keeps its codes in its own memory, where the read
     of another tab does not see them.
   - a write of one tab between another tab's look at a key and its write: localStorage has no step that reads one
     key and writes another as one, across tabs, so a tab can write its row over the value another tab wrote there a
     moment before, or write back a copy of the session's own row read before another tab removed it or gave it the
     value, and a read then takes the session without a contact (`gen3_tracker.js`, `invalidate()`). Closing these
     windows takes a lock across tabs (the Web Locks API, whose lock comes to a callback later, while the tracker runs
     in `before_send`, which returns the event at once): the owner's decision.

   A sequence does not depend on the vocabulary, so this check cannot see a stale one: the vocabulary and categories
   the service scores with are checked against the repository by `scoring/check_service.py` (CI), and the version in
   each `gen3_scored` event names the models used.

## Tests

From `gen3/`. `gen3_features.py` needs the IANA time zone database for `America/New_York`: Python's `zoneinfo` reads
the system's, and on a host without one (Windows, a slim container) `pip install tzdata` provides it; without either,
importing it fails with `ZoneInfoNotFoundError`, before any test runs. On Windows, `tests/test_encode_event.py` also
makes symbolic links, to check how a training run's output path through one is resolved: that takes Developer Mode or
a prompt run as administrator, and without either its first link fails with `OSError` and the run stops there
(CodeRabbit #321).

With the two exports, each step runs only once the one before it passed: a fixture generator that stops on a missing
or broken `$BC` has written the export-free fixtures already, and a JS test run after it would pass without the
export's vectors (CodeRabbit #321).

```
ST=full_visits.csv.gz                                      # server-time export, for the raw-event parity test
BC=full_visits_browser_clock.csv.gz                        # browser-clock export, for the feature-vector fixtures
python -I tests/test_encode_event.py \
  && python -I tests/test_posthog_parity.py $ST parity \
  && python -I tests/test_browser_clock_parity.py parity \
  && python -I tests/make_fixtures.py $BC parity tests/fixtures \
  && node tests/test_js_vs_python.js tests/fixtures frozen_vocab.json
```

Without an export, `make_fixtures.py -` writes the parity fixture and the made-up feature cases, and the JS test skips
the export's feature vectors: that is what CI runs.

```
python -I tests/test_encode_event.py \
  && python -I tests/test_browser_clock_parity.py parity \
  && python -I tests/make_fixtures.py - parity tests/fixtures \
  && node tests/test_js_vs_python.js tests/fixtures frozen_vocab.json
```

## Files

| Path | What |
|---|---|
| `gen3_features.py` | Reference implementation, standard library only: codes, server-time and browser-clock timing, entry fields, features, bot rules |
| `gen3_tracker.js` | Browser port and live tracker (plain script `window.Gen3`, or Node); the scoring service serves its copy, `scoring/gen3_tracker.js` |
| `event_codes.md` | Every code, decoded from the export's HogQL |
| `sql/full_visits_browser_clock.sql` | The browser-clock export (`{SALT}` placeholder; window 13 Nov – 10 Dec 09:00) |
| `sql/live_parity_monitor.sql` | Daily check of live sequences against PostHog (`{DAY}` placeholder) |
| `sql/parity_sample.sql` | The read-only queries behind `parity/` |
| `parity/` | 31 visits of 4–7 Dec: raw events (encoder fields only), clock offsets, first URLs (ad click ids redacted), browser-clock output |
| `build_vocab.py`, `frozen_vocab.json` | The frozen code, landing and campaign lists, from the browser-clock export of 10 Dec, and the sources the site models know (`site_sources`) |
| `train.py`, `results.csv` | The variant table on the server-time export (full vs live_safe) |
| `train_final.py`, `models/` | The models: the ten LightGBM text files in `models/lightgbm.tar.gz`, and `models.json` (features, categories, trees, test metrics) |
| `tests/` | The tests above; `tests/fixtures/` is generated and not committed |

## Open decisions

- **Where the model runs.** Decided: a scoring service on Railway (Bun + onnxruntime-web, `gen3/scoring`; Railway still
  builds it from the branch `gen3-scoring`). It computes the features with this `gen3_tracker.js` from `snapshotAt(t).seq` and
  `snapshotAt(t).static`.
- **Country, channel and visitor history.** They stay out of live_safe until there is a server-side source that matches training. PostHog adds GeoIP and channel type after capture, and history needs a store keyed like `visitor_key`.
  In training, the history's `prior_contact` is exact to about a second: the export gives a visit's start in whole
  seconds and its first contact to 0.1 s, so a contact made up to a second after a later visit of the same visitor
  began can count as made before it. Only the `full` model reads it. Exact times need the export to add the start and
  the first contact in milliseconds, a new export and a retrain: an owner's decision (CodeRabbit #321).
- **Bot filter.** In training only: the export's `bot_rule` column (`bot_rules.py`) leaves robots' visits out, and
  `bot_rule_codes` (`gen3_features.py`) repeats its rules that need one visit alone, for a visit at its start. Nothing
  live runs them: the scoring service never calls it, and the page sends a source the vocabulary does not list as
  `#unlisted`, so `afj_source` (the raw `utm_source` `afjfyfggfe`) cannot be told there from another unlisted source.
  Running them live needs a site step that reads the rules from the first event's raw fields before they are mapped,
  and sends their result alone (never the raw source), and the service to read it: an owner's decision (CodeRabbit
  #321). The `swarm` rule needs a shared per-hour counter in the service.
  The two rules that split the afj setup by country (`afj_machine`, `afj_us_unpaid`) need the country known, so they
  stay off until there is a live source for it (above): a US visit is never flagged for a country no one knows
  (CodeRabbit #321).
- **Population.** The model is trained on visits that still sent an event after t. Live, a page that is open but idle at t is also scored. Shadow mode will show whether that shifts calibration.
- **Browser-clock query.** It only reads PostHog. Adding it as endpoint version 3 is a write in PostHog.
- **The export's two scripts.** `export_full_visits.py` (the endpoint's two parts, read whole) and `bot_rules.py` (the
  `bot_rule` column, with the cross-visit `swarm` rule) made the exports of 8 and 10 Dec, and are not in this
  repository: a retrain needs them, or this repository needs them added (CodeRabbit #321).
- **Two tabs writing one contact code's row at once.** Both can read that row before either writes it, and the one with
  the later contact can write last: the visit's contact is kept (`snapshotAt` vetoes the score), but `eligibleAt(t)`
  can place that code's first contact later than it was, when the earlier tab's own row is not stored. Keeping the
  earliest contact of a code against two writers takes a lock across tabs (the Web Locks API, as above): the owner's
  decision, before `eligibleAt` results are relied on (CodeRabbit #321).
- **A first publication whose tab closes unfinished.** Its session gives no visit from then on (the tracker's notes,
  above). Another tab taking the claim over can race the tab that holds it and a contact's removal of the claim, so it
  takes the same lock across tabs (the Web Locks API, as above): the owner's decision (CodeRabbit #321).
- **A contact no tab could write, within the first 5 s.** A tab whose every write fails keeps its contact in its memory
  alone; a tab whose storage works and whose first event of the session comes within `FRESH_MS` of its start writes
  the first row, and its score has no contact (the tracker's notes, above). Nothing in the storage tells the second
  tab of the first. Closing it takes a word between tabs that needs no storage (a `BroadcastChannel` message from the
  tab whose contact could not be written, or the lock across tabs, above), or a first row written only by the tab
  that began the session (its first event within about 100 ms of the id, 99% of sessions; the others then give no
  visit when nothing of them is stored): the owner's decision, before scores are relied on (CodeRabbit #321).
- **A failed run's stage, its name removed last.** `run_output.release()` empties the stage through a descriptor of
  the folder this process made, then removes its name only while it still names that folder, emptied. A folder moved
  aside by another hand between that look and the removal, with another run's fresh, empty stage made at the name
  meanwhile, loses that stage: the other run then stops at its first write there, nothing of it lost. A folder that
  holds anything is never removed. Closing that one-call window takes a lock across the runs and whatever moves a
  stage aside: the owner's decision (CodeRabbit #321, round 42).
- **A failed run's stage where no folder opens (Windows).** There `release()` removes nothing by its path, an empty
  stage this process has just made among them: a claim refused because `out/` is there leaves its empty `.partial`
  folder, said and kept recorded, and the next run given that `out` stops at it until it is removed by hand. Removing
  an empty stage made a moment before (`rmdir`, which refuses a folder that holds anything) has the one-call window
  above: the owner's decision. `tests/test_encode_event.py` expects each system's way in its checks of a stage that
  holds files; its other checks of a stage still read the POSIX way (CodeRabbit #321, round 46). Its three checks of
  a stage that holds files after a refused publication, a cleanup that failed, and Windows' own rename expect it too
  (CodeRabbit #321, round 47).
- **A stage swapped between its look and its rename.** `publish()` checks the stage is the folder this run made, then
  renames it by its name, then looks at `out/` again. A hand that can write the parent folder can put another folder at
  the stage's name between the look and the rename, and the rename moves that one to `out/`: the run is then refused
  (NotOurs), the rename not undone, so that folder stays at `out/` and the run's own where that hand put it, and no
  access is set on either. Look at `out/` and at the stage's name before the same `out` is given again (CodeRabbit
  #321, round 52). A look at `out/`
  that fails twice refuses the run too (Unconfirmed), its access left its owner's alone (CodeRabbit #321, round 47). A
  rename cannot name the folder by its descriptor, so keeping the stage's name unchanged through it takes a parent no
  other user can write, or the stage made inside a private folder of its own and renamed from that folder's descriptor
  (renameat2 with both folders' descriptors): a change of the stage's layout, the owner's decision. Whoever can write
  the parent can also put a folder at `out/` before the run or after it, whatever the rename does.
- **A run's access once published.** `out/` takes its parent's default access list (or the umask's mode) once the
  list and the group policy read as they were when the stage was made (`run_output._open_as_new`). A list an
  administrator changes between that read and the access being set (one call apart) can still be the old one the run
  is opened under, which may let in a user the new list keeps out. Closing it takes either a lock shared with whatever
  changes the parent's list, which nothing here has, or publishing every run private (0700) and giving access by hand,
  as on Windows: the owner's decision (CodeRabbit #321, round 45).
- **A vocabulary whose access changes between its last look and its replacement.** `build_vocab.py` reads the file
  there once more right before the new one takes its place (its mode, owner, group and access list, and on macOS its
  own entries), and publishes nothing when any of them changed. Where no file was there, the new one takes the name
  by a hard link, which fails on a file put there meanwhile, so that file stays as it is; on a file system with no
  hard links, by a rename that refuses a file there in the same step, or not at all (CodeRabbit #321, round 51). A
  file there is replaced (`os.replace()`): a narrower mode or list an administrator sets between that last look and
  the rename, one call apart, is replaced by the access read before it. Closing that window takes a lock that every
  writer of the file takes too, which nothing here has, or never replacing a file there: the owner's decision
  (CodeRabbit #321, round 50).
- **An event in the start's millisecond, before the start's own.** A visit starts at its first businessclass event,
  by uuid; an event of the same millisecond with a smaller uuid (an off-site `contact_clicked`, say) is a code at 0 s
  in all four paths (the export, `gen3_features`, the tracker and the monitor), which cut at the start's millisecond,
  and a contact there ends the visit's eligibility from 0 s. Cutting by uuid order instead changes the export's
  sequences, and with them the training rows and the parity sample, which only a new export with the salt makes
  again: with the retrain (above), the owner's decision (CodeRabbit #321, round 43).
- **Training on macOS, checked on macOS.** A run's stage is refused on macOS when its access list lets other users in,
  or cannot be read, a file system that says it reads none among them (`run_output.py`, `_allows_others`); the tests
  play macOS's C library on Linux, where CI runs. A check of the calls themselves (a private parent, and one whose
  access list passes an allow entry on, on APFS) needs a macOS runner, which a private repository pays at ten times
  the Linux rate: the owner's decision (CodeRabbit #321).

## Data note

The `parity/` files come from the internal dataset: visit keys, event codes, timestamps and campaign names. Keep the repository private.
The salt `{SALT}` maps keys back to PostHog sessions and must never be committed. Ad click id values in the URLs are replaced with `redacted`.
