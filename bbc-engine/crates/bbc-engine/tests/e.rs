//! /e end to end, with a sink in memory in place of ClickHouse: the lanes, the duplicates, the cookie and the
//! consent, the pages that may send, the robots, and every count at /health.

use std::collections::{HashSet, VecDeque};
use std::sync::atomic::{AtomicBool, AtomicI64, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::body::Body;
use axum::http::{HeaderMap, Request, StatusCode, header};
use bbc_core::Row;
use bbc_engine::config::Config;
use bbc_engine::health::Health;
use bbc_engine::lanes::{Lanes, token};
use bbc_engine::routes::{App, router};
use bbc_engine::seen::Seen;
use bbc_engine::sink::{COLUMNS, Sink, json_each_row, money_lookup};
use bbc_engine::withdrawals::Withdrawals;
use http_body_util::BodyExt;
use serde_json::{Value, json};
use tokio::sync::watch;
use tokio::time::Instant;
use tower::ServiceExt;

/// 2026-12-08 10:00:00 UTC.
fn clock() -> i64 {
    1_796_724_000_000
}

const SITE: &str = "https://buybusinessclass.com";
/// The engine's address, as a browser's request names it (Host).
const ENGINE_HOST: &str = "e.buybusinessclass.com";
const PHONE_UA: &str = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1";
const SID: &str = "0193a9b2-0000-7000-8000-000000000001";
const COOKIE_NAME: &str = bbc_engine::routes::COOKIE;

/// ClickHouse in memory: it keeps the last `window` tokens and takes a block sent again on one of them without
/// writing it twice, as the server does (non_replicated_deduplication_window).
struct Memory {
    writes: Mutex<Vec<(Vec<Row>, String)>>,
    tokens: Mutex<VecDeque<String>>,
    window: AtomicUsize,
    down: AtomicBool,
    /// The rows are written, and the answer is lost on the way back (a timeout after ClickHouse took them).
    answer_lost: AtomicBool,
    lookups_down: AtomicBool,
    /// Held by a test: an INSERT waits for it, as one ClickHouse has not answered yet.
    gate: tokio::sync::Mutex<()>,
    /// INSERTs waiting at the gate.
    waiting: AtomicUsize,
    /// Held by a test: a lead's lookup waits for it.
    lookup_gate: tokio::sync::Mutex<()>,
    /// Lookups waiting at their gate.
    looking: AtomicUsize,
    /// A test's clock, moved on by each part of a batch's lookup: a ClickHouse that takes this long over each.
    lookup_takes: Mutex<Option<(&'static AtomicI64, i64)>>,
    /// The parts of batch lookups asked so far.
    parts_looked: AtomicUsize,
    /// How long ClickHouse takes to answer anything, in ms (a server under load).
    slow_ms: AtomicU64,
    /// INSERTs started, whatever came of them.
    inserts: AtomicUsize,
    /// From this part of the batch lookups on (the first is 1), every part fails; 0 for none.
    parts_fail_from: AtomicUsize,
    /// An INSERT whose answer is lost and whose rows land only later: kept here, not written, when `hold_back` is on.
    hold_back: AtomicBool,
    held_back: Mutex<Option<(Vec<Row>, String)>>,
    /// The held-back INSERT lands once this part of a batch lookup has answered (the first is 1); 0, never.
    lands_after_part: AtomicUsize,
}

impl Default for Memory {
    fn default() -> Memory {
        Memory {
            writes: Mutex::default(),
            tokens: Mutex::default(),
            window: AtomicUsize::new(1000),
            down: AtomicBool::default(),
            answer_lost: AtomicBool::default(),
            lookups_down: AtomicBool::default(),
            gate: tokio::sync::Mutex::default(),
            waiting: AtomicUsize::default(),
            lookup_gate: tokio::sync::Mutex::default(),
            looking: AtomicUsize::default(),
            lookup_takes: Mutex::default(),
            parts_looked: AtomicUsize::default(),
            slow_ms: AtomicU64::default(),
            inserts: AtomicUsize::default(),
            parts_fail_from: AtomicUsize::default(),
            hold_back: AtomicBool::default(),
            held_back: Mutex::default(),
            lands_after_part: AtomicUsize::default(),
        }
    }
}

impl Memory {
    /// An INSERT taken: written once, a block sent again on a token still kept being taken as a duplicate.
    fn land(&self, rows: Vec<Row>, token: String) {
        let window = self.window.load(Ordering::SeqCst);
        let mut tokens = self.tokens.lock().unwrap();
        if !tokens.iter().any(|t| *t == token) {
            self.writes.lock().unwrap().push((rows, token.clone()));
            tokens.push_back(token);
            while tokens.len() > window {
                tokens.pop_front();
            }
        }
    }

    async fn answer_time(&self) {
        let ms = self.slow_ms.load(Ordering::SeqCst);
        if ms > 0 {
            tokio::time::sleep(Duration::from_millis(ms)).await;
        }
    }
}

impl Sink for Memory {
    async fn insert(&self, rows: &[Row], token: &str) -> Result<(), String> {
        self.inserts.fetch_add(1, Ordering::SeqCst);
        self.waiting.fetch_add(1, Ordering::SeqCst);
        let _wait = self.gate.lock().await;
        self.waiting.fetch_sub(1, Ordering::SeqCst);
        self.answer_time().await;
        if self.down.load(Ordering::SeqCst) {
            return Err("clickhouse down".into());
        }
        if self.hold_back.load(Ordering::SeqCst) {
            *self.held_back.lock().unwrap() = Some((rows.to_vec(), token.to_string()));
            return Err("clickhouse: no answer".into());
        }
        self.land(rows.to_vec(), token.to_string());
        if self.answer_lost.load(Ordering::SeqCst) {
            return Err("clickhouse: no answer".into());
        }
        Ok(())
    }

    async fn exists(&self, row: &Row) -> Result<bool, String> {
        self.looking.fetch_add(1, Ordering::SeqCst);
        let _wait = self.lookup_gate.lock().await;
        self.looking.fetch_sub(1, Ordering::SeqCst);
        self.answer_time().await;
        if self.lookups_down.load(Ordering::SeqCst) || self.down.load(Ordering::SeqCst) {
            return Err("clickhouse down".into());
        }
        Ok(self.writes.lock().unwrap().iter().any(|(rows, _)| rows.iter().any(|r| r.event_id == row.event_id)))
    }

    async fn existing(&self, rows: &[Row]) -> Result<HashSet<u128>, String> {
        self.looking.fetch_add(1, Ordering::SeqCst);
        let _wait = self.lookup_gate.lock().await;
        self.looking.fetch_sub(1, Ordering::SeqCst);
        let part = self.parts_looked.fetch_add(1, Ordering::SeqCst) + 1;
        let fail_from = self.parts_fail_from.load(Ordering::SeqCst);
        if fail_from > 0 && part >= fail_from {
            return Err("clickhouse down".into());
        }
        if let Some((clock, ms)) = *self.lookup_takes.lock().unwrap() {
            clock.fetch_add(ms, Ordering::SeqCst);
        }
        self.answer_time().await;
        if self.lookups_down.load(Ordering::SeqCst) || self.down.load(Ordering::SeqCst) {
            return Err("clickhouse down".into());
        }
        // A row by its own copy, as the engine's lookup asks (sql/batch_lookup.sql): its id, ts and lag_ms.
        let copy = |r: &Row| (r.event_id.clone(), r.ts.clone(), r.lag_ms);
        let held: HashSet<(String, String, i32)> =
            self.writes.lock().unwrap().iter().flat_map(|(rows, _)| rows.iter().map(copy)).collect();
        let found = rows
            .iter()
            .filter(|r| held.contains(&copy(r)))
            .map(|r| uuid::Uuid::parse_str(&r.event_id).unwrap().as_u128())
            .collect();
        // The held-back INSERT lands now, this part answered without it.
        if part == self.lands_after_part.load(Ordering::SeqCst)
            && let Some((rows, token)) = self.held_back.lock().unwrap().take()
        {
            self.land(rows, token);
        }
        Ok(found)
    }
}

struct Engine {
    app: Arc<App<Memory>>,
    sink: Arc<Memory>,
}

fn engine_with(cfg: Config) -> Engine {
    engine_on(cfg, clock)
}

fn engine_on(cfg: Config, clock: fn() -> i64) -> Engine {
    engine_seeing(cfg, clock, Seen::new(24))
}

fn engine_seeing(cfg: Config, clock: fn() -> i64, seen: Seen) -> Engine {
    let sink = Arc::new(Memory::default());
    let health = Arc::new(Health::default());
    let withdrawals = Arc::new(Withdrawals::default());
    let lanes = Arc::new(Lanes::new(sink.clone(), health.clone(), withdrawals.clone(), &cfg, clock));
    Engine { app: Arc::new(App { cfg, health, seen, withdrawals, lanes, clock }), sink }
}

/// A clock the one test that needs time to pass moves by hand.
static MOVED_MS: AtomicI64 = AtomicI64::new(1_796_724_000_000);

fn moved_clock() -> i64 {
    MOVED_MS.load(Ordering::SeqCst)
}

fn engine() -> Engine {
    engine_with(Config::for_tests())
}

fn id(n: u32) -> String {
    format!("0193a9b2-7c3e-7d4f-8a1b-{n:012}")
}

fn event(n: u32, name: &str, consent: &str) -> Value {
    json!({
        "event_id": id(n), "ts": "2026-12-08T09:59:59.000Z", "site": "bbc", "event": name, "session_id": SID,
        "page": "/business-class-flights/frankfurt", "consent": consent, "props": {},
    })
}

fn batch(events: Vec<Value>) -> Value {
    json!({"sent_at": "2026-12-08T09:59:59.500Z", "utm": {"source": "Google ", "medium": "CPC"}, "events": events})
}

fn request(body: &Value, headers: &[(&str, &str)]) -> Request<Body> {
    let mut req = Request::post("/e").header(header::ORIGIN, SITE).header(header::HOST, ENGINE_HOST);
    if !headers.iter().any(|(k, _)| k.eq_ignore_ascii_case("user-agent")) {
        req = req.header(header::USER_AGENT, PHONE_UA);
    }
    for (k, v) in headers {
        req = req.header(*k, *v);
    }
    req.body(Body::from(body.to_string())).unwrap()
}

/// The engine's answer to a request: owns what it needs, so a test can send it from a task of its own.
async fn answer(app: Arc<App<Memory>>, req: Request<Body>) -> (StatusCode, Value, HeaderMap) {
    let response = router(app).oneshot(req).await.unwrap();
    let (parts, body) = response.into_parts();
    let bytes = body.collect().await.unwrap().to_bytes();
    (parts.status, serde_json::from_slice(&bytes).unwrap_or(Value::Null), parts.headers)
}

async fn post(e: &Engine, body: &Value, headers: &[(&str, &str)]) -> (StatusCode, Value, HeaderMap) {
    answer(e.app.clone(), request(body, headers)).await
}

/// The batch writer, and the stop main sends it: a deadline.
fn writer(e: &Engine) -> (watch::Sender<Option<Instant>>, tokio::task::JoinHandle<Result<(), String>>) {
    let (stop, stopped) = watch::channel(None);
    (stop, tokio::spawn(e.app.lanes.clone().run(stopped)))
}

async fn health(e: &Engine) -> Value {
    let response = router(e.app.clone()).oneshot(Request::get("/health").body(Body::empty()).unwrap()).await.unwrap();
    serde_json::from_slice(&response.into_body().collect().await.unwrap().to_bytes()).unwrap()
}

fn written(e: &Engine) -> Vec<(Vec<Row>, String)> {
    e.sink.writes.lock().unwrap().clone()
}

#[tokio::test]
async fn a_lead_is_written_at_once_and_the_rest_in_a_batch() {
    let e = engine();
    let lead = event(1, "chat_channel_given", "granted");
    let shown = event(2, "proactive_shown", "granted");
    let (status, answer, _) = post(&e, &batch(vec![shown, lead]), &[]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(answer, json!({"accepted": 2, "duplicates": 0, "refused": [], "retry": false}));
    // The money event: alone, its id its token, before the answer.
    let w = written(&e);
    assert_eq!(w.len(), 1);
    assert_eq!((w[0].0.len(), w[0].0[0].event.to_string(), w[0].1.clone()), (1, "chat_channel_given".into(), id(1)));
    // The rest: in the buffer until the batch is written.
    assert_eq!(e.app.lanes.buffered(), 1);
    assert_eq!(e.app.lanes.flush().await, Ok(1));
    let w = written(&e);
    assert_eq!((w[1].0[0].event, w[1].1.clone()), ("proactive_shown", token(&w[1].0)));
    let row = &w[1].0[0];
    assert_eq!((row.source.as_str(), row.medium.as_str(), row.device), ("google", "cpc", "mobile"));
    assert_eq!(health(&e).await["rest"]["rows_written"], 1);
}

#[tokio::test]
async fn an_event_sent_twice_is_written_once() {
    let e = engine();
    let body = batch(vec![event(1, "quote_form_submitted", "granted"), event(2, "page_viewed", "granted")]);
    post(&e, &body, &[]).await;
    let (status, answer, _) = post(&e, &body, &[]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!((answer["accepted"].clone(), answer["duplicates"].clone()), (json!(0), json!(2)));
    e.app.lanes.flush().await.unwrap();
    let rows: usize = written(&e).iter().map(|(r, _)| r.len()).sum();
    assert_eq!(rows, 2);
    assert_eq!(health(&e).await["duplicates"], 2);
}

#[tokio::test]
async fn a_lead_clickhouse_did_not_take_is_asked_again_and_lands_once() {
    let e = engine();
    e.sink.down.store(true, Ordering::SeqCst);
    let body = batch(vec![event(1, "quote_form_submitted", "granted")]);
    let (status, answer, _) = post(&e, &body, &[]).await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(answer["retry"], true);
    let h = health(&e).await;
    assert_eq!((h["money"]["failed"].clone(), h["status"].clone()), (json!(1), json!("degraded")));
    // ClickHouse is back; the page sends the batch again.
    e.sink.down.store(false, Ordering::SeqCst);
    let (status, answer, _) = post(&e, &body, &[]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(1)));
    assert_eq!(written(&e).len(), 1);
    assert_eq!(health(&e).await["status"], "ok");
}

#[tokio::test]
async fn a_batch_clickhouse_did_not_take_is_sent_again_as_it_was() {
    let e = engine();
    post(&e, &batch((1..=3).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    e.sink.down.store(true, Ordering::SeqCst);
    assert!(e.app.lanes.flush().await.is_err());
    // New rows wait behind the batch that failed: the next try sends that batch, with its token, unchanged.
    post(&e, &batch(vec![event(4, "page_viewed", "granted")]), &[]).await;
    e.sink.down.store(false, Ordering::SeqCst);
    assert_eq!(e.app.lanes.flush().await, Ok(3));
    assert_eq!(e.app.lanes.flush().await, Ok(1));
    let w = written(&e);
    let ids: Vec<Vec<String>> = w.iter().map(|(rows, _)| rows.iter().map(|r| r.event_id.clone()).collect()).collect();
    assert_eq!(ids, vec![vec![id(1), id(2), id(3)], vec![id(4)]]);
    assert_eq!(health(&e).await["rest"]["batches_failed"], 1);
}

#[tokio::test]
async fn a_full_buffer_asks_the_page_to_wait() {
    let e = engine_with(Config { buffer_rows: 2, ..Config::for_tests() });
    let (status, answer, _) =
        post(&e, &batch((1..=3).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    assert_eq!(
        (status, answer["accepted"].clone(), answer["retry"].clone()),
        (StatusCode::SERVICE_UNAVAILABLE, json!(2), json!(true))
    );
    assert_eq!(health(&e).await["rest"]["rows_refused_full"], 1);
    // The one refused is new again: the page's retry is taken once there is room.
    e.app.lanes.flush().await.unwrap();
    let (_, answer, _) = post(&e, &batch((1..=3).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    assert_eq!((answer["accepted"].clone(), answer["duplicates"].clone()), (json!(1), json!(2)));
}

#[tokio::test]
async fn refused_events_are_named_and_counted() {
    let e = engine();
    let mut no_ts = event(2, "page_viewed", "granted");
    no_ts["ts"] = json!(1_796_724_000_123_i64);
    let (status, answer, _) =
        post(&e, &batch(vec![event(1, "made_up_event", "granted"), no_ts, json!("text")]), &[]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        answer["refused"],
        json!([
            {"event_id": id(1), "reason": "event"},
            {"event_id": id(2), "reason": "ts"},
            {"event_id": null, "reason": "not_an_object"},
        ])
    );
    let h = health(&e).await;
    assert_eq!(
        (h["refused"]["event"].clone(), h["refused"]["ts"].clone(), h["accepted"].clone()),
        (json!(1), json!(1), json!(0))
    );
}

#[tokio::test]
async fn the_cookie_follows_the_consent() {
    let e = engine();
    // Granted, no cookie yet: one is set, and the rows carry it.
    let (_, _, headers) = post(&e, &batch(vec![event(1, "chat_channel_given", "granted")]), &[]).await;
    let set = headers.get(header::SET_COOKIE).unwrap().to_str().unwrap().to_string();
    assert!(
        set.starts_with("bbc_vid=")
            && set.contains("Max-Age=34560000")
            && set.contains("HttpOnly")
            && set.contains("Secure")
            && set.contains("SameSite=Lax"),
        "{set}"
    );
    let visitor = set["bbc_vid=".len()..set.find(';').unwrap()].to_string();
    assert_eq!(written(&e)[0].0[0].visitor_id, visitor);
    // The same visitor comes back: the cookie is the visitor.
    let cookie = format!("bbc_vid={visitor}");
    post(&e, &batch(vec![event(2, "chat_channel_given", "granted")]), &[("cookie", &cookie)]).await;
    assert_eq!(written(&e)[1].0[0].visitor_id, visitor);
    // Consent withdrawn: the cookie goes, and the visitor is the session alone.
    let (_, _, headers) =
        post(&e, &batch(vec![event(3, "chat_channel_given", "denied")]), &[("cookie", &cookie)]).await;
    assert!(headers.get(header::SET_COOKIE).unwrap().to_str().unwrap().contains("Max-Age=0"));
    assert_eq!(written(&e)[2].0[0].visitor_id, SID);
    // No consent and no cookie: none is set.
    let (_, _, headers) = post(&e, &batch(vec![event(4, "chat_channel_given", "unknown")]), &[]).await;
    assert!(headers.get(header::SET_COOKIE).is_none());
}

fn set_cookies(headers: &axum::http::HeaderMap) -> Vec<String> {
    headers.get_all(header::SET_COOKIE).iter().map(|v| v.to_str().unwrap().to_string()).collect()
}

fn at(n: u32, name: &str, consent: &str, ts: &str) -> Value {
    let mut e = event(n, name, consent);
    e["ts"] = json!(ts);
    e
}

#[tokio::test]
async fn a_batch_from_before_the_withdrawal_never_brings_the_cookie_back() {
    // CodeRabbit #321: a granted batch answered 503 with nothing taken, the consent withdrawn, then that same batch
    // sent again, its ids and all.
    let e = engine();
    let first = batch(vec![at(1, "chat_channel_given", "granted", "2026-12-08T09:59:50.000Z")]);
    e.sink.down.store(true, Ordering::SeqCst);
    let (status, answer, headers) = post(&e, &first, &[]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::SERVICE_UNAVAILABLE, json!(0)));
    e.sink.down.store(false, Ordering::SeqCst);
    let set = set_cookies(&headers);
    let visitor = set[0]["bbc_vid=".len()..set[0].find(';').unwrap()].to_string();
    let had = format!("bbc_vid={visitor}");
    let (_, _, headers) =
        post(&e, &batch(vec![at(2, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)]).await;
    let set = set_cookies(&headers);
    let withdrawn_at = 1_796_723_995_000_i64;
    assert!(set.iter().any(|c| c.starts_with("bbc_vid=;") && c.contains("Max-Age=0")), "{set:?}");
    assert!(set.iter().any(|c| c.starts_with(&format!("bbc_cw_{withdrawn_at}=1;"))), "{set:?}");
    // The first batch again, as it was: taken now, with no cookie, and its row is the session's alone.
    let marker = format!("bbc_cw_{withdrawn_at}=1");
    let (status, answer, headers) = post(&e, &first, &[("cookie", &marker)]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(1)));
    assert!(set_cookies(&headers).iter().all(|c| !c.starts_with("bbc_vid=")), "{:?}", set_cookies(&headers));
    let row = written(&e).last().unwrap().0[0].clone();
    assert_eq!((row.event_id.as_str(), row.visitor_id.as_str()), (id(1).as_str(), SID));
}

type Answer = tokio::task::JoinHandle<(StatusCode, Value, HeaderMap)>;

/// A batch held on its INSERT (the test holds the gate); returns the task that will give its answer. Fails at once if
/// the batch is answered without reaching the INSERT, with that answer.
async fn waiting_on_its_insert(e: &Engine, body: &Value, cookie: Option<&str>) -> Answer {
    let headers: Vec<(&str, &str)> = cookie.map(|c| ("cookie", c)).into_iter().collect();
    let waiting = e.sink.waiting.load(Ordering::SeqCst);
    let task = tokio::spawn(answer(e.app.clone(), request(body, &headers)));
    let give_up = std::time::Instant::now() + Duration::from_secs(5);
    while e.sink.waiting.load(Ordering::SeqCst) == waiting {
        if task.is_finished() {
            panic!("answered before its INSERT: {:?}", task.await.unwrap());
        }
        assert!(std::time::Instant::now() < give_up, "the batch never reached its INSERT");
        tokio::task::yield_now().await;
    }
    task
}

/// A lead's batch (consent granted) held on its INSERT.
async fn a_lead_waiting_on_its_insert(e: &Engine, ts: &str, cookie: Option<&str>) -> Answer {
    waiting_on_its_insert(e, &batch(vec![at(1, "quote_form_submitted", "granted", ts)]), cookie).await
}

/// A browser's cookies for the engine: each answer's Set-Cookie applied in the order the test gives.
#[derive(Default)]
struct Jar(std::collections::BTreeMap<String, String>);

impl Jar {
    fn take(&mut self, headers: &HeaderMap) {
        for c in set_cookies(headers) {
            let (name, value) = c.split(';').next().unwrap().split_once('=').unwrap();
            if c.contains("Max-Age=0") {
                self.0.remove(name);
            } else {
                self.0.insert(name.to_string(), value.to_string());
            }
        }
    }

    fn header(&self) -> String {
        self.0.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join("; ")
    }

    /// The latest withdrawal the browser holds: the latest of its withdrawal cookies.
    fn withdrawn(&self) -> Option<i64> {
        self.0.keys().filter_map(|k| k.strip_prefix("bbc_cw_")).filter_map(|t| t.parse().ok()).max()
    }
}

#[tokio::test]
async fn a_late_answer_from_before_a_withdrawal_neither_clears_its_marker_nor_lets_a_resend_use_the_visitor() {
    // CodeRabbit #321: W1; a batch G granted after it, answered 503 with nothing taken, its answer arriving after the
    // answer of a later W2; then G sent again, first while ClickHouse is still down (nothing taken), then for real.
    let e = engine();
    let mut jar = Jar::default();
    jar.0.insert(COOKIE_NAME.into(), "0193a9b2-0000-7000-8000-0000000000ac".into());
    let (_, _, w1) = post(
        &e,
        &batch(vec![at(1, "page_viewed", "denied", "2026-12-08T09:59:40.000Z")]),
        &[("cookie", &jar.header())],
    )
    .await;
    jar.take(&w1);
    assert_eq!((jar.withdrawn(), jar.0.contains_key(COOKIE_NAME)), (Some(1_796_723_980_000), false));
    let g = batch(vec![at(2, "quote_form_submitted", "granted", "2026-12-08T09:59:45.000Z")]);
    e.sink.down.store(true, Ordering::SeqCst);
    let (status, answer, g_late) = post(&e, &g, &[("cookie", &jar.header())]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::SERVICE_UNAVAILABLE, json!(0)));
    let (_, _, w2) = post(
        &e,
        &batch(vec![at(3, "page_viewed", "denied", "2026-12-08T09:59:50.000Z")]),
        &[("cookie", &jar.header())],
    )
    .await;
    jar.take(&w2);
    jar.take(&g_late);
    // G's answer, applied last, set its visitor but left W2's withdrawal: a grant never removes the latest.
    assert_eq!(jar.withdrawn(), Some(1_796_723_990_000), "{:?}", jar.0);
    for (down, taken) in [(true, 0), (false, 1)] {
        e.sink.down.store(down, Ordering::SeqCst);
        let (_, answer, h) = post(&e, &g, &[("cookie", &jar.header())]).await;
        assert_eq!(answer["accepted"], json!(taken));
        jar.take(&h);
        assert!(!jar.0.contains_key(COOKIE_NAME), "{:?}", jar.0);
    }
    let row = written(&e).last().unwrap().0[0].clone();
    assert_eq!((row.event_id.as_str(), row.visitor_id.as_str()), (id(2).as_str(), SID));
}

#[tokio::test]
async fn a_withdrawal_whose_answer_never_arrived_still_keeps_an_older_grant_from_the_visitor() {
    // CodeRabbit #321: the withdrawal's answer is lost, so the browser holds no withdrawal cookie. The batch granted
    // before it, sent again, meets the withdrawal heard for its visitor and session before anything is written.
    let e = engine();
    let had = "bbc_vid=0193a9b2-0000-7000-8000-0000000000ad";
    post(&e, &batch(vec![at(1, "page_viewed", "denied", "2026-12-08T09:59:50.000Z")]), &[("cookie", had)]).await;
    let granted_before = batch(vec![at(2, "quote_form_submitted", "granted", "2026-12-08T09:59:45.000Z")]);
    let (status, answer, headers) = post(&e, &granted_before, &[("cookie", had)]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(1)));
    let set = set_cookies(&headers);
    assert!(set.iter().any(|c| c.starts_with("bbc_vid=;") && c.contains("Max-Age=0")), "{set:?}");
    assert!(set.iter().any(|c| c.starts_with("bbc_cw_1796723990000=1;")), "{set:?}");
    assert_eq!(written(&e)[0].0[0].visitor_id, SID);
    assert_eq!(health(&e).await["consent"]["cookies_held_back"], 1);
}

#[tokio::test]
async fn a_grant_older_than_a_withdrawal_the_engine_heard_counts_its_row_withheld_once_written() {
    // CodeRabbit #321: the engine heard a withdrawal at :55; a lead granted at :50 comes after it (its batch late, or
    // the withdrawal's answer lost). The grant counts for nothing: the lead is written as the session's alone, and
    // counted once its INSERT is answered. Controls: a grant at :58, after the withdrawal, keeps the visitor; a lead
    // with no grant names no visitor to withhold; and a lead older than the browser's own withdrawal cookie, which
    // the browser knew of and the engine never heard, is not counted either.
    let visitor = "0193a9b2-0000-7000-8000-0000000000bc";
    let had = format!("bbc_vid={visitor}");
    let marked = format!("{had}; bbc_cw_1796723995000=1");
    for (case, consent, ts, heard, cookie, expected, counted) in [
        ("heard", "granted", "2026-12-08T09:59:50.000Z", true, &had, SID, 1),
        ("granted after", "granted", "2026-12-08T09:59:58.000Z", true, &had, visitor, 0),
        ("no grant", "unknown", "2026-12-08T09:59:50.000Z", true, &had, SID, 0),
        ("browser's cookie", "granted", "2026-12-08T09:59:50.000Z", false, &marked, SID, 0),
    ] {
        let e = engine();
        if heard {
            post(&e, &batch(vec![at(1, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)])
                .await;
        }
        let (status, answer, _) =
            post(&e, &batch(vec![at(2, "quote_form_submitted", consent, ts)]), &[("cookie", cookie)]).await;
        assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(1)), "{case}");
        let lead = written(&e).into_iter().flat_map(|(rows, _)| rows).find(|r| r.event_id == id(2)).unwrap();
        assert_eq!(lead.visitor_id, expected, "{case}");
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], counted, "{case}");
    }
}

/// An event of another session than SID.
fn in_session(mut e: Value, session: &str) -> Value {
    e["session_id"] = json!(session);
    e
}

#[tokio::test]
async fn answers_applied_in_any_order_never_bring_an_older_withdrawal_back() {
    // CodeRabbit #321: withdrawals at :10 and :30 from two sessions, both answered before the browser applies either,
    // and the :30 answer applied first. A batch granted at :20 in a third session, sent after both, shares no visitor
    // or session with them: only the browser's cookies can stop it.
    let (s10, s30, s20) = (
        "0193a9b2-0000-7000-8000-0000000000d1",
        "0193a9b2-0000-7000-8000-0000000000d2",
        "0193a9b2-0000-7000-8000-0000000000d3",
    );
    let e = engine();
    let mut jar = Jar::default();
    let denied = |n, ts, session| batch(vec![in_session(at(n, "page_viewed", "denied", ts), session)]);
    let (_, _, answer_10) = post(&e, &denied(1, "2026-12-08T09:59:10.000Z", s10), &[]).await;
    let (_, _, answer_30) = post(&e, &denied(2, "2026-12-08T09:59:30.000Z", s30), &[]).await;
    jar.take(&answer_30);
    jar.take(&answer_10);
    assert_eq!(jar.withdrawn(), Some(1_796_723_970_000), "{:?}", jar.0);
    let granted_between =
        batch(vec![in_session(at(3, "quote_form_submitted", "granted", "2026-12-08T09:59:20.000Z"), s20)]);
    let (status, answer, headers) = post(&e, &granted_between, &[("cookie", &jar.header())]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(1)));
    jar.take(&headers);
    assert!(!jar.0.contains_key(COOKIE_NAME), "{:?}", jar.0);
    assert_eq!(written(&e)[0].0[0].visitor_id, s20);
    // That answer kept the latest withdrawal and took the older one away.
    assert_eq!(jar.0.keys().filter(|k| k.starts_with("bbc_cw_")).collect::<Vec<_>>(), ["bbc_cw_1796723970000"]);
}

#[tokio::test]
async fn answers_applied_in_reverse_still_hold_after_the_engine_forgets_the_withdrawals() {
    // CodeRabbit #321: the same session this time. Both answers are made before the browser applies either, the :30
    // one applied first; then the engine's memory of withdrawals runs out, and the batch granted at :20 comes again.
    let e = engine_on(Config::for_tests(), moved_clock);
    let mut jar = Jar::default();
    let denied = |n, ts| batch(vec![at(n, "page_viewed", "denied", ts)]);
    let (_, _, answer_10) = post(&e, &denied(1, "2026-12-08T09:59:10.000Z"), &[]).await;
    let (_, _, answer_30) = post(&e, &denied(2, "2026-12-08T09:59:30.000Z"), &[]).await;
    jar.take(&answer_30);
    jar.take(&answer_10);
    MOVED_MS.fetch_add(bbc_engine::withdrawals::KEEP_MS + 2 * 60_000, Ordering::SeqCst);
    let granted_between = batch(vec![at(3, "quote_form_submitted", "granted", "2026-12-08T09:59:20.000Z")]);
    let (status, answer, headers) = post(&e, &granted_between, &[("cookie", &jar.header())]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(1)));
    jar.take(&headers);
    assert!(!jar.0.contains_key(COOKIE_NAME), "{:?}", jar.0);
    assert_eq!((written(&e)[0].0[0].visitor_id.as_str(), jar.withdrawn()), (SID, Some(1_796_723_970_000)));
}

#[tokio::test]
async fn an_answer_reads_at_most_sixteen_withdrawal_cookies_and_keeps_the_latest() {
    // A browser sending many: the answer reads the 16 latest and removes the 15 older of them, never the latest.
    let e = engine();
    let sent: Vec<String> = (0..40).map(|i| format!("bbc_cw_{}=1", 1_796_723_900_000_i64 + i * 1000)).collect();
    let (_, _, headers) = post(
        &e,
        &batch(vec![at(1, "chat_channel_given", "granted", "2026-12-08T09:59:58.000Z")]),
        &[("cookie", &sent.join("; "))],
    )
    .await;
    let removed: Vec<String> = set_cookies(&headers).into_iter().filter(|c| c.starts_with("bbc_cw_")).collect();
    assert_eq!(removed.len(), 15, "{removed:?}");
    assert!(removed.iter().all(|c| c.contains("Max-Age=0") && !c.starts_with("bbc_cw_1796723939000=")), "{removed:?}");
}

#[tokio::test]
async fn a_withdrawal_answered_late_never_sets_an_older_marker() {
    // CodeRabbit #321: a withdrawal at :10 waits on a lead's INSERT; one at :30 is answered first. The answer at :10,
    // the last to arrive, sets :30 too, so a grant at :20 cannot pass.
    let e = engine();
    let held = e.sink.gate.lock().await;
    let late = waiting_on_its_insert(
        &e,
        &batch(vec![at(1, "quote_form_submitted", "denied", "2026-12-08T09:59:10.000Z")]),
        None,
    )
    .await;
    let (_, _, first) = post(&e, &batch(vec![at(2, "page_viewed", "denied", "2026-12-08T09:59:30.000Z")]), &[]).await;
    assert!(set_cookies(&first).iter().any(|c| c.starts_with("bbc_cw_1796723970000=1;")), "{:?}", set_cookies(&first));
    drop(held);
    let (_, _, last) = late.await.unwrap();
    let markers: Vec<String> = set_cookies(&last).into_iter().filter(|c| c.starts_with("bbc_cw_")).collect();
    assert!(!markers.is_empty() && markers.iter().all(|c| c.starts_with("bbc_cw_1796723970000=1;")), "{markers:?}");
}

#[tokio::test]
async fn an_event_whose_time_cannot_be_read_never_decides_the_cookie() {
    // CodeRabbit #321: its arrival time would make a batch from before the withdrawal look newer than it.
    let e = engine();
    let mut unread = at(2, "page_viewed", "granted", "2026-12-08T09:59:56.000Z");
    unread["ts"] = json!("not a time");
    let body = batch(vec![at(1, "chat_channel_given", "granted", "2026-12-08T09:59:50.000Z"), unread]);
    let (_, answer, headers) = post(&e, &body, &[("cookie", "bbc_cw_1796723995000=1")]).await;
    assert_eq!(answer["refused"], json!([{"event_id": id(2), "reason": "ts"}]));
    assert!(set_cookies(&headers).is_empty(), "{:?}", set_cookies(&headers));
    assert_eq!(written(&e)[0].0[0].visitor_id, SID);
}

#[tokio::test]
async fn the_batch_s_consents_are_read_by_the_page_s_clock_and_a_tie_goes_to_the_denial() {
    // CodeRabbit #321: a denial at :30 sent before a grant at :20, then before one at the same time: the denial is the
    // newer and decides. Control: a grant at :40 is newer than the denial and stands. The denial is a withdrawal
    // either way: its marker is set, the :40 grant's cookie too.
    for (granted_at, given) in
        [("2026-12-08T09:59:20.000Z", false), ("2026-12-08T09:59:30.000Z", false), ("2026-12-08T09:59:40.000Z", true)]
    {
        let e = engine();
        let body = batch(vec![
            at(1, "page_viewed", "denied", "2026-12-08T09:59:30.000Z"),
            at(2, "chat_channel_given", "granted", granted_at),
        ]);
        let (_, _, headers) = post(&e, &body, &[]).await;
        let set = set_cookies(&headers);
        assert_eq!(
            set.iter().any(|c| c.starts_with("bbc_vid=") && !c.starts_with("bbc_vid=;")),
            given,
            "{granted_at}: {set:?}"
        );
        assert!(set.iter().any(|c| c.starts_with("bbc_cw_1796723970000=1;")), "{granted_at}: {set:?}");
        assert_eq!(written(&e)[0].0[0].visitor_id != SID, given, "{granted_at}");
    }
}

#[tokio::test]
async fn a_consent_after_a_denial_that_is_no_grant_never_hides_the_withdrawal() {
    // CodeRabbit #321: a denial at :30 followed at :40 by a consent the contract does not know (refused by the checks),
    // or by an unknown one. The withdrawal is kept either way, and a grant from :20 sent again sets no cookie.
    for after in ["maybe", "unknown"] {
        let e = engine();
        let mut jar = Jar::default();
        let body = batch(vec![
            at(1, "page_viewed", "denied", "2026-12-08T09:59:30.000Z"),
            at(2, "page_viewed", after, "2026-12-08T09:59:40.000Z"),
        ]);
        let (_, answer, headers) = post(&e, &body, &[]).await;
        let refused = if after == "maybe" { json!([{"event_id": id(2), "reason": "consent"}]) } else { json!([]) };
        assert_eq!(answer["refused"], refused, "{after}");
        jar.take(&headers);
        assert_eq!(jar.withdrawn(), Some(1_796_723_970_000), "{after}: {:?}", jar.0);
        let granted_before = batch(vec![at(3, "chat_channel_given", "granted", "2026-12-08T09:59:20.000Z")]);
        let (_, _, headers) = post(&e, &granted_before, &[("cookie", &jar.header())]).await;
        jar.take(&headers);
        assert!(!jar.0.contains_key(COOKIE_NAME), "{after}: {:?}", jar.0);
        assert_eq!(written(&e).last().unwrap().0[0].visitor_id, SID, "{after}");
    }
}

#[tokio::test]
async fn a_withdrawal_heard_while_a_lead_waits_takes_the_visitor_from_the_rows_after_it() {
    // CodeRabbit #321: two leads given with consent in one batch; the first waits on its INSERT while the page
    // withdraws. The first row keeps the visitor (it was underway); the second, started after, is the session's.
    // Control: with no withdrawal, both keep it.
    for withdrawn in [true, false] {
        let e = engine();
        let visitor = "0193a9b2-0000-7000-8000-0000000000ae";
        let had = format!("bbc_vid={visitor}");
        let held = e.sink.gate.lock().await;
        let leads = batch(vec![
            at(1, "quote_form_submitted", "granted", "2026-12-08T09:59:50.000Z"),
            at(2, "quote_form_submitted", "granted", "2026-12-08T09:59:51.000Z"),
        ]);
        let waiting = waiting_on_its_insert(&e, &leads, Some(&had)).await;
        if withdrawn {
            post(&e, &batch(vec![at(3, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)])
                .await;
        }
        drop(held);
        let (status, answer, _) = waiting.await.unwrap();
        assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(2)), "{withdrawn}");
        let rows: Vec<(String, String)> =
            written(&e).iter().map(|(rows, _)| (rows[0].event_id.clone(), rows[0].visitor_id.clone())).collect();
        let second = if withdrawn { SID } else { visitor };
        assert_eq!(rows, [(id(1), visitor.to_string()), (id(2), second.to_string())], "{withdrawn}");
    }
}

const OTHER_SID: &str = "0193a9b2-0000-7000-8000-000000000002";
const THIRD_SID: &str = "0193a9b2-0000-7000-8000-000000000003";

#[tokio::test]
async fn a_withdrawal_known_by_another_session_of_the_batch_takes_the_visitor_too() {
    // CodeRabbit #321: no cookie yet. Two leads given with consent, the newer one (session B, :51) first in the batch
    // and waiting on its INSERT, the older (session A, :50) after it. Meanwhile the page withdraws in session A,
    // also without the cookie: the withdrawal is known by session A alone. The row of session A, started after, is
    // the session's, and the answer sets no cookie. Controls: no withdrawal, and one of a session the batch does not
    // name: both rows keep the visitor the answer sets.
    for withdrawn_in in [Some(SID), None, Some(THIRD_SID)] {
        let e = engine();
        let held = e.sink.gate.lock().await;
        let leads = batch(vec![
            in_session(at(1, "quote_form_submitted", "granted", "2026-12-08T09:59:51.000Z"), OTHER_SID),
            at(2, "quote_form_submitted", "granted", "2026-12-08T09:59:50.000Z"),
        ]);
        let waiting = waiting_on_its_insert(&e, &leads, None).await;
        if let Some(session) = withdrawn_in {
            let denial = in_session(at(3, "page_viewed", "denied", "2026-12-08T09:59:55.000Z"), session);
            post(&e, &batch(vec![denial]), &[]).await;
        }
        drop(held);
        let (status, answer, headers) = waiting.await.unwrap();
        assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(2)), "{withdrawn_in:?}");
        let w = written(&e);
        let (first, second) = (&w[0].0[0], &w[1].0[0]);
        assert_eq!((first.event_id.clone(), second.event_id.clone()), (id(1), id(2)));
        // The first was under way when the withdrawal came: it keeps the visitor the request made.
        assert!(first.has_visitor(), "{withdrawn_in:?}");
        let set = set_cookies(&headers);
        if withdrawn_in == Some(SID) {
            assert_eq!(second.visitor_id, SID);
            assert!(set.iter().all(|c| !c.starts_with("bbc_vid=")), "{set:?}");
            assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], 1);
        } else {
            assert_eq!(second.visitor_id, first.visitor_id, "{withdrawn_in:?}");
            assert!(set.iter().any(|c| c.starts_with(&format!("bbc_vid={};", first.visitor_id))), "{set:?}");
            assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], 0, "{withdrawn_in:?}");
        }
    }
}

#[tokio::test]
async fn a_row_in_the_buffer_loses_its_visitor_to_a_withdrawal_heard_before_its_batch_is_written() {
    // CodeRabbit #321: a page view given with consent waits in the buffer; the page withdraws; the batch is written
    // after. Its row is the session's alone. Controls: no withdrawal, and a withdrawal from before the consent
    // (withdrawn at :55, given again at :58): the row keeps the visitor.
    let visitor = "0193a9b2-0000-7000-8000-0000000000b1";
    let had = format!("bbc_vid={visitor}");
    for (given, withdrawn, kept) in [
        ("2026-12-08T09:59:50.000Z", Some("2026-12-08T09:59:55.000Z"), false),
        ("2026-12-08T09:59:50.000Z", None, true),
        ("2026-12-08T09:59:58.000Z", Some("2026-12-08T09:59:55.000Z"), true),
    ] {
        let e = engine();
        let denial = withdrawn.map(|ts| batch(vec![at(2, "page_viewed", "denied", ts)]));
        if let Some(denial) = denial.as_ref().filter(|_| kept) {
            // The withdrawal first, as the page sent them.
            post(&e, denial, &[("cookie", &had)]).await;
            assert_eq!(e.app.lanes.flush().await, Ok(1));
        }
        let headers: Vec<(&str, &str)> = vec![("cookie", &had)];
        let (_, answer, _) = post(&e, &batch(vec![at(1, "page_viewed", "granted", given)]), &headers).await;
        assert_eq!(answer["accepted"], 1);
        if let Some(denial) = denial.as_ref().filter(|_| !kept) {
            post(&e, denial, &[("cookie", &had)]).await;
        }
        // A flush that fails is the test failing, with the sink's error (CodeRabbit #321).
        while e.app.lanes.flush().await.unwrap() > 0 {}
        let rows: Vec<Row> = written(&e).into_iter().flat_map(|(rows, _)| rows).collect();
        let row = rows.iter().find(|r| r.event_id == id(1)).unwrap();
        let expected = if kept { visitor } else { SID };
        assert_eq!(row.visitor_id, expected, "{given} {withdrawn:?}");
        // What the page said then stays on the row.
        assert_eq!(row.consent, "granted");
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], u64::from(!kept), "{given} {withdrawn:?}");
    }
}

#[tokio::test]
async fn a_row_buffered_while_a_lead_waits_loses_its_visitor_and_the_lead_under_way_keeps_it() {
    // CodeRabbit #321, the case as found: one request holds a page view (buffered) and a lead (waiting on its
    // INSERT); the page withdraws meanwhile. The lead's INSERT was under way: its row keeps the visitor. The page
    // view, written with the next batch, does not.
    let e = engine();
    let visitor = "0193a9b2-0000-7000-8000-0000000000b2";
    let had = format!("bbc_vid={visitor}");
    let held = e.sink.gate.lock().await;
    let both = batch(vec![
        at(1, "page_viewed", "granted", "2026-12-08T09:59:50.000Z"),
        at(2, "quote_form_submitted", "granted", "2026-12-08T09:59:51.000Z"),
    ]);
    let waiting = waiting_on_its_insert(&e, &both, Some(&had)).await;
    post(&e, &batch(vec![at(3, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)]).await;
    drop(held);
    assert_eq!(waiting.await.unwrap().1["accepted"], 2);
    assert_eq!(e.app.lanes.flush().await, Ok(2));
    let rows: Vec<Row> = written(&e).into_iter().flat_map(|(rows, _)| rows).collect();
    let visitors: Vec<(String, String)> = rows.iter().map(|r| (r.event_id.clone(), r.visitor_id.clone())).collect();
    assert_eq!(visitors, [(id(2), visitor.to_string()), (id(1), SID.to_string()), (id(3), SID.to_string())]);
    assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], 1);
}

#[tokio::test]
async fn a_batch_tried_again_after_a_withdrawal_goes_without_the_visitor() {
    // A batch ClickHouse did not take waits for its next try; the page withdraws meanwhile. The retry is an INSERT
    // that starts after the withdrawal was heard: its row is the session's alone. Control: no withdrawal.
    for withdrawn in [true, false] {
        let e = engine();
        let visitor = "0193a9b2-0000-7000-8000-0000000000b3";
        let had = format!("bbc_vid={visitor}");
        post(&e, &batch(vec![at(1, "page_viewed", "granted", "2026-12-08T09:59:50.000Z")]), &[("cookie", &had)]).await;
        e.sink.down.store(true, Ordering::SeqCst);
        assert!(e.app.lanes.flush().await.is_err());
        e.sink.down.store(false, Ordering::SeqCst);
        if withdrawn {
            post(&e, &batch(vec![at(2, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)])
                .await;
        }
        assert_eq!(e.app.lanes.flush().await, Ok(1));
        let (rows, sent_as) = written(&e)[0].clone();
        assert_eq!(rows[0].visitor_id, if withdrawn { SID } else { visitor }, "{withdrawn}");
        // The token is the ids': the same batch, whoever its rows name.
        assert_eq!(sent_as, token(&rows));
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], u64::from(withdrawn), "{withdrawn}");
    }
}

#[tokio::test]
async fn a_retry_that_finds_its_row_written_counts_no_row_withheld() {
    // CodeRabbit #321: ClickHouse took the batch and its answer was lost; the page withdraws; the retry takes the
    // visitor from its copy, then finds the row in the table and sends nothing. The table holds the row as first sent,
    // with the visitor: nothing was written as the session's, and nothing is counted. Control: the first try did not
    // land (ClickHouse down), and the retry writes the row as the session's alone: counted once.
    for landed in [true, false] {
        let e = engine();
        let visitor = "0193a9b2-0000-7000-8000-0000000000b7";
        let had = format!("bbc_vid={visitor}");
        post(&e, &batch(vec![at(1, "page_viewed", "granted", "2026-12-08T09:59:50.000Z")]), &[("cookie", &had)]).await;
        let failure = if landed { &e.sink.answer_lost } else { &e.sink.down };
        failure.store(true, Ordering::SeqCst);
        assert!(e.app.lanes.flush().await.is_err());
        failure.store(false, Ordering::SeqCst);
        post(&e, &batch(vec![at(2, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)]).await;
        assert_eq!(e.app.lanes.flush().await, Ok(usize::from(!landed)), "{landed}");
        let row = written(&e).into_iter().flat_map(|(rows, _)| rows).find(|r| r.event_id == id(1)).unwrap();
        assert_eq!(row.visitor_id, if landed { visitor } else { SID }, "{landed}");
        let h = health(&e).await;
        assert_eq!(
            (h["consent"]["rows_visitor_withheld"].clone(), h["rest"]["rows_already_written"].clone()),
            (json!(u64::from(!landed)), json!(u64::from(landed))),
            "{landed}"
        );
        // The withdrawal's own row names no visitor: the next batch writes it, and the count stays.
        assert_eq!(e.app.lanes.flush().await, Ok(1));
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], u64::from(!landed), "{landed}");
    }
}

#[tokio::test]
async fn a_row_the_full_buffer_refuses_is_not_counted_withheld() {
    // CodeRabbit #321: a lead waits on its INSERT, the page withdraws, and the page view after the lead, now the
    // session's alone, finds the buffer full: 503, and the page sends it again. No row was written as the session's,
    // and none is counted. Control: room in the buffer; the page view counts once its batch is written, not before.
    for full in [true, false] {
        let e = engine_with(Config { buffer_rows: 2, ..Config::for_tests() });
        let visitor = "0193a9b2-0000-7000-8000-0000000000b8";
        let had = format!("bbc_vid={visitor}");
        if full {
            // Another visit's row takes one place; the withdrawal's own row takes the other.
            let other = in_session(at(9, "page_viewed", "unknown", "2026-12-08T09:59:40.000Z"), OTHER_SID);
            assert_eq!(post(&e, &batch(vec![other]), &[]).await.1["accepted"], 1);
        }
        let held = e.sink.gate.lock().await;
        let both = batch(vec![
            at(1, "quote_form_submitted", "granted", "2026-12-08T09:59:50.000Z"),
            at(2, "page_viewed", "granted", "2026-12-08T09:59:51.000Z"),
        ]);
        let waiting = waiting_on_its_insert(&e, &both, Some(&had)).await;
        post(&e, &batch(vec![at(3, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)]).await;
        drop(held);
        let (status, answer, _) = waiting.await.unwrap();
        let expected = if full { (StatusCode::SERVICE_UNAVAILABLE, json!(1)) } else { (StatusCode::OK, json!(2)) };
        assert_eq!((status, answer["accepted"].clone()), expected, "{full}");
        let h = health(&e).await;
        assert_eq!(h["rest"]["rows_refused_full"], u64::from(full), "{full}");
        // Nothing of it is written yet, whatever the buffer did with it.
        assert_eq!(h["consent"]["rows_visitor_withheld"], 0, "{full}");
        while e.app.lanes.flush().await.unwrap() > 0 {}
        let rows: Vec<Row> = written(&e).into_iter().flat_map(|(rows, _)| rows).collect();
        // The lead was under way: it keeps the visitor.
        assert_eq!(rows.iter().find(|r| r.event_id == id(1)).unwrap().visitor_id, visitor);
        let page_view = rows.iter().find(|r| r.event_id == id(2));
        assert_eq!(page_view.map(|r| r.visitor_id.as_str()), if full { None } else { Some(SID) }, "{full}");
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], u64::from(!full), "{full}");
    }
}

#[tokio::test]
async fn a_withdrawal_heard_while_a_batch_s_insert_is_under_way_leaves_its_rows_the_visitor() {
    // CodeRabbit #321: the batch was admitted (its rows asked a last time under the withdrawals' gate) and waits on
    // ClickHouse when the page withdraws. The withdrawal is heard after the admission: the batch's row keeps the
    // visitor, given with consent; the row behind it in the buffer, written with the next batch, does not.
    let e = engine();
    let visitor = "0193a9b2-0000-7000-8000-0000000000ba";
    let had = format!("bbc_vid={visitor}");
    post(&e, &batch(vec![at(1, "page_viewed", "granted", "2026-12-08T09:59:50.000Z")]), &[("cookie", &had)]).await;
    let held = e.sink.gate.lock().await;
    let lanes = e.app.lanes.clone();
    let flush = tokio::spawn(async move { lanes.flush().await });
    let give_up = std::time::Instant::now() + Duration::from_secs(5);
    while e.sink.waiting.load(Ordering::SeqCst) == 0 {
        assert!(std::time::Instant::now() < give_up && !flush.is_finished(), "the batch never reached its INSERT");
        tokio::task::yield_now().await;
    }
    post(&e, &batch(vec![at(2, "page_viewed", "granted", "2026-12-08T09:59:51.000Z")]), &[("cookie", &had)]).await;
    post(&e, &batch(vec![at(3, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)]).await;
    drop(held);
    assert_eq!(flush.await.unwrap(), Ok(1));
    assert_eq!(e.app.lanes.flush().await, Ok(2));
    let rows: Vec<Row> = written(&e).into_iter().flat_map(|(rows, _)| rows).collect();
    let visitors: Vec<(String, String)> = rows.iter().map(|r| (r.event_id.clone(), r.visitor_id.clone())).collect();
    assert_eq!(visitors, [(id(1), visitor.to_string()), (id(2), SID.to_string()), (id(3), SID.to_string())]);
    assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], 1);
}

/// The clock of the one test below: ClickHouse stays away for longer than the engine remembers a withdrawal.
static AWAY_MS: AtomicI64 = AtomicI64::new(1_796_724_000_000);

fn away_clock() -> i64 {
    AWAY_MS.load(Ordering::SeqCst)
}

#[tokio::test]
async fn rows_waiting_while_clickhouse_is_away_lose_the_visitor_before_the_withdrawal_is_forgotten() {
    // ClickHouse is away for longer than the engine remembers a withdrawal (5 minutes). A batch waits on its retry
    // and a row waits behind it in the buffer; the page withdraws. The next try, which fails too, has already taken
    // the visitor from both: when ClickHouse is back and the withdrawal long forgotten, neither row names it.
    // Control: no withdrawal, and both keep the visitor through the same wait.
    for withdrawn in [false, true] {
        let e = engine_on(Config::for_tests(), away_clock);
        let visitor = "0193a9b2-0000-7000-8000-0000000000b5";
        let had = format!("bbc_vid={visitor}");
        post(&e, &batch(vec![at(1, "page_viewed", "granted", "2026-12-08T09:59:50.000Z")]), &[("cookie", &had)]).await;
        e.sink.down.store(true, Ordering::SeqCst);
        assert!(e.app.lanes.flush().await.is_err());
        post(&e, &batch(vec![at(2, "page_viewed", "granted", "2026-12-08T09:59:51.000Z")]), &[("cookie", &had)]).await;
        if withdrawn {
            post(&e, &batch(vec![at(3, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)])
                .await;
        }
        // Still away: this try's lookup fails, and nothing is written.
        assert!(e.app.lanes.flush().await.is_err());
        assert!(written(&e).is_empty());
        AWAY_MS.fetch_add(bbc_engine::withdrawals::KEEP_MS + 2 * 60_000, Ordering::SeqCst);
        e.sink.down.store(false, Ordering::SeqCst);
        while e.app.lanes.flush().await.unwrap() > 0 {}
        let rows: Vec<Row> = written(&e).into_iter().flat_map(|(rows, _)| rows).collect();
        let named: Vec<&str> = [id(1), id(2)]
            .iter()
            .map(|i| rows.iter().find(|r| &r.event_id == i).unwrap().visitor_id.as_str())
            .collect();
        assert_eq!(named, if withdrawn { [SID, SID] } else { [visitor, visitor] }, "{withdrawn}");
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], if withdrawn { 2 } else { 0 });
    }
}

/// The clock of the one test below: each part of a batch's lookup moves it on.
static PARTS_MS: AtomicI64 = AtomicI64::new(1_796_724_000_000);

fn parts_clock() -> i64 {
    PARTS_MS.load(Ordering::SeqCst)
}

#[tokio::test]
async fn a_withdrawal_heard_during_a_long_lookup_reaches_the_rows_before_it_is_forgotten() {
    // CodeRabbit #321: a batch tried before is looked up 1,000 ids at a time. 2,500 rows are three parts, and here
    // each takes 150 s, 450 s in all: longer than the engine remembers a withdrawal (5 minutes). The page withdraws
    // during the first part. Asked only before the lookup and as the INSERT starts, the rows would be written with the
    // visitor; asked before each part, they are the session's. Control: no withdrawal, and they keep it.
    for withdrawn in [false, true] {
        let e = engine_on(Config::for_tests(), parts_clock);
        let visitor = "0193a9b2-0000-7000-8000-0000000000b6";
        let had = format!("bbc_vid={visitor}");
        for chunk in 0..13u32 {
            let events: Vec<Value> = (0..200u32)
                .map(|i| chunk * 200 + i)
                .filter(|n| *n < 2_500)
                .map(|n| at(10_000 + n, "page_viewed", "granted", "2026-12-08T09:59:50.000Z"))
                .collect();
            let (_, answer, _) = post(&e, &batch(events.clone()), &[("cookie", &had)]).await;
            assert_eq!(answer["accepted"], json!(events.len()));
        }
        e.sink.down.store(true, Ordering::SeqCst);
        assert!(e.app.lanes.flush().await.is_err());
        e.sink.down.store(false, Ordering::SeqCst);
        *e.sink.lookup_takes.lock().unwrap() = Some((&PARTS_MS, 150_000));
        let held = e.sink.lookup_gate.lock().await;
        let lanes = e.app.lanes.clone();
        let flush = tokio::spawn(async move { lanes.flush().await });
        let give_up = std::time::Instant::now() + Duration::from_secs(5);
        while e.sink.looking.load(Ordering::SeqCst) == 0 {
            assert!(std::time::Instant::now() < give_up && !flush.is_finished(), "the lookup never started");
            tokio::task::yield_now().await;
        }
        if withdrawn {
            post(&e, &batch(vec![at(3, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)])
                .await;
        }
        drop(held);
        assert_eq!(flush.await.unwrap(), Ok(2_500));
        assert_eq!(e.sink.parts_looked.load(Ordering::SeqCst), 3);
        let rows = written(&e)[0].0.clone();
        assert_eq!(rows.len(), 2_500);
        let expected = if withdrawn { SID } else { visitor };
        assert!(rows.iter().all(|r| r.visitor_id == expected), "{withdrawn}");
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], if withdrawn { 2_500 } else { 0 });
    }
}

/// The clock of the one test below: moved past the time a withdrawal is kept, between two batches.
static ADMITTED_MS: AtomicI64 = AtomicI64::new(1_796_724_000_000);

fn admitted_clock() -> i64 {
    ADMITTED_MS.load(Ordering::SeqCst)
}

#[tokio::test]
async fn the_rows_behind_a_batch_are_asked_again_as_its_insert_is_admitted() {
    // CodeRabbit #321: a batch tried before is looked up, a row waits behind it in the buffer, and the page withdraws
    // during the lookup's last part. Every waiting row is asked as the INSERT is admitted, the buffer's too: the row
    // behind loses the visitor then, not at the next batch, by which time the engine may have forgotten the
    // withdrawal (here it has: the clock moves past the time one is kept). Control: no withdrawal, and both keep it.
    for withdrawn in [false, true] {
        let e = engine_on(Config::for_tests(), admitted_clock);
        let visitor = "0193a9b2-0000-7000-8000-0000000000bb";
        let had = format!("bbc_vid={visitor}");
        post(&e, &batch(vec![at(1, "page_viewed", "granted", "2026-12-08T09:59:50.000Z")]), &[("cookie", &had)]).await;
        e.sink.down.store(true, Ordering::SeqCst);
        assert!(e.app.lanes.flush().await.is_err());
        e.sink.down.store(false, Ordering::SeqCst);
        post(&e, &batch(vec![at(2, "page_viewed", "granted", "2026-12-08T09:59:51.000Z")]), &[("cookie", &had)]).await;
        let held = e.sink.lookup_gate.lock().await;
        let lanes = e.app.lanes.clone();
        let flush = tokio::spawn(async move { lanes.flush().await });
        let give_up = std::time::Instant::now() + Duration::from_secs(5);
        while e.sink.looking.load(Ordering::SeqCst) == 0 {
            assert!(std::time::Instant::now() < give_up && !flush.is_finished(), "the lookup never started");
            tokio::task::yield_now().await;
        }
        if withdrawn {
            post(&e, &batch(vec![at(3, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)])
                .await;
        }
        drop(held);
        assert_eq!(flush.await.unwrap(), Ok(1));
        ADMITTED_MS.fetch_add(bbc_engine::withdrawals::KEEP_MS + 2 * 60_000, Ordering::SeqCst);
        while e.app.lanes.flush().await.unwrap() > 0 {}
        let rows: Vec<Row> = written(&e).into_iter().flat_map(|(rows, _)| rows).collect();
        let named: Vec<&str> = [id(1), id(2)]
            .iter()
            .map(|i| rows.iter().find(|r| &r.event_id == i).unwrap().visitor_id.as_str())
            .collect();
        assert_eq!(named, if withdrawn { [SID, SID] } else { [visitor, visitor] }, "{withdrawn}");
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], if withdrawn { 2 } else { 0 });
    }
}

#[tokio::test]
async fn a_withdrawal_heard_during_a_lead_s_lookup_takes_the_visitor_before_its_insert() {
    // The lookup before a lead's INSERT can take seconds. A withdrawal heard by the time the INSERT starts: the row
    // is the session's alone, and the answer sets no cookie. Control: no withdrawal.
    for withdrawn in [true, false] {
        let e = engine();
        let visitor = "0193a9b2-0000-7000-8000-0000000000b4";
        let had = format!("bbc_vid={visitor}");
        let held = e.sink.lookup_gate.lock().await;
        let lead = batch(vec![at(1, "quote_form_submitted", "granted", "2026-12-08T09:59:50.000Z")]);
        let task = tokio::spawn(answer(e.app.clone(), request(&lead, &[("cookie", &had)])));
        let give_up = std::time::Instant::now() + Duration::from_secs(5);
        while e.sink.looking.load(Ordering::SeqCst) == 0 {
            assert!(std::time::Instant::now() < give_up && !task.is_finished(), "the lead never reached its lookup");
            tokio::task::yield_now().await;
        }
        if withdrawn {
            post(&e, &batch(vec![at(2, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)])
                .await;
        }
        drop(held);
        let (status, _, headers) = task.await.unwrap();
        assert_eq!(status, StatusCode::OK);
        assert_eq!(written(&e)[0].0[0].visitor_id, if withdrawn { SID } else { visitor }, "{withdrawn}");
        let set = set_cookies(&headers);
        assert_eq!(set.iter().any(|c| c.starts_with(&format!("bbc_vid={visitor};"))), !withdrawn, "{set:?}");
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], u64::from(withdrawn));
    }
}

#[tokio::test]
async fn a_lead_whose_request_is_dropped_mid_write_is_not_left_being_written() {
    // CodeRabbit #321: the client goes while its lead's INSERT waits. The copy it sends later is looked up and
    // written, not told "being written" for a day.
    let e = engine();
    let body = batch(vec![event(1, "quote_form_submitted", "granted")]);
    let held = e.sink.gate.lock().await;
    let gone = waiting_on_its_insert(&e, &body, None).await;
    gone.abort();
    assert!(gone.await.unwrap_err().is_cancelled());
    drop(held);
    let (status, answer, _) = post(&e, &body, &[]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(1)));
    assert_eq!((written(&e).len(), health(&e).await["money"]["resent_while_writing"].clone()), (1, json!(0)));
}

#[tokio::test(start_paused = true)]
async fn a_request_s_money_writes_stop_at_its_time_budget() {
    // CodeRabbit #321: withdrawals are kept 5 minutes, so no answer is decided later than 60 s after its request
    // came. Each lookup and INSERT takes 25 s here: the first lead is written, the second cut, the third not tried.
    let e = engine();
    e.sink.slow_ms.store(25_000, Ordering::SeqCst);
    let started = Instant::now();
    let (status, answer, _) =
        post(&e, &batch((1..=3).map(|n| event(n, "quote_form_submitted", "granted")).collect()), &[]).await;
    assert_eq!(Instant::now() - started, bbc_engine::routes::REQUEST_BUDGET);
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::SERVICE_UNAVAILABLE, json!(1)));
    assert_eq!((written(&e).len(), health(&e).await["money"]["out_of_time"].clone()), (1, json!(2)));
}

#[tokio::test]
async fn once_the_writer_has_looked_for_the_last_time_no_row_is_taken() {
    // CodeRabbit #321: a request still running past the stop's deadline cannot add a row nobody will write.
    let e = engine();
    e.app.lanes.close();
    let (status, answer, _) = post(&e, &batch(vec![event(1, "page_viewed", "granted")]), &[]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::SERVICE_UNAVAILABLE, json!(0)));
    assert_eq!((e.app.lanes.buffered(), health(&e).await["rest"]["rows_refused_stopping"].clone()), (0, json!(1)));
}

#[tokio::test]
async fn health_shows_the_batch_while_clickhouse_has_not_answered() {
    // CodeRabbit #321: the write holds the batch; /health still counts its rows.
    let e = engine();
    post(&e, &batch((1..=3).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    let held = e.sink.gate.lock().await;
    let lanes = e.app.lanes.clone();
    let flush = tokio::spawn(async move { lanes.flush().await });
    let give_up = std::time::Instant::now() + Duration::from_secs(5);
    while e.sink.waiting.load(Ordering::SeqCst) == 0 {
        assert!(std::time::Instant::now() < give_up && !flush.is_finished(), "the batch never reached its INSERT");
        tokio::task::yield_now().await;
    }
    let h = health(&e).await;
    assert_eq!((h["rest"]["pending"].clone(), e.app.lanes.buffered()), (json!(3), 0));
    assert_eq!(h["rest"]["oldest_waiting_ms"], json!(clock()), "the batch's rows, taken at the engine's clock");
    drop(held);
    assert_eq!(flush.await.unwrap(), Ok(3));
    let h = health(&e).await;
    assert_eq!((h["rest"]["pending"].clone(), h["rest"]["oldest_waiting_ms"].clone()), (json!(0), json!(null)));
}

static TAKEN_MS: AtomicI64 = AtomicI64::new(1_796_724_000_000);

fn taken_clock() -> i64 {
    TAKEN_MS.load(Ordering::SeqCst)
}

#[tokio::test]
async fn health_shows_when_the_engine_took_the_oldest_row_it_still_holds() {
    // CodeRabbit #321: a visitor's erasure waits until the engine holds no row taken before it (clickhouse/README.md,
    // 6.2). /health says when it took the oldest it holds: in the buffer, or in a batch ClickHouse refused, under a
    // newer row in the buffer. Control: once all is written, null.
    let e = engine_on(Config::for_tests(), taken_clock);
    let start = taken_clock();
    let oldest = |h: Value| h["rest"]["oldest_waiting_ms"].clone();
    assert_eq!(oldest(health(&e).await), json!(null), "nothing held");
    post(&e, &batch(vec![event(1, "page_viewed", "granted")]), &[]).await;
    TAKEN_MS.store(start + 60_000, Ordering::SeqCst);
    post(&e, &batch(vec![event(2, "page_viewed", "granted")]), &[]).await;
    assert_eq!(oldest(health(&e).await), json!(start), "the buffer's oldest");
    e.sink.down.store(true, Ordering::SeqCst);
    assert!(e.app.lanes.flush().await.is_err(), "ClickHouse refuses the batch: it waits, tried");
    TAKEN_MS.store(start + 120_000, Ordering::SeqCst);
    post(&e, &batch(vec![event(3, "page_viewed", "granted")]), &[]).await;
    assert_eq!(
        (oldest(health(&e).await), e.app.lanes.counts()),
        (json!(start), (1, 2)),
        "the batch's, not the buffer's"
    );
    e.sink.down.store(false, Ordering::SeqCst);
    assert_eq!(e.app.lanes.flush().await, Ok(2));
    assert_eq!(oldest(health(&e).await), json!(start + 120_000), "the batch written: the buffer's row");
    assert_eq!(e.app.lanes.flush().await, Ok(1));
    assert_eq!(oldest(health(&e).await), json!(null), "control: all written");
}

const OTHER_SITE: &str = "https://businessclass-tickets.com";

/// An engine that takes the pages of both sites, as the default ENGINE_ALLOWED_ORIGINS does.
fn engine_for_both_sites() -> Engine {
    let allowed = [SITE, "https://www.buybusinessclass.com", OTHER_SITE].map(String::from).to_vec();
    engine_with(Config { allowed_origins: allowed, ..Config::for_tests() })
}

/// A batch sent from a page of `origin`, with these headers.
async fn post_from(e: &Engine, origin: &str, body: &Value, headers: &[(&str, &str)]) -> (StatusCode, HeaderMap) {
    let mut req = Request::post("/e").header(header::ORIGIN, origin).header(header::USER_AGENT, PHONE_UA);
    if !headers.iter().any(|(k, _)| k.eq_ignore_ascii_case("host")) {
        req = req.header(header::HOST, ENGINE_HOST);
    }
    for (k, v) in headers {
        req = req.header(*k, *v);
    }
    let (status, _, headers) = answer(e.app.clone(), req.body(Body::from(body.to_string())).unwrap()).await;
    (status, headers)
}

#[tokio::test]
async fn a_page_of_another_site_gets_no_visitor_and_no_cookie() {
    // CodeRabbit #321: businessclass-tickets.com sends to e.buybusinessclass.com, another site, and the browser keeps
    // no SameSite=Lax cookie the engine sets it: a visitor made for each batch split one visitor in as many. Its rows
    // go as the session's alone, and no cookie is set, whether the browser says cross-site or says nothing. What the
    // browser says wins over the origin: a page of the engine's site it says is cross-site (the engine reached at
    // another host than its site's) keeps none either.
    let e = engine_for_both_sites();
    for (n, origin, says) in [(1, OTHER_SITE, Some("cross-site")), (2, OTHER_SITE, None), (3, SITE, Some("cross-site"))]
    {
        let headers: Vec<(&str, &str)> = says.map(|s| ("sec-fetch-site", s)).into_iter().collect();
        let (status, got) = post_from(&e, origin, &batch(vec![event(n, "page_viewed", "granted")]), &headers).await;
        assert_eq!((status, set_cookies(&got)), (StatusCode::OK, Vec::<String>::new()), "{origin} {says:?}");
    }
    assert_eq!(e.app.lanes.flush().await, Ok(3));
    let visitors: Vec<String> = written(&e).into_iter().flat_map(|(rows, _)| rows).map(|r| r.visitor_id).collect();
    assert_eq!(visitors, [SID, SID, SID], "the session's alone, one visitor for all its batches");
    assert_eq!(health(&e).await["consent"]["cookies_not_kept"], json!(3));
}

#[tokio::test]
async fn control_a_page_of_the_engine_s_site_keeps_its_visitor() {
    // Rule 5: a page the browser says is of the engine's site (a page of businessclass-tickets.com too, once it sends
    // to a host of its own site), one of the engine's site from a browser that says nothing, and a request that
    // brings the engine's cookie (whatever it says) keep the visitor.
    let e = engine_for_both_sites();
    let pages = [
        (1, SITE, Some("same-site")),
        (2, "https://www.buybusinessclass.com", None),
        (4, OTHER_SITE, Some("same-site")),
    ];
    for (n, origin, says) in pages {
        let headers: Vec<(&str, &str)> = says.map(|s| ("sec-fetch-site", s)).into_iter().collect();
        let (_, got) = post_from(&e, origin, &batch(vec![event(n, "page_viewed", "granted")]), &headers).await;
        assert!(set_cookies(&got).iter().any(|c| c.starts_with("bbc_vid=") && c.contains("SameSite=Lax")), "{origin}");
    }
    let vid = "0193a9b2-1111-7111-8111-111111111111";
    let cookie = format!("{COOKIE_NAME}={vid}");
    let headers = [("sec-fetch-site", "cross-site"), ("cookie", cookie.as_str())];
    post_from(&e, OTHER_SITE, &batch(vec![event(3, "page_viewed", "granted")]), &headers).await;
    assert_eq!(e.app.lanes.flush().await, Ok(4));
    let rows: Vec<Row> = written(&e).into_iter().flat_map(|(rows, _)| rows).collect();
    let visitor = |n: u32| rows.iter().find(|r| r.event_id == id(n)).unwrap().visitor_id.clone();
    assert!([1, 2, 4].into_iter().all(|n| visitor(n) != SID), "a visitor made for each page the cookie is kept on");
    assert_eq!(visitor(3), vid, "the cookie brought is kept");
    assert_eq!(health(&e).await["consent"]["cookies_not_kept"], json!(0));
}

#[tokio::test]
async fn a_browser_that_says_nothing_is_judged_by_the_page_s_site_and_the_engine_s_address() {
    // CodeRabbit #321: with one site in the setting, an address of the engine on businessclass-tickets.com kept no
    // cookie for a browser too old to send Sec-Fetch-Site. Now the page's site and the address's must be one of the
    // sites the engine serves, and the same: each site's address keeps its pages' cookies, with no setting changed.
    let e = engine_for_both_sites();
    let kept = |got: &HeaderMap| set_cookies(got).iter().any(|c| c.starts_with("bbc_vid="));
    for (n, origin, host, keeps) in [
        (1, OTHER_SITE, "e.businessclass-tickets.com", true),
        (2, SITE, "e.buybusinessclass.com:443", true),
        (3, OTHER_SITE, ENGINE_HOST, false),
        (4, SITE, "bbc-engine.up.railway.app", false),
    ] {
        let (_, got) = post_from(&e, origin, &batch(vec![event(n, "page_viewed", "granted")]), &[("host", host)]).await;
        assert_eq!(kept(&got), keeps, "{origin} to {host}");
    }
    assert_eq!(health(&e).await["consent"]["cookies_not_kept"], json!(2));
}

#[tokio::test]
async fn a_lead_written_does_not_hide_a_batch_that_keeps_failing() {
    // CodeRabbit #321: both lanes set one flag, and a lead written cleared it while a batch ClickHouse refused still
    // waited: /health said "ok" with rows held. Each lane now has its own, and says since when it fails.
    let e = engine();
    post(&e, &batch(vec![event(1, "page_viewed", "granted")]), &[]).await;
    e.sink.down.store(true, Ordering::SeqCst);
    assert!(e.app.lanes.flush().await.is_err(), "the batch refused: it waits");
    e.sink.down.store(false, Ordering::SeqCst);
    let (status, ..) = post(&e, &batch(vec![event(2, "quote_form_submitted", "granted")]), &[]).await;
    assert_eq!(status, StatusCode::OK, "the lead is written");
    let h = health(&e).await;
    assert_eq!((h["status"].clone(), h["rest"]["pending"].clone()), (json!("degraded"), json!(1)));
    assert_eq!(
        (h["rest"]["failing_since_ms"].clone(), h["money"]["failing_since_ms"].clone()),
        (json!(clock()), json!(null))
    );
    // Control: once the batch is written, the status is ok again.
    assert_eq!(e.app.lanes.flush().await, Ok(1));
    let h = health(&e).await;
    assert_eq!((h["status"].clone(), h["rest"]["failing_since_ms"].clone()), (json!("ok"), json!(null)));
}

#[tokio::test]
async fn the_stop_starts_no_write_at_or_past_its_deadline() {
    // CodeRabbit #321: the requests in flight took the whole budget; a write started now would be cut half sent.
    let e = engine();
    post(&e, &batch((1..=3).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    let (stop, writer) = writer(&e);
    stop.send(Some(Instant::now())).unwrap();
    let left = writer.await.unwrap();
    let said = "3 rows not confirmed written at shutdown: 3 never sent, 0 in a batch tried before";
    assert!(left.as_ref().is_err_and(|e| e.starts_with(said)), "{left:?}");
    assert!(written(&e).is_empty());
}

#[tokio::test]
async fn a_lead_answered_after_the_withdrawal_s_answer_does_not_set_the_cookie_again() {
    // CodeRabbit #321: the lead waits on its INSERT; meanwhile the page withdraws consent, and that answer comes
    // first. The lead's answer, the last to arrive, neither sets the cookie nor clears the marker.
    let e = engine();
    let visitor = "0193a9b2-0000-7000-8000-0000000000aa";
    let had = format!("bbc_vid={visitor}");
    let held = e.sink.gate.lock().await;
    let lead = a_lead_waiting_on_its_insert(&e, "2026-12-08T09:59:50.000Z", Some(&had)).await;
    let (_, _, headers) =
        post(&e, &batch(vec![at(2, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)]).await;
    let set = set_cookies(&headers);
    assert!(set.iter().any(|c| c.starts_with("bbc_vid=;")) && set.iter().any(|c| c.starts_with("bbc_cw_1")));
    drop(held);
    let (status, _, headers) = lead.await.unwrap();
    let set = set_cookies(&headers);
    assert_eq!(status, StatusCode::OK);
    assert!(set.iter().all(|c| !c.starts_with(&format!("bbc_vid={visitor}"))), "{set:?}");
    assert!(set.iter().all(|c| !(c.starts_with("bbc_cw_") && c.contains("Max-Age=0"))), "{set:?}");
    // The lead was given with consent: its row keeps the visitor.
    assert_eq!(written(&e)[0].0[0].visitor_id, visitor);
    assert_eq!(health(&e).await["consent"]["cookies_held_back"], 1);
}

#[tokio::test]
async fn the_cookie_a_waiting_lead_would_have_made_is_held_back_by_its_session_s_withdrawal() {
    // No cookie yet on either batch: the withdrawal is known by the session they share.
    let e = engine();
    let held = e.sink.gate.lock().await;
    let lead = a_lead_waiting_on_its_insert(&e, "2026-12-08T09:59:50.000Z", None).await;
    post(&e, &batch(vec![at(2, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[]).await;
    drop(held);
    let (_, _, headers) = lead.await.unwrap();
    assert!(set_cookies(&headers).iter().all(|c| !c.starts_with("bbc_vid=")), "{:?}", set_cookies(&headers));
}

#[tokio::test]
async fn control_a_consent_given_after_the_withdrawal_answered_meanwhile_sets_the_cookie() {
    // Withdrawn at :55, given again at :58: the lead's newer consent stands, whatever order the answers take.
    let e = engine();
    let visitor = "0193a9b2-0000-7000-8000-0000000000ab";
    let had = format!("bbc_vid={visitor}");
    let held = e.sink.gate.lock().await;
    let lead = a_lead_waiting_on_its_insert(&e, "2026-12-08T09:59:58.000Z", Some(&had)).await;
    post(&e, &batch(vec![at(2, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]), &[("cookie", &had)]).await;
    drop(held);
    let (_, _, headers) = lead.await.unwrap();
    assert!(set_cookies(&headers).iter().any(|c| c.starts_with(&format!("bbc_vid={visitor};"))));
    assert_eq!(health(&e).await["consent"]["cookies_held_back"], 0);
}

#[tokio::test]
async fn control_a_consent_given_after_the_withdrawal_sets_the_cookie_again() {
    let e = engine();
    let marker = "bbc_cw_1796723995000=1";
    let (_, _, headers) = post(
        &e,
        &batch(vec![at(1, "chat_channel_given", "granted", "2026-12-08T09:59:58.000Z")]),
        &[("cookie", marker)],
    )
    .await;
    let set = set_cookies(&headers);
    assert!(set.iter().any(|c| c.starts_with("bbc_vid=") && !c.starts_with("bbc_vid=;")), "{set:?}");
    // The withdrawal cookie stays: a grant never removes the latest, so a late answer can never take a newer one away
    // (CodeRabbit #321).
    assert!(set.iter().all(|c| !c.starts_with("bbc_cw_")), "{set:?}");
    assert_ne!(written(&e)[0].0[0].visitor_id, SID);
}

#[tokio::test]
async fn only_our_pages_may_send_from_a_browser() {
    let e = engine();
    let req = Request::post("/e")
        .header(header::ORIGIN, "https://not-our-site.example")
        .header(header::USER_AGENT, PHONE_UA)
        .body(Body::from(batch(vec![event(1, "page_viewed", "granted")]).to_string()))
        .unwrap();
    assert_eq!(router(e.app.clone()).oneshot(req).await.unwrap().status(), StatusCode::FORBIDDEN);
    let (status, _, headers) = post(&e, &batch(vec![event(2, "page_viewed", "granted")]), &[]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(headers.get(header::ACCESS_CONTROL_ALLOW_ORIGIN).unwrap(), SITE);
    assert_eq!(headers.get(header::ACCESS_CONTROL_ALLOW_CREDENTIALS).unwrap(), "true");
    let pre = Request::options("/e").header(header::ORIGIN, SITE).body(Body::empty()).unwrap();
    let response = router(e.app.clone()).oneshot(pre).await.unwrap();
    assert_eq!(response.status(), StatusCode::NO_CONTENT);
    assert_eq!(response.headers().get(header::ACCESS_CONTROL_ALLOW_HEADERS).unwrap(), "content-type");
    assert_eq!(health(&e).await["origins_refused"], 1);
}

#[tokio::test]
async fn a_robot_s_events_are_not_a_visit_s() {
    let e = engine();
    let (status, _, _) = post(
        &e,
        &batch(vec![event(1, "page_viewed", "granted")]),
        &[("user-agent", "Mozilla/5.0 (compatible; Googlebot/2.1)")],
    )
    .await;
    assert_eq!(status, StatusCode::NO_CONTENT);
    assert_eq!(e.app.lanes.buffered(), 0);
    assert_eq!(health(&e).await["robots"], 1);
}

#[tokio::test]
async fn a_body_that_is_no_batch_is_refused_and_counted() {
    let e = engine();
    for body in [
        json!({"events": []}),
        json!({"nothing": 1}),
        json!({"events": (0..201).map(|n| event(n, "page_viewed", "granted")).collect::<Vec<_>>()}),
    ] {
        let (status, _, _) = post(&e, &body, &[]).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
    }
    assert_eq!(health(&e).await["bad_bodies"], 3);
}

#[tokio::test]
async fn the_country_and_the_city_come_from_the_host() {
    let e = engine();
    let mut started = event(1, "session_started", "granted");
    started["props"] = json!({"landing": "/flights/rome"});
    post(&e, &batch(vec![started]), &[("cf-ipcountry", "md"), ("cf-ipcity", "Chisinau")]).await;
    e.app.lanes.flush().await.unwrap();
    let row = written(&e)[0].0[0].clone();
    assert_eq!(row.country, "MD");
    assert_eq!(serde_json::from_str::<Value>(&row.props).unwrap()["city"], "Chisinau");
    post(&e, &batch(vec![event(2, "page_viewed", "granted")]), &[("cf-ipcountry", "XX")]).await;
    e.app.lanes.flush().await.unwrap();
    assert_eq!(written(&e)[1].0[0].country, "");
}

#[tokio::test]
async fn the_widget_s_posthog_names_are_taken_and_counted() {
    let e = engine();
    let (_, answer, _) = post(&e, &batch(vec![event(1, "proactive_eligible", "granted")]), &[]).await;
    assert_eq!(answer["accepted"], 1);
    e.app.lanes.flush().await.unwrap();
    assert_eq!(written(&e)[0].0[0].event, "proactive_qualified");
    assert_eq!(health(&e).await["changed"]["posthog_names"], 1);
}

/// The first seconds of December 2026: an event of November is minutes old.
fn month_start() -> i64 {
    1_796_083_205_000
}

/// A batch sent at month_start by a browser whose clock is right: no skew moves its times. batch()'s sent_at is a week
/// later, a skew the engine drops as past a week (routes::MAX_SKEW_MS), which these tests need not lean on.
fn batch_at_month_start(events: Vec<Value>) -> Value {
    let mut body = batch(events);
    body["sent_at"] = json!("2026-12-01T00:00:05.000Z");
    body
}

#[tokio::test]
async fn a_batch_holds_one_month_s_rows_so_clickhouse_writes_it_whole() {
    // CodeRabbit #321: a batch over two months is two parts in ClickHouse. One could land after a retry's lookup
    // while the other was found, and the rows left would go again under a token of their own: written twice. Rows of
    // November and December, mixed, go in two batches, one month each, each in its rows' order.
    let e = engine_on(Config::for_tests(), month_start);
    let events = vec![
        at(1, "page_viewed", "granted", "2026-11-30T23:59:57.000Z"),
        at(2, "page_viewed", "granted", "2026-12-01T00:00:01.000Z"),
        at(3, "page_viewed", "granted", "2026-11-30T23:59:58.000Z"),
        at(4, "page_viewed", "granted", "2026-12-01T00:00:02.000Z"),
    ];
    let (_, answer, _) = post(&e, &batch_at_month_start(events), &[]).await;
    assert_eq!(answer["accepted"], 4);
    assert_eq!((e.app.lanes.flush().await, e.app.lanes.flush().await), (Ok(2), Ok(2)));
    let batches: Vec<Vec<(String, String)>> = written(&e)
        .iter()
        .map(|(rows, _)| rows.iter().map(|r| (r.event_id.clone(), r.ts[..7].to_string())).collect())
        .collect();
    let row = |n, month: &str| (id(n), month.to_string());
    assert_eq!(batches, [vec![row(1, "2026-11"), row(3, "2026-11")], vec![row(2, "2026-12"), row(4, "2026-12")]]);
}

#[tokio::test]
async fn a_batch_stops_at_its_bytes_so_clickhouse_keeps_it_one_part() {
    // CodeRabbit #321: a batch must stay one block of ClickHouse's INSERT (under the 10 MiB chunk of its parallel
    // parsing) to be one part. Here a batch holds two rows' bytes: five rows of one month go in three batches, in
    // their order. Control: the bytes of all five, and they go in one.
    let size = {
        let e = engine();
        post(&e, &batch(vec![event(1, "page_viewed", "granted")]), &[]).await;
        e.app.lanes.flush().await.unwrap();
        serde_json::to_vec(&written(&e)[0].0[0]).unwrap().len() + 1
    };
    for (bytes, batches) in [(2 * size, vec![2, 2, 1]), (5 * size, vec![5])] {
        let mut cfg = Config::for_tests();
        cfg.batch_bytes = bytes;
        let e = engine_with(cfg);
        post(&e, &batch((1..=5).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
        while e.app.lanes.flush().await.unwrap() > 0 {}
        let w = written(&e);
        assert_eq!(w.iter().map(|(rows, _)| rows.len()).collect::<Vec<_>>(), batches);
        let ids: Vec<String> = w.iter().flat_map(|(rows, _)| rows.iter().map(|r| r.event_id.clone())).collect();
        assert_eq!(ids, (1..=5).map(id).collect::<Vec<_>>(), "in their order");
    }
}

#[tokio::test]
async fn a_row_past_the_bytes_keeps_its_month_s_later_rows_behind_it() {
    // CodeRabbit #321: rows of S bytes, more than S, and S again, with room for 2 S. The second does not fit after the
    // first; the third would, but waits behind the second, so the rows go in their order: [1], [2], [3]. Taking the
    // third into the first batch wrote it before the second. Control: room for the first two, and they go together,
    // the third after.
    let mut wide = event(2, "page_viewed", "granted");
    wide["page"] = json!(format!("/business-class-flights/{}", "x".repeat(200)));
    let events = || vec![event(1, "page_viewed", "granted"), wide.clone(), event(3, "page_viewed", "granted")];
    let sizes: Vec<usize> = {
        let e = engine();
        post(&e, &batch(events()), &[]).await;
        e.app.lanes.flush().await.unwrap();
        written(&e)[0].0.iter().map(|r| serde_json::to_vec(r).unwrap().len() + 1).collect()
    };
    assert!(sizes[1] > sizes[0] && sizes[2] == sizes[0], "{sizes:?}");
    for (bytes, batches) in
        [(2 * sizes[0], vec![vec![1], vec![2], vec![3]]), (sizes[0] + sizes[1], vec![vec![1, 2], vec![3]])]
    {
        let mut cfg = Config::for_tests();
        cfg.batch_bytes = bytes;
        let e = engine_with(cfg);
        post(&e, &batch(events()), &[]).await;
        while e.app.lanes.flush().await.unwrap() > 0 {}
        let got: Vec<Vec<String>> =
            written(&e).iter().map(|(rows, _)| rows.iter().map(|r| r.event_id.clone()).collect()).collect();
        let want: Vec<Vec<String>> = batches.iter().map(|b| b.iter().map(|n| id(*n)).collect()).collect();
        assert_eq!(got, want, "room for {bytes} bytes");
    }
}

#[tokio::test]
async fn control_one_month_s_rows_go_in_one_batch() {
    let e = engine_on(Config::for_tests(), month_start);
    let events = (1..=3).map(|n| at(n, "page_viewed", "granted", "2026-11-30T23:59:57.000Z")).collect();
    post(&e, &batch_at_month_start(events), &[]).await;
    assert_eq!(e.app.lanes.flush().await, Ok(3));
    let w = written(&e);
    assert_eq!(w.iter().map(|(rows, _)| rows.len()).collect::<Vec<_>>(), [3]);
    assert!(w[0].0.iter().all(|r| r.ts == "2026-11-30 23:59:57.000"), "the times kept as sent");
}

#[tokio::test]
async fn shutdown_writes_what_is_buffered() {
    let e = engine();
    post(&e, &batch((1..=3).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    let (stop, writer) = writer(&e);
    stop.send(Some(Instant::now() + Duration::from_secs(5))).unwrap();
    assert_eq!(writer.await.unwrap(), Ok(()));
    assert_eq!(written(&e).iter().map(|(r, _)| r.len()).sum::<usize>(), 3);
}

#[tokio::test]
async fn shutdown_tries_again_while_clickhouse_comes_back() {
    let e = engine();
    post(&e, &batch((1..=2).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    e.sink.down.store(true, Ordering::SeqCst);
    let (stop, writer) = writer(&e);
    stop.send(Some(Instant::now() + Duration::from_secs(5))).unwrap();
    // ClickHouse comes back only once a try has failed: a writer slow to start would otherwise find it back at its
    // first try, and the test would pass with no try again (CodeRabbit #321).
    let failed = || e.app.health.rest_batches_failed.load(Ordering::SeqCst);
    let waited = tokio::time::timeout(Duration::from_secs(4), async {
        while failed() == 0 {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await;
    assert!(waited.is_ok(), "no try failed while ClickHouse was down");
    e.sink.down.store(false, Ordering::SeqCst);
    assert_eq!(writer.await.unwrap(), Ok(()));
    assert_eq!(written(&e).iter().map(|(r, _)| r.len()).sum::<usize>(), 2);
    assert!(failed() >= 1 && e.sink.inserts.load(Ordering::SeqCst) >= 2, "a failed try, then one that wrote");
}

#[tokio::test(start_paused = true)]
async fn rows_left_unwritten_at_shutdown_are_an_error_that_says_how_many() {
    // CodeRabbit #321: the rows go with the process; the engine says so and exits with an error, never 0. On the
    // paused clock: a CI machine slow to run the writer would otherwise reach the deadline before its first try, and
    // the rows would rightly be said never sent (the case of its own test, where the deadline has passed already).
    let e = engine();
    post(&e, &batch((1..=3).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    e.sink.down.store(true, Ordering::SeqCst);
    let (stop, writer) = writer(&e);
    stop.send(Some(Instant::now() + Duration::from_millis(300))).unwrap();
    let left = writer.await.unwrap();
    // Each try's INSERT went and failed: the rows may have landed, so they are said not confirmed (CodeRabbit #321).
    let said =
        "3 rows not confirmed written at shutdown: 0 never sent, 3 in a batch tried before, which may have landed";
    assert!(left.as_ref().is_err_and(|e| e.starts_with(said)), "{left:?}");
    assert!(e.sink.inserts.load(Ordering::SeqCst) > 0, "the batch was tried");
}

#[tokio::test(start_paused = true)]
async fn a_slow_clickhouse_never_carries_the_stop_past_its_deadline() {
    // CodeRabbit #321: each answer takes 15 s (the client's limit) and is a failure; the second try would end at
    // 30 s. It is cut at the deadline, 20 s after the stop, and the rows are said lost there.
    let e = engine();
    post(&e, &batch((1..=2).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    e.sink.down.store(true, Ordering::SeqCst);
    e.sink.slow_ms.store(15_000, Ordering::SeqCst);
    let (stop, writer) = writer(&e);
    let deadline = Instant::now() + Duration::from_secs(20);
    stop.send(Some(deadline)).unwrap();
    let left = writer.await.unwrap();
    assert_eq!(Instant::now(), deadline);
    let said = "2 rows not confirmed written at shutdown: 0 never sent, 2 in a batch tried before";
    assert!(left.as_ref().is_err_and(|e| e.starts_with(said)), "{left:?}");
}

#[tokio::test(start_paused = true)]
async fn a_write_running_when_the_stop_comes_ends_by_the_deadline_too() {
    // The stop comes while a regular round waits on ClickHouse: that round does not run on past the deadline.
    let e = engine();
    post(&e, &batch((1..=2).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    e.sink.slow_ms.store(60_000, Ordering::SeqCst);
    let (stop, writer) = writer(&e);
    tokio::time::sleep(Duration::from_secs(1)).await; // the round's INSERT is on its way
    let deadline = Instant::now() + Duration::from_secs(5);
    stop.send(Some(deadline)).unwrap();
    let left = writer.await.unwrap();
    assert_eq!(Instant::now(), deadline);
    assert!(left.as_ref().is_err_and(|e| e.contains("cut")), "{left:?}");
}

#[tokio::test]
async fn a_lead_whose_answer_was_lost_is_not_written_twice() {
    // ClickHouse took the row and the answer was lost: the page is asked to send it again, and the copy that comes
    // back is found in the table, not written a second time (CodeRabbit #321).
    let e = engine();
    e.sink.answer_lost.store(true, Ordering::SeqCst);
    let body = batch(vec![event(1, "quote_form_submitted", "granted")]);
    let (status, _, _) = post(&e, &body, &[]).await;
    assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    e.sink.answer_lost.store(false, Ordering::SeqCst);
    let (status, answer, _) = post(&e, &body, &[]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(1)));
    assert_eq!(written(&e).len(), 1);
    let h = health(&e).await;
    assert_eq!((h["money"]["already_written"].clone(), h["money"]["failed"].clone()), (json!(1), json!(1)));
}

#[tokio::test]
async fn a_failed_lookup_writes_nothing_and_asks_the_page_to_send_again() {
    // CodeRabbit #321: without the lookup the token is no guarantee (it may be gone), so the INSERT does not go.
    let e = engine();
    e.sink.lookups_down.store(true, Ordering::SeqCst);
    let body = batch(vec![event(1, "quote_form_submitted", "granted")]);
    let (status, answer, _) = post(&e, &body, &[]).await;
    assert_eq!((status, answer["retry"].clone()), (StatusCode::SERVICE_UNAVAILABLE, json!(true)));
    assert!(written(&e).is_empty());
    let h = health(&e).await;
    assert_eq!((h["money"]["lookups_failed"].clone(), h["status"].clone()), (json!(1), json!("degraded")));
    // The lookups work again: the page's copy is written, once.
    e.sink.lookups_down.store(false, Ordering::SeqCst);
    let (status, _, _) = post(&e, &body, &[]).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(written(&e).len(), 1);
}

#[tokio::test]
async fn a_batch_whose_answer_was_lost_is_looked_up_before_it_is_sent_again() {
    // CodeRabbit #321: the first INSERT landed and its answer was lost, and by the next try ClickHouse no longer holds
    // the token (window 0: other writes pushed it out, however soon the retry comes).
    let e = engine();
    e.sink.window.store(0, Ordering::SeqCst);
    post(&e, &batch((1..=3).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    e.sink.answer_lost.store(true, Ordering::SeqCst);
    assert!(e.app.lanes.flush().await.is_err());
    e.sink.answer_lost.store(false, Ordering::SeqCst);
    assert_eq!(e.app.lanes.flush().await, Ok(0));
    assert_eq!(written(&e).iter().map(|(r, _)| r.len()).sum::<usize>(), 3);
    assert_eq!((e.app.lanes.pending(), health(&e).await["rest"]["rows_already_written"].clone()), (0, json!(3)));
}

#[tokio::test]
async fn a_batch_that_lands_between_two_parts_of_its_lookup_is_never_sent_again() {
    // CodeRabbit #321: 1,200 rows of one month, one part. Its try's answer is lost, and the part lands after the first
    // 1,000 ids were looked up (nothing then) and before the last 200 (found). One row found is the whole batch in the
    // table: nothing goes again. Taking out only the 200 sent the first 1,000 again under a token of their own:
    // written twice (no token kept here, as after 1,000 other writes). Control: a try that never lands, and the
    // batch goes again whole, under its own token.
    for lands in [true, false] {
        let e = engine();
        e.sink.window.store(0, Ordering::SeqCst);
        for first in (1..=1200).step_by(200) {
            post(&e, &batch((first..first + 200).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
        }
        e.sink.hold_back.store(true, Ordering::SeqCst);
        assert!(e.app.lanes.flush().await.is_err(), "its answer lost");
        e.sink.hold_back.store(false, Ordering::SeqCst);
        if lands {
            e.sink.lands_after_part.store(1, Ordering::SeqCst);
        } else {
            e.sink.held_back.lock().unwrap().take();
        }
        assert_eq!(e.app.lanes.flush().await, Ok(if lands { 0 } else { 1200 }));
        let w = written(&e);
        assert_eq!(w.iter().map(|(rows, _)| rows.len()).collect::<Vec<_>>(), [1200], "written once");
        assert_eq!(w[0].1, token(&w[0].0));
        let h = health(&e).await;
        assert_eq!(
            (h["rest"]["rows_already_written"].clone(), h["rest"]["pending"].clone()),
            (json!(if lands { 1200 } else { 0 }), json!(0))
        );
    }
}

#[tokio::test]
async fn a_copy_an_earlier_request_brought_does_not_stand_for_the_batch() {
    // CodeRabbit #321: event 1 happened a day ago and was written then; the engine, which keeps an id a day, has
    // forgotten it, and the page sends it again with a new event 2. Their batch's first INSERT fails and writes
    // nothing. The retry's lookup meets event 1's earlier copy: another arrival (its lag_ms a day less), not this
    // batch's row, so it does not stand for the batch, which goes again: event 2 is written. Taking any id found for
    // the batch lost event 2. Control: the first INSERT landed, its answer lost: the batch's own copies are found, and
    // nothing goes again.
    for lands in [false, true] {
        let e = engine();
        let events =
            vec![at(1, "page_viewed", "granted", "2026-12-07T09:59:00.000Z"), event(2, "page_viewed", "granted")];
        post(&e, &batch(events), &[]).await;
        e.sink.hold_back.store(true, Ordering::SeqCst);
        assert!(e.app.lanes.flush().await.is_err(), "the first INSERT fails");
        e.sink.hold_back.store(false, Ordering::SeqCst);
        let (rows, batch_token) = e.sink.held_back.lock().unwrap().take().expect("the first INSERT went");
        assert_eq!(rows.iter().map(|r| r.event_id.clone()).collect::<Vec<_>>(), [id(1), id(2)], "one batch");
        let mut earlier = rows[0].clone();
        earlier.lag_ms -= 24 * 3_600_000;
        e.sink.land(vec![earlier], "the batch of the day before".into());
        if lands {
            e.sink.land(rows, batch_token);
        }
        assert_eq!(e.app.lanes.flush().await, Ok(if lands { 0 } else { 2 }));
        let w = written(&e);
        let copies = |n| w.iter().flat_map(|(rows, _)| rows).filter(|r| r.event_id == id(n)).count();
        assert_eq!((copies(1), copies(2)), (2, 1), "event 2 written once; event 1 again, as the page sent it again");
        let h = health(&e).await;
        assert_eq!(
            (h["rest"]["rows_already_written"].clone(), h["rest"]["pending"].clone()),
            (json!(if lands { 2 } else { 0 }), json!(0))
        );
    }
}

#[tokio::test]
async fn control_a_batch_written_at_its_first_try_is_never_looked_up() {
    let e = engine();
    post(&e, &batch((1..=3).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    e.sink.lookups_down.store(true, Ordering::SeqCst); // a lookup would fail
    assert_eq!(e.app.lanes.flush().await, Ok(3));
    assert_eq!(health(&e).await["rest"]["lookups_failed"], 0);
}

#[tokio::test]
async fn a_failed_batch_lookup_keeps_the_batch_waiting_unsent() {
    let e = engine();
    e.sink.window.store(0, Ordering::SeqCst);
    post(&e, &batch((1..=2).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
    e.sink.down.store(true, Ordering::SeqCst);
    assert!(e.app.lanes.flush().await.is_err());
    e.sink.down.store(false, Ordering::SeqCst);
    e.sink.lookups_down.store(true, Ordering::SeqCst);
    assert!(e.app.lanes.flush().await.is_err());
    assert!(written(&e).is_empty());
    assert_eq!((e.app.lanes.pending(), health(&e).await["rest"]["lookups_failed"].clone()), (2, json!(1)));
    // The lookup works again: nothing of the batch was written, so all of it goes, on its token.
    e.sink.lookups_down.store(false, Ordering::SeqCst);
    assert_eq!(e.app.lanes.flush().await, Ok(2));
    assert_eq!(written(&e).len(), 1);
}

#[test]
fn the_money_lookup_is_the_sql_file_on_the_engine_s_table_with_no_time_bound() {
    // CodeRabbit #321: a copy sent days later may get another time (its arrival's, past 7 days), so no time bounds
    // the lookup; the CI job clickhouse runs the same file against the server, with force_primary_key.
    let sql = money_lookup("bbc.other");
    assert!(sql.contains("FROM bbc.other") && !sql.contains("bbc.events") && !sql.contains("--"), "{sql}");
    assert!(sql.contains("event_id = {id:UUID}") && !sql.contains("ts >") && !sql.contains("ts <"), "{sql}");
}

#[tokio::test]
async fn a_lead_sent_again_while_its_write_is_unanswered_is_told_to_send_again() {
    // CodeRabbit #321: "taken" for the copy could cover a first write that then fails.
    let e = engine();
    let body = batch(vec![event(1, "quote_form_submitted", "granted")]);
    let held = e.sink.gate.lock().await;
    // The first request has claimed the event and waits on its INSERT; it fails at once if it is answered before, or
    // never gets there (CodeRabbit #321).
    let first = waiting_on_its_insert(&e, &body, None).await;
    let (status, answer, _) = post(&e, &body, &[]).await;
    assert_eq!(
        (status, answer["retry"].clone(), answer["duplicates"].clone()),
        (StatusCode::SERVICE_UNAVAILABLE, json!(true), json!(0))
    );
    drop(held);
    assert_eq!(first.await.unwrap().0, StatusCode::OK);
    // Written now: a copy is a duplicate.
    let (status, answer, _) = post(&e, &body, &[]).await;
    assert_eq!((status, answer["duplicates"].clone()), (StatusCode::OK, json!(1)));
    assert_eq!(health(&e).await["money"]["resent_while_writing"], 1);
    assert_eq!(written(&e).len(), 1);
}

#[test]
fn the_columns_written_are_the_row_s() {
    let row = Row {
        event_id: id(1),
        ts: "2026-12-08 10:00:00.000".into(),
        lag_ms: 0,
        site: "bbc".into(),
        event: "page_viewed",
        category: "product",
        visitor_id: SID.into(),
        session_id: SID.into(),
        page: "/".into(),
        pos: String::new(),
        source: String::new(),
        medium: String::new(),
        campaign: String::new(),
        device: "other",
        country: String::new(),
        consent: "granted",
        ab: vec![],
        build: String::new(),
        route_from: String::new(),
        route_to: String::new(),
        cabin: "",
        passengers: 0,
        props: "{}".into(),
    };
    let line: Value = serde_json::from_str(json_each_row(&[row]).unwrap().trim_end()).unwrap();
    let mut keys: Vec<&str> = line.as_object().unwrap().keys().map(String::as_str).collect();
    let mut columns = COLUMNS.to_vec();
    keys.sort_unstable();
    columns.sort_unstable();
    assert_eq!(keys, columns);
}

#[tokio::test]
async fn an_event_the_checks_refuse_never_sets_the_visitor() {
    // CodeRabbit #321: the browser withdrew at :55. A grant at :58 on an event whose name the contract does not know
    // is refused and sets no visitor, alone or after a grant from :50 the withdrawal covers. Control: the same grant
    // on a known event sets the cookie, and its row carries the visitor.
    let marker = "bbc_cw_1796723995000=1";
    let refused = || at(1, "made_up_event", "granted", "2026-12-08T09:59:58.000Z");
    for (case, events, rows, given) in [
        ("refused alone", vec![refused()], 0, false),
        (
            "after an older grant",
            vec![at(2, "page_viewed", "granted", "2026-12-08T09:59:50.000Z"), refused()],
            1,
            false,
        ),
        ("control: a known event", vec![at(3, "page_viewed", "granted", "2026-12-08T09:59:58.000Z")], 1, true),
    ] {
        let e = engine();
        let (status, _, headers) = post(&e, &batch(events), &[("cookie", marker)]).await;
        assert_eq!(status, StatusCode::OK, "{case}");
        let set = set_cookies(&headers);
        assert_eq!(
            set.iter().any(|c| c.starts_with("bbc_vid=") && !c.starts_with("bbc_vid=;")),
            given,
            "{case}: {set:?}"
        );
        while e.app.lanes.flush().await.unwrap() > 0 {}
        let written: Vec<Row> = written(&e).into_iter().flat_map(|(rows, _)| rows).collect();
        assert_eq!(written.len(), rows, "{case}");
        assert!(written.iter().all(|r| r.has_visitor() == given), "{case}");
    }
}

#[tokio::test]
async fn a_denial_on_an_event_the_checks_refuse_is_still_a_withdrawal() {
    // The safe side (CodeRabbit #321): consent denied at :60 on an event the contract does not know is heard, so the
    // grant at :58 before it sets no cookie and the visitor's goes. Control: the grant alone keeps it.
    let visitor = "0193a9b2-0000-7000-8000-0000000000c1";
    let had = format!("bbc_vid={visitor}");
    for denied in [true, false] {
        let e = engine();
        let mut events = vec![at(1, "page_viewed", "granted", "2026-12-08T09:59:58.000Z")];
        if denied {
            events.push(at(2, "made_up_event", "denied", "2026-12-08T10:00:00.000Z"));
        }
        let (_, answer, headers) = post(&e, &batch(events), &[("cookie", &had)]).await;
        assert_eq!(answer["accepted"], 1, "{denied}");
        let set = set_cookies(&headers);
        if denied {
            assert!(set.iter().any(|c| c.starts_with("bbc_vid=;") && c.contains("Max-Age=0")), "{set:?}");
            assert!(set.iter().any(|c| c.starts_with("bbc_cw_1796724000000=1;")), "{set:?}");
        } else {
            assert!(set.iter().any(|c| c.starts_with(&format!("bbc_vid={visitor};"))), "{set:?}");
        }
        while e.app.lanes.flush().await.unwrap() > 0 {}
        assert_eq!(written(&e)[0].0[0].has_visitor(), !denied, "{denied}");
    }
}

#[tokio::test]
async fn a_denial_before_a_grant_in_one_batch_still_reaches_the_rows_waiting() {
    // CodeRabbit #321: a page view given with consent at :50 waits in the buffer; the next batch holds a denial at :55
    // and a grant at :58. The denial is heard all the same: the :50 row is the session's alone once written, and
    // counted, while the :58 grant sets the cookie and keeps the visitor, the denial's marker set too. Control: the
    // next batch holds the grant alone, and the :50 row keeps the visitor.
    let visitor = "0193a9b2-0000-7000-8000-0000000000c2";
    let had = format!("bbc_vid={visitor}");
    for denied in [true, false] {
        let e = engine();
        post(&e, &batch(vec![at(1, "page_viewed", "granted", "2026-12-08T09:59:50.000Z")]), &[("cookie", &had)]).await;
        let mut next = vec![at(3, "page_viewed", "granted", "2026-12-08T09:59:58.000Z")];
        if denied {
            next.insert(0, at(2, "page_viewed", "denied", "2026-12-08T09:59:55.000Z"));
        }
        let (_, _, headers) = post(&e, &batch(next), &[("cookie", &had)]).await;
        let set = set_cookies(&headers);
        assert!(set.iter().any(|c| c.starts_with(&format!("bbc_vid={visitor};"))), "{denied}: {set:?}");
        assert_eq!(set.iter().any(|c| c.starts_with("bbc_cw_1796723995000=1;")), denied, "{denied}: {set:?}");
        while e.app.lanes.flush().await.unwrap() > 0 {}
        let rows: Vec<Row> = written(&e).into_iter().flat_map(|(rows, _)| rows).collect();
        let visitor_of = |n| rows.iter().find(|r| r.event_id == id(n)).unwrap().visitor_id.clone();
        assert_eq!(visitor_of(1), if denied { SID } else { visitor }, "{denied}");
        assert_eq!(visitor_of(3), visitor, "{denied}");
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], u64::from(denied), "{denied}");
    }
}

#[tokio::test]
async fn each_granted_row_is_checked_at_its_own_time() {
    // CodeRabbit #321: two leads granted at :50 and :58 in one batch, after a withdrawal at :55. The :50 lead is the
    // session's alone, the :58 one keeps the visitor, and the answer sets the cookie for it. Heard by the engine, the
    // withdrawal counts the :50 lead; known by the browser's cookie alone, it does not. Control: no withdrawal, and
    // both keep the visitor.
    let visitor = "0193a9b2-0000-7000-8000-0000000000c3";
    let had = format!("bbc_vid={visitor}");
    let marked = format!("{had}; bbc_cw_1796723995000=1");
    for (case, heard, cookie, first, counted) in [
        ("heard", true, &had, SID, 1),
        ("browser's cookie", false, &marked, SID, 0),
        ("control: none", false, &had, visitor, 0),
    ] {
        let e = engine();
        if heard {
            let denial = batch(vec![at(9, "page_viewed", "denied", "2026-12-08T09:59:55.000Z")]);
            post(&e, &denial, &[("cookie", &had)]).await;
        }
        let leads = batch(vec![
            at(1, "quote_form_submitted", "granted", "2026-12-08T09:59:50.000Z"),
            at(2, "quote_form_submitted", "granted", "2026-12-08T09:59:58.000Z"),
        ]);
        let (status, answer, headers) = post(&e, &leads, &[("cookie", cookie)]).await;
        assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(2)), "{case}");
        let set = set_cookies(&headers);
        assert!(set.iter().any(|c| c.starts_with(&format!("bbc_vid={visitor};"))), "{case}: {set:?}");
        let rows: Vec<Row> = written(&e).into_iter().flat_map(|(rows, _)| rows).collect();
        let visitor_of = |n| rows.iter().find(|r| r.event_id == id(n)).unwrap().visitor_id.clone();
        assert_eq!((visitor_of(1), visitor_of(2)), (first.to_string(), visitor.to_string()), "{case}");
        assert_eq!(health(&e).await["consent"]["rows_visitor_withheld"], counted, "{case}");
    }
}

#[tokio::test]
async fn a_new_event_past_the_ids_the_engine_keeps_is_sent_again_and_counted() {
    // CodeRabbit #321: the engine keeps one id here. A second event is not taken (503, ids_full), and the first, sent
    // again, is still a duplicate: no id kept is dropped to make room. Control: the first, under the bound, is taken.
    let e = engine_seeing(Config::for_tests(), clock, Seen::with_max(24, 1));
    let (status, answer, _) = post(&e, &batch(vec![event(1, "page_viewed", "granted")]), &[]).await;
    assert_eq!((status, answer["accepted"].clone()), (StatusCode::OK, json!(1)));
    let (status, answer, _) = post(&e, &batch(vec![event(2, "page_viewed", "granted")]), &[]).await;
    assert_eq!(
        (status, answer["accepted"].clone(), answer["retry"].clone()),
        (StatusCode::SERVICE_UNAVAILABLE, json!(0), json!(true))
    );
    let (status, answer, _) = post(&e, &batch(vec![event(1, "page_viewed", "granted")]), &[]).await;
    assert_eq!((status, answer["duplicates"].clone()), (StatusCode::OK, json!(1)));
    let h = health(&e).await;
    assert_eq!((h["ids_full"].clone(), h["accepted"].clone(), e.app.lanes.buffered()), (json!(1), json!(1), 1));
}

#[tokio::test]
async fn a_batch_over_the_body_limit_is_answered_413_with_the_page_s_cors_headers() {
    // CodeRabbit #321: the page reads the answer and splits the batch, never taking it for a lost connection. Control:
    // a batch under the limit is read as ever.
    let e = engine();
    let mut big = event(1, "page_viewed", "granted");
    big["props"] = json!({"note": "x".repeat(bbc_engine::routes::MAX_BODY)});
    for (body, status) in [
        (batch(vec![big]), StatusCode::PAYLOAD_TOO_LARGE),
        (batch(vec![event(2, "page_viewed", "granted")]), StatusCode::OK),
    ] {
        let (got, _, headers) = post(&e, &body, &[]).await;
        assert_eq!(got, status);
        let allowed = headers.get(header::ACCESS_CONTROL_ALLOW_ORIGIN).and_then(|v| v.to_str().ok());
        assert_eq!(allowed, Some(SITE), "{status}");
    }
    assert_eq!(health(&e).await["bad_bodies"], 1);
}

#[tokio::test(start_paused = true)]
async fn a_lookup_that_ends_at_the_stop_s_deadline_starts_no_insert() {
    // CodeRabbit #321: a batch tried before is looked up first, and the lookup takes all the time the stop has left
    // (10 s). No INSERT starts at the deadline, and the rows are said not confirmed. Control: with 25 s left, the
    // INSERT starts when the lookup ends, at 10 s, and is written by 20 s.
    for (left_s, inserted) in [(10, false), (25, true)] {
        let e = engine();
        post(&e, &batch((1..=2).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
        e.sink.down.store(true, Ordering::SeqCst);
        assert!(e.app.lanes.flush().await.is_err(), "the first try fails: the batch waits, tried");
        e.sink.down.store(false, Ordering::SeqCst);
        e.sink.slow_ms.store(10_000, Ordering::SeqCst);
        let (stop, writer) = writer(&e);
        stop.send(Some(Instant::now() + Duration::from_secs(left_s))).unwrap();
        let left = writer.await.unwrap();
        assert_eq!(e.sink.inserts.load(Ordering::SeqCst), 1 + usize::from(inserted), "{left_s} s");
        if inserted {
            assert_eq!((left, written(&e).len()), (Ok(()), 1));
        } else {
            let said = "2 rows not confirmed written at shutdown: 0 never sent, 2 in a batch tried before";
            let cause = "the stop's deadline came before the INSERT";
            assert!(left.as_ref().is_err_and(|e| e.starts_with(said) && e.ends_with(cause)), "{left:?}");
            assert!(written(&e).is_empty());
        }
    }
}

#[tokio::test]
async fn a_lookup_part_that_finds_its_rows_ends_the_lookup_and_the_batch() {
    // CodeRabbit #321: a batch of 1,200 rows landed, its answer lost. The first part of its lookup (1,000 ids) finds
    // them: the whole batch is in the table, the lookup ends there and the batch is done; a second part that would
    // fail is never asked, and a stop has nothing left to name. Control: the second part would answer.
    for second_fails in [true, false] {
        let e = engine();
        for first in (1..=1200).step_by(200) {
            post(&e, &batch((first..first + 200).map(|n| event(n, "page_viewed", "granted")).collect()), &[]).await;
        }
        e.sink.answer_lost.store(true, Ordering::SeqCst);
        assert!(e.app.lanes.flush().await.is_err(), "written, its answer lost");
        e.sink.answer_lost.store(false, Ordering::SeqCst);
        if second_fails {
            e.sink.parts_fail_from.store(2, Ordering::SeqCst);
        }
        assert_eq!(e.app.lanes.flush().await, Ok(0));
        assert_eq!(e.sink.parts_looked.load(Ordering::SeqCst), 1, "one part asked");
        let h = health(&e).await;
        assert_eq!((h["rest"]["rows_already_written"].clone(), h["rest"]["pending"].clone()), (json!(1200), json!(0)));
        let (stop, writer) = writer(&e);
        stop.send(Some(Instant::now())).unwrap();
        assert_eq!(writer.await.unwrap(), Ok(()));
        assert_eq!(written(&e).len(), 1, "nothing written twice");
    }
}

#[tokio::test(start_paused = true)]
async fn a_full_buffer_is_still_written_after_a_batch_found_in_the_table() {
    // CodeRabbit #321: the full buffer's call starts a round whose batch, tried before, is found in the table (Ok(0)).
    // The round goes on to the buffer's next batch at once, not at the next tick 240 s later. Control: a buffer
    // under a batch's worth waits for the tick.
    let mut cfg = Config::for_tests();
    cfg.batch_rows = 2;
    cfg.batch_every = Duration::from_secs(240);
    let e = engine_with(cfg);
    let page = |n| event(n, "page_viewed", "granted");
    let (stop, writer) = writer(&e);
    tokio::time::sleep(Duration::from_secs(1)).await; // the first tick's round, on an empty buffer
    e.sink.answer_lost.store(true, Ordering::SeqCst);
    post(&e, &batch(vec![page(1), page(2)]), &[]).await;
    tokio::time::sleep(Duration::from_secs(1)).await;
    assert_eq!((written(&e).len(), e.app.lanes.counts()), (1, (0, 2)), "written, its answer lost: it waits, tried");
    e.sink.answer_lost.store(false, Ordering::SeqCst);
    post(&e, &batch(vec![page(3), page(4)]), &[]).await;
    tokio::time::sleep(Duration::from_secs(1)).await;
    assert_eq!((written(&e).len(), e.app.lanes.counts()), (2, (0, 0)));
    post(&e, &batch(vec![page(5)]), &[]).await;
    tokio::time::sleep(Duration::from_secs(1)).await;
    assert_eq!((written(&e).len(), e.app.lanes.counts()), (2, (1, 0)), "under a batch's worth");
    tokio::time::sleep(Duration::from_secs(240)).await;
    assert_eq!((written(&e).len(), e.app.lanes.counts()), (3, (0, 0)), "at the tick");
    writer.abort();
    drop(stop);
}
