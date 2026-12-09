//! /e: a batch of events from a page, checked one by one by the contract (bbc_core::check), each written on its
//! lane; /health: every count. 1.3 of the tracking list.
//!
//! The body: {"sent_at": "<the browser's clock when it sent>", "utm": {"source", "medium", "campaign"},
//! "events": [<event>, …]}, as JSON (also sent as text/plain by navigator.sendBeacon). The answer says what was
//! taken: {"accepted", "duplicates", "refused": [{"event_id", "reason"}], "retry"}. A 503 asks the page to send the
//! batch again later: a money event or a full buffer was not written, and what was written is not written twice.

use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use axum::Router;
use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, header};
use axum::response::{IntoResponse, Json, Response};
use axum::routing::{get, post};
use bbc_core::contract::Category;
use bbc_core::{Context, campaign, check, consent_of, device, parse_time};
use serde::Deserialize;
use serde_json::{Value, json};
use uuid::Uuid;

use crate::config::Config;
use crate::health::Health;
use crate::lanes::{Consent, Lanes};
use crate::seen::{Claim, Seen};
use crate::sink::Sink;
use crate::withdrawals::{Granted, Withdrawals};

/// The most a batch may weigh and hold.
pub const MAX_BODY: usize = 64 * 1024;
pub const MAX_EVENTS: usize = 200;
/// The engine's first-party cookie: the visitor, set only with consent granted.
pub const COOKIE: &str = "bbc_vid";
/// When the visitor withdrew consent, as the page's clock gave it (ms): a batch from before the latest withdrawal, sent
/// again later, never sets the visitor's cookie again (CodeRabbit #321). A time, never the visitor, and one cookie per
/// withdrawal, named by its time (`bbc_cw_<ms>`): the browser applies answers in the order they reach it, so one cookie
/// whose value changed would take an older time from a late answer. A late answer only adds its own cookie, and the
/// latest stands. Each answer that decides the cookies removes the ones older than the latest it was sent.
pub const WITHDRAWN: &str = "bbc_cw_";
/// The most withdrawal cookies read from one request, the latest first: the rest are left for a later answer.
const MAX_WITHDRAWN_READ: usize = 16;
/// 400 days: the longest a browser keeps a cookie.
const COOKIE_MAX_AGE: u64 = 400 * 24 * 3600;
/// A batch whose clock is further off than this is read without the correction.
const MAX_SKEW_MS: i64 = 7 * 24 * 3600 * 1000;
/// The most a request spends on its money events (a lookup and an INSERT each, 15 s at most apiece): the ones left are
/// answered "send again" (503). The withdrawals heard meanwhile are kept far longer (withdrawals::KEEP_MS), so every
/// answer's cookies are decided while they are still known (CodeRabbit #321).
pub const REQUEST_BUDGET: std::time::Duration = std::time::Duration::from_secs(60);

/// An event id this request claimed: done once written, released if not, and released too when the request is
/// dropped before either (a client gone while its lead's INSERT waited), so the copy the page sends again is not told
/// "being written" for a write nobody is doing (CodeRabbit #321).
struct Claimed<'a> {
    seen: &'a Seen,
    id: u128,
    settled: bool,
}

impl Claimed<'_> {
    fn done(mut self) {
        self.seen.done(self.id);
        self.settled = true;
    }

    fn release(mut self) {
        self.seen.release(self.id);
        self.settled = true;
    }
}

impl Drop for Claimed<'_> {
    fn drop(&mut self) {
        if !self.settled {
            self.seen.release(self.id);
        }
    }
}

pub struct App<S: Sink> {
    pub cfg: Config,
    pub health: Arc<Health>,
    pub seen: Seen,
    /// Shared with the lanes: no write of theirs starts with the visitor of a withdrawal heard here.
    pub withdrawals: Arc<Withdrawals>,
    pub lanes: Arc<Lanes<S>>,
    pub clock: fn() -> i64,
}

pub fn router<S: Sink>(app: Arc<App<S>>) -> Router {
    Router::new()
        .route("/e", post(take::<S>).options(preflight::<S>))
        .route("/health", get(health::<S>))
        .route("/", get(|| async { "bbc-engine" }))
        .layer(DefaultBodyLimit::max(MAX_BODY))
        .with_state(app)
}

#[derive(Deserialize)]
struct Batch {
    #[serde(default)]
    sent_at: Option<String>,
    #[serde(default)]
    utm: Option<Utm>,
    events: Vec<Value>,
}

#[derive(Default, Deserialize)]
struct Utm {
    #[serde(default)]
    source: Option<String>,
    #[serde(default)]
    medium: Option<String>,
    #[serde(default)]
    campaign: Option<String>,
}

fn inc(counter: &AtomicU64) {
    counter.fetch_add(1, Ordering::Relaxed);
}

/// The page that sent it, when it may: Ok(Some(origin)) to answer it, Ok(None) when no page sent it (a server),
/// Err when the page is not one of ours.
fn origin_of(cfg: &Config, headers: &HeaderMap) -> Result<Option<HeaderValue>, ()> {
    match headers.get(header::ORIGIN) {
        None => Ok(None),
        Some(origin) => {
            let allowed = origin.to_str().map(|o| cfg.allowed_origins.iter().any(|a| a.eq_ignore_ascii_case(o)));
            if matches!(allowed, Ok(true)) { Ok(Some(origin.clone())) } else { Err(()) }
        }
    }
}

fn with_origin(mut response: Response, origin: Option<HeaderValue>) -> Response {
    if let Some(origin) = origin {
        let h = response.headers_mut();
        h.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, origin);
        h.insert(header::ACCESS_CONTROL_ALLOW_CREDENTIALS, HeaderValue::from_static("true"));
        h.insert(header::VARY, HeaderValue::from_static("Origin"));
    }
    response
}

async fn preflight<S: Sink>(State(app): State<Arc<App<S>>>, headers: HeaderMap) -> Response {
    match origin_of(&app.cfg, &headers) {
        Err(()) => {
            inc(&app.health.origins_refused);
            StatusCode::FORBIDDEN.into_response()
        }
        Ok(origin) => {
            let mut response = with_origin(StatusCode::NO_CONTENT.into_response(), origin);
            let h = response.headers_mut();
            h.insert(header::ACCESS_CONTROL_ALLOW_METHODS, HeaderValue::from_static("POST, OPTIONS"));
            h.insert(header::ACCESS_CONTROL_ALLOW_HEADERS, HeaderValue::from_static("content-type"));
            h.insert(header::ACCESS_CONTROL_MAX_AGE, HeaderValue::from_static("86400"));
            response
        }
    }
}

/// The visitor the cookie names, when it is one of the engine's.
fn cookie_visitor(headers: &HeaderMap) -> Option<String> {
    headers
        .get_all(header::COOKIE)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(';'))
        .filter_map(|pair| pair.trim().strip_prefix(COOKIE).and_then(|rest| rest.strip_prefix('=')))
        .filter_map(|value| Uuid::parse_str(value.trim()).ok())
        .find(|id| !id.is_nil())
        .map(|id| id.hyphenated().to_string())
}

/// When the visitor withdrew consent (the WITHDRAWN cookies' times), the latest first, each once, at most
/// MAX_WITHDRAWN_READ of them.
fn cookie_withdrawals(headers: &HeaderMap) -> Vec<i64> {
    let mut times: Vec<i64> = headers
        .get_all(header::COOKIE)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(';'))
        .filter_map(|pair| pair.trim().split_once('=').and_then(|(name, _)| name.trim().strip_prefix(WITHDRAWN)))
        .filter_map(|ms| ms.parse::<i64>().ok())
        .collect();
    times.sort_unstable_by(|a, b| b.cmp(a));
    times.dedup();
    times.truncate(MAX_WITHDRAWN_READ);
    times
}

/// What one event says about the cookie: a consent the contract knows, at a page time it can be ordered by. An event
/// without both says nothing: its arrival time would make an old batch look new, and a consent the contract does not
/// know is refused by the checks (CodeRabbit #321).
struct Said {
    consent: &'static str,
    at: i64,
}

impl Said {
    fn of(event: &Value) -> Option<Said> {
        let consent = consent_of(event)?;
        let at = event.get("ts").and_then(Value::as_str).and_then(parse_time)?;
        Some(Said { consent, at })
    }

    /// The order the batch's consents are read in: by the page's time, whatever their place in the batch; at the same
    /// time the safer one comes last and decides, a denial over anything and anything over a grant (CodeRabbit #321).
    fn order(&self) -> (i64, u8) {
        let safer = match self.consent {
            "granted" => 0,
            "denied" => 2,
            _ => 1,
        };
        (self.at, safer)
    }
}

/// The session an event names, whatever else of it can be read.
fn session_of(event: &Value) -> Option<u128> {
    event.get("session_id").and_then(Value::as_str).and_then(|s| Uuid::parse_str(s.trim()).ok()).map(|s| s.as_u128())
}

fn cookie(name: &str, value: &str, max_age: u64) -> HeaderValue {
    HeaderValue::from_str(&format!("{name}={value}; Path=/; Max-Age={max_age}; Secure; HttpOnly; SameSite=Lax"))
        .expect("a cookie of a UUID or a number is a header value")
}

/// The first of the host's geo headers that has a value.
fn geo<'h>(headers: &'h HeaderMap, names: &[String]) -> Option<&'h str> {
    names
        .iter()
        .find_map(|n| headers.get(n.as_str()).and_then(|v| v.to_str().ok()).map(str::trim).filter(|v| !v.is_empty()))
}

/// ISO 3166-1 alpha-2, upper case; "" for none, the hosts' "unknown" (XX) and Tor (T1).
fn country(raw: Option<&str>) -> String {
    match raw.map(str::to_ascii_uppercase) {
        Some(c) if c.len() == 2 && c.bytes().all(|b| b.is_ascii_uppercase()) && c != "XX" && c != "T1" => c,
        _ => String::new(),
    }
}

async fn take<S: Sink>(State(app): State<Arc<App<S>>>, headers: HeaderMap, body: Bytes) -> Response {
    inc(&app.health.requests);
    let Ok(origin) = origin_of(&app.cfg, &headers) else {
        inc(&app.health.origins_refused);
        return StatusCode::FORBIDDEN.into_response();
    };
    let user_agent = headers.get(header::USER_AGENT).and_then(|v| v.to_str().ok()).unwrap_or("");
    if device::is_robot(user_agent) {
        inc(&app.health.robots);
        return with_origin(StatusCode::NO_CONTENT.into_response(), origin);
    }
    let batch: Batch = match serde_json::from_slice(&body) {
        Ok(b) => b,
        Err(e) => {
            inc(&app.health.bad_bodies);
            tracing::warn!(error = %e, bytes = body.len(), "/e: the body is no batch");
            return with_origin((StatusCode::BAD_REQUEST, "no batch").into_response(), origin);
        }
    };
    if batch.events.is_empty() || batch.events.len() > MAX_EVENTS {
        inc(&app.health.bad_bodies);
        return with_origin((StatusCode::BAD_REQUEST, "0 or too many events").into_response(), origin);
    }

    let now = (app.clock)();
    let skew_ms = batch
        .sent_at
        .as_deref()
        .and_then(parse_time)
        .map(|sent| now - sent)
        .filter(|s| s.abs() <= MAX_SKEW_MS)
        .unwrap_or(0);
    // The cookie follows the newest consent of the batch: given, the visitor keeps (or gets) one; withdrawn, it goes.
    // A consent given before the last withdrawal (a batch sent again after it) counts for nothing: the page's own
    // clock orders the two, whatever order they arrive in, and orders the batch's own events too (Said::order). A
    // batch with none changes no cookie.
    let said: Vec<Said> = batch.events.iter().filter_map(Said::of).collect();
    let newest = said.iter().max_by_key(|s| s.order());
    // The batch's latest denial is a withdrawal even when a consent that is no grant follows it (an unknown one, say):
    // only a grant newer than it takes its place (CodeRabbit #321).
    let denial = said
        .iter()
        .filter(|s| s.consent == "denied")
        .max_by_key(|s| s.at)
        .filter(|_| newest.is_some_and(|n| n.consent != "granted"));
    let withdrawals_sent = cookie_withdrawals(&headers);
    let withdrawn = withdrawals_sent.first().copied();
    let granted_at = newest.filter(|s| s.consent == "granted" && withdrawn.is_none_or(|w| s.at > w)).map(|s| s.at);
    let denied_at = denial.map(|s| s.at.max(withdrawn.unwrap_or(i64::MIN)));
    let had = cookie_visitor(&headers);
    // Who the batch is to the withdrawals heard in the last minutes: its visitor, and every session its events name,
    // not only the one of its newest consent. A browser's batch can hold two sessions (one ended, the next began),
    // and a withdrawal sent without the cookie is known by its session alone: a row of the batch's other session
    // must find it too (CodeRabbit #321).
    let mut keys: Vec<u128> = had
        .as_deref()
        .and_then(|v| Uuid::parse_str(v).ok())
        .map(|v| v.as_u128())
        .into_iter()
        .chain(batch.events.iter().filter_map(session_of))
        .collect();
    keys.sort_unstable();
    keys.dedup();
    if let Some(at) = denied_at {
        // Heard before anything of the batch is written: a batch still waiting on its write reads it. The registry
        // reads the engine's clock itself, once it holds its gate: kept from when it is recorded (CodeRabbit #321).
        if !app.withdrawals.note(&keys, at, app.clock) {
            inc(&app.health.withdrawals_not_kept);
        }
    }
    // A grant from before a withdrawal heard for this visitor or session counts for nothing, as one from before the
    // browser's latest withdrawal cookie: that withdrawal's answer may not have reached the browser yet, or ever
    // (CodeRabbit #321).
    let held_before = granted_at.and_then(|at| app.withdrawals.after(&keys, at, now));
    let granted_at = granted_at.filter(|_| held_before.is_none());
    // The rows' visitor while consent stands: the cookie's, or a new one.
    let visitor = granted_at.map(|_| had.clone().unwrap_or_else(|| Uuid::now_v7().hyphenated().to_string()));
    if had.is_none() {
        keys.extend(visitor.as_deref().and_then(|v| Uuid::parse_str(v).ok()).map(|v| v.as_u128()));
    }
    // What the rows' visitor stands on, for the lanes: each write of theirs asks again whether it still does.
    let standing = granted_at.map(|at| Arc::new(Granted { at, keys: keys.clone() }));
    let utm = batch.utm.unwrap_or_default();
    let mut ctx = Context {
        arrival_ms: now,
        skew_ms,
        cookie_visitor: visitor.clone(),
        source: campaign::normalize(utm.source.as_deref()),
        medium: campaign::normalize(utm.medium.as_deref()),
        campaign: campaign::normalize(utm.campaign.as_deref()),
        device: device::of(user_agent),
        country: country(geo(&headers, &app.cfg.country_headers)),
        city: geo(&headers, &app.cfg.city_headers).map(|c| c.chars().take(80).collect()).unwrap_or_default(),
    };

    let (mut accepted, mut duplicates, mut retry) = (0u32, 0u32, false);
    let mut refused: Vec<Value> = Vec::new();
    let budget_end = tokio::time::Instant::now() + REQUEST_BUDGET;
    let mut waited = false;
    for raw in &batch.events {
        // A write waited (a lead's INSERT can take seconds): a withdrawal heard meanwhile for this visitor or one of
        // these sessions takes the visitor from the rows not started yet. The rows written, or whose INSERT is under
        // way, keep it: they were given with consent (CodeRabbit #321). The lanes ask the same before each INSERT of
        // theirs, for the rows that wait in the buffer or on a lookup.
        if std::mem::take(&mut waited)
            && ctx.cookie_visitor.is_some()
            && standing.as_ref().is_some_and(|s| app.withdrawals.since(s, (app.clock)()))
        {
            ctx.cookie_visitor = None;
        }
        let checked = match check(raw, &ctx) {
            Ok(c) => c,
            Err(r) => {
                app.health.refusal(r);
                refused.push(json!({"event_id": raw.get("event_id").and_then(Value::as_str), "reason": r.as_str()}));
                continue;
            }
        };
        let id = Uuid::parse_str(&checked.row.event_id).map(|u| u.as_u128()).unwrap_or_default();
        let claimed = match app.seen.claim(id, now) {
            Claim::New => Claimed { seen: &app.seen, id, settled: false },
            Claim::Taken => {
                duplicates += 1;
                inc(&app.health.duplicates);
                continue;
            }
            Claim::Writing => {
                // Its first write is not answered yet and may still fail: this copy is sent again, never taken.
                inc(&app.health.money_resent_while_writing);
                retry = true;
                continue;
            }
        };
        // What the row's visitor stands on, for the lane. Only a row that names the visitor has a consent to lose. One
        // given with consent whose visitor a withdrawal the engine heard took goes as the session's alone, and the lane
        // counts it once its INSERT is answered: a row the lane refuses (503) is not (CodeRabbit #321). Heard while an
        // earlier write of the request waited, or before the request came (held_before: the batch's grant counts for
        // nothing, CodeRabbit #321).
        let consent = match &standing {
            Some(granted) if checked.row.has_visitor() => Consent::Stands(granted.clone()),
            Some(_) if ctx.cookie_visitor.is_none() && checked.row.consent == "granted" => Consent::Withheld,
            None if held_before.is_some() && checked.row.consent == "granted" => Consent::Withheld,
            _ => Consent::Absent,
        };
        let written = if checked.category != Category::Money {
            app.lanes.rest(checked.row, consent)
        } else if tokio::time::Instant::now() >= budget_end {
            // The request has spent its time: this one is not tried, the page sends it again.
            inc(&app.health.money_out_of_time);
            false
        } else {
            waited = true;
            match tokio::time::timeout_at(budget_end, app.lanes.money(checked.row, consent)).await {
                Ok(written) => written.is_ok(),
                Err(_) => {
                    // Cut while it waited: maybe written, so the copy the page sends again is looked up first.
                    inc(&app.health.money_out_of_time);
                    false
                }
            }
        };
        if !written {
            // Not taken: a retry of the batch may take it again.
            claimed.release();
            retry = true;
            continue;
        }
        claimed.done();
        app.health.note(&checked.notes);
        accepted += 1;
        inc(&app.health.accepted);
    }

    // The cookies, decided once the writes are done: a withdrawal answered meanwhile (a lead's INSERT can take
    // seconds) keeps the cookie away; the rows written before it was heard were the consented events' (CodeRabbit
    // #321). The latest withdrawal the browser holds only moves forward, whatever order it applies the answers in: a
    // withdrawal (or a grant held back) adds the cookie of the latest heard for its visitor and session, a grant adds
    // none, and an answer removes only cookies older than one it leaves standing.
    let later = (app.clock)();
    let held_after = granted_at.and_then(|at| app.withdrawals.after(&keys, at, later));
    let held = held_before.or(held_after);
    let mut set_cookies: Vec<HeaderValue> = Vec::new();
    if newest.is_some() {
        match (&visitor, held_after) {
            (Some(v), None) => set_cookies.push(cookie(COOKIE, v, COOKIE_MAX_AGE)),
            _ if had.is_some() => set_cookies.push(cookie(COOKIE, "", 0)),
            _ => {}
        }
        if held.is_some() {
            inc(&app.health.cookies_held_back);
        }
        let latest = if denied_at.is_some() || held.is_some() {
            denied_at.into_iter().chain(app.withdrawals.latest(&keys, later)).chain(held).chain(withdrawn).max()
        } else {
            withdrawn
        };
        if let Some(at) = latest {
            if !withdrawals_sent.contains(&at) {
                set_cookies.push(cookie(&format!("{WITHDRAWN}{at}"), "1", COOKIE_MAX_AGE));
            }
            for older in withdrawals_sent.iter().filter(|t| **t < at) {
                set_cookies.push(cookie(&format!("{WITHDRAWN}{older}"), "", 0));
            }
        }
    }

    let status = if retry { StatusCode::SERVICE_UNAVAILABLE } else { StatusCode::OK };
    let answer = json!({"accepted": accepted, "duplicates": duplicates, "refused": refused, "retry": retry});
    let mut response = (status, Json(answer)).into_response();
    for c in set_cookies {
        response.headers_mut().append(header::SET_COOKIE, c);
    }
    with_origin(response, origin)
}

async fn health<S: Sink>(State(app): State<Arc<App<S>>>) -> Json<Value> {
    let (buffered, pending) = app.lanes.counts();
    Json(app.health.snapshot(buffered, pending))
}
