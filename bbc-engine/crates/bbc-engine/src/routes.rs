//! /e: a batch of events from a page, checked one by one by the contract (bbc_core::check), each written on its
//! lane; /health: every count. 1.3 of the tracking list.
//!
//! The body: {"sent_at": "<the browser's clock when it sent>", "utm": {"source", "medium", "campaign"},
//! "events": [<event>, …]}, as JSON (also sent as text/plain by navigator.sendBeacon). The answer says what was
//! taken: {"accepted", "duplicates", "refused": [{"event_id", "reason"}], "retry"}. A 503 asks the page to send the
//! batch again later: a money event, a full buffer or a new event past the ids the engine keeps (seen::MAX_IDS) was
//! not written, and what was written is not written twice. A body over MAX_BODY is answered 413, with the page's CORS
//! headers: the page splits the batch.

use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use axum::Router;
use axum::body::Bytes;
use axum::extract::rejection::BytesRejection;
use axum::extract::{DefaultBodyLimit, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, Uri, header};
use axum::response::{IntoResponse, Json, Response};
use axum::routing::{get, post};
use bbc_core::contract::Category;
use bbc_core::{Checked, Context, campaign, check, consent_of, device, parse_time};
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
/// The engine's first-party cookie: the visitor, set only with consent granted, and only for a page of the engine's
/// own site (keeps_cookies).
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
/// know is refused by the checks (CodeRabbit #321). Only an event the checks take says anything, but for a denial:
/// a withdrawal is heard whatever event carries it (take).
#[derive(Clone, Copy)]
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

/// Whether the browser keeps the engine's cookies for the page that sent the request. It stores and sends a
/// SameSite=Lax cookie only for a page of the engine's own site: a page of another site (businessclass-tickets.com,
/// to e.buybusinessclass.com) gets none, and a visitor made for each of its batches would split one visitor in as
/// many (CodeRabbit #321). The browser says which it is (Sec-Fetch-Site: same-origin or same-site; cross-site it is
/// not). One too old to say is judged by the sites the engine serves (Config::cookie_sites): the page's origin and
/// the address the request came to must be of the same one, so an address of the engine on each site keeps each
/// site's cookies with no setting changed (CodeRabbit #321). A request no page sent (no Origin), or one to an address
/// of no listed site, keeps none. A request that brings the engine's cookie keeps it, whatever it says (take).
fn keeps_cookies(cfg: &Config, headers: &HeaderMap, uri: &Uri) -> bool {
    if let Some(site) = headers.get("sec-fetch-site") {
        return matches!(site.to_str().map(str::to_ascii_lowercase).as_deref(), Ok("same-origin" | "same-site"));
    }
    let page = headers
        .get(header::ORIGIN)
        .and_then(|o| o.to_str().ok())
        .and_then(|o| reqwest::Url::parse(o).ok())
        .and_then(|u| u.host_str().map(str::to_owned));
    // The address the request came to: its Host, or the authority of an HTTP/2 request. A port is no part of a site.
    let engine = headers
        .get(header::HOST)
        .and_then(|h| h.to_str().ok())
        .map(str::to_owned)
        .or_else(|| uri.authority().map(|a| a.host().to_owned()))
        .map(|h| match h.rsplit_once(':') {
            Some((host, port)) if port.bytes().all(|b| b.is_ascii_digit()) => host.to_owned(),
            _ => h,
        });
    match (page.and_then(|h| site_of(cfg, &h)), engine.and_then(|h| site_of(cfg, &h))) {
        (Some(page), Some(engine)) => page == engine,
        _ => false,
    }
}

/// The site among the engine's (Config::cookie_sites) that `host` is, or is an address of.
fn site_of<'c>(cfg: &'c Config, host: &str) -> Option<&'c str> {
    let host = host.trim().trim_end_matches('.').to_ascii_lowercase();
    cfg.cookie_sites
        .iter()
        .map(String::as_str)
        .find(|site| host == *site || host.strip_suffix(site).is_some_and(|rest| rest.ends_with('.')))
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

async fn take<S: Sink>(
    State(app): State<Arc<App<S>>>,
    headers: HeaderMap,
    uri: Uri,
    body: Result<Bytes, BytesRejection>,
) -> Response {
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
    // A body over MAX_BODY, or one cut on the way, is answered here and not by the extractor: with the page's CORS
    // headers, so the page reads a 413 and splits the batch instead of taking it for a lost connection, which it
    // sends again as it was (CodeRabbit #321).
    let body = match body {
        Ok(body) => body,
        Err(rejection) => {
            inc(&app.health.bad_bodies);
            let status = rejection.status();
            tracing::warn!(%status, error = %rejection.body_text(), "/e: the body could not be read");
            let text = if status == StatusCode::PAYLOAD_TOO_LARGE { "batch over 64 KiB" } else { "body not read" };
            return with_origin((status, text).into_response(), origin);
        }
    };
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
    let utm = batch.utm.unwrap_or_default();
    let ctx = Context {
        arrival_ms: now,
        skew_ms,
        // Each row's visitor is given below, once the whole batch is checked: the rows are built as the session's.
        cookie_visitor: None,
        source: campaign::normalize(utm.source.as_deref()),
        medium: campaign::normalize(utm.medium.as_deref()),
        campaign: campaign::normalize(utm.campaign.as_deref()),
        device: device::of(user_agent),
        country: country(geo(&headers, &app.cfg.country_headers)),
        city: geo(&headers, &app.cfg.city_headers).map(|c| c.chars().take(80).collect()).unwrap_or_default(),
    };
    // Every event is checked first: what the batch says about consent is what the events the checks take say. One
    // they refuse (a name the contract does not know, say) never sets the visitor, nor sets a withdrawal aside. A
    // denial is the exception, the safe side: heard whatever event carries it, its consent and time read
    // (CodeRabbit #321).
    let mut refused: Vec<Value> = Vec::new();
    let mut said: Vec<Said> = Vec::new();
    let mut taken: Vec<(Checked, Option<i64>)> = Vec::with_capacity(batch.events.len());
    for raw in &batch.events {
        let says = Said::of(raw);
        match check(raw, &ctx) {
            Ok(checked) => {
                said.extend(says);
                taken.push((checked, says.map(|s| s.at)));
            }
            Err(r) => {
                app.health.refusal(r);
                refused.push(json!({"event_id": raw.get("event_id").and_then(Value::as_str), "reason": r.as_str()}));
                said.extend(says.filter(|s| s.consent == "denied"));
            }
        }
    }
    // The cookie follows the newest consent of the batch: given, the visitor keeps (or gets) one; withdrawn, it goes.
    // A consent given before the last withdrawal (a batch sent again after it) counts for nothing: the page's own
    // clock orders the two, whatever order they arrive in, and orders the batch's own events too (Said::order). A
    // batch with none changes no cookie.
    let newest = said.iter().max_by_key(|s| s.order());
    // The batch's latest denial is a withdrawal whatever follows it, a newer grant too: the rows given before it that
    // still wait (in the buffer, on a lookup) lose the visitor, and the newer grant sets the cookie all the same
    // (CodeRabbit #321).
    let denial = said.iter().filter(|s| s.consent == "denied").max_by_key(|s| s.at);
    let withdrawals_sent = cookie_withdrawals(&headers);
    let withdrawn = withdrawals_sent.first().copied();
    let granted_at = newest.filter(|s| s.consent == "granted" && withdrawn.is_none_or(|w| s.at > w)).map(|s| s.at);
    let denied_at = denial.map(|s| s.at.max(withdrawn.unwrap_or(i64::MIN)));
    let had = cookie_visitor(&headers);
    // A page that cannot keep the engine's cookies (another site) gets no visitor: its rows go as the session's alone,
    // and its answers set no cookie, which it could not keep (CodeRabbit #321).
    let keeps = had.is_some() || keeps_cookies(&app.cfg, &headers, &uri);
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
    // The rows' visitor while consent stands: the cookie's, or a new one, for a page that keeps it.
    let visitor =
        granted_at.filter(|_| keeps).map(|_| had.clone().unwrap_or_else(|| Uuid::now_v7().hyphenated().to_string()));
    if had.is_none() {
        keys.extend(visitor.as_deref().and_then(|v| Uuid::parse_str(v).ok()).map(|v| v.as_u128()));
    }

    let (mut accepted, mut duplicates, mut retry, mut full) = (0u32, 0u32, false, 0u32);
    let budget_end = tokio::time::Instant::now() + REQUEST_BUDGET;
    for (mut checked, at) in taken {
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
            Claim::Full => {
                // The engine keeps as many ids as it may (seen::MAX_IDS): this one is not taken, and the page sends it
                // again (503) once the oldest hour has gone. An id kept is never dropped before its day: a copy sent
                // again would be written twice (CodeRabbit #321).
                full += 1;
                inc(&app.health.ids_full);
                retry = true;
                continue;
            }
        };
        // The row's visitor comes from its own consent at its own time, not the batch's newest: after a withdrawal at
        // :55, a lead granted at :50 is the session's alone and one granted at :58 keeps the visitor (CodeRabbit #321).
        // Asked as the row is reached, so a withdrawal heard while an earlier write of the request waited is found;
        // what it stands on goes with it to the lane, which asks again as its INSERT is admitted. A row given with
        // consent whose visitor a withdrawal the engine heard took goes as the session's alone, and the lane counts
        // it once its INSERT is answered: a row the lane refuses (503) is not. A grant no newer than the browser's
        // latest withdrawal cookie counts for nothing and is not counted: the browser knew of that withdrawal, the
        // engine maybe never heard it.
        let consent = match at.filter(|_| checked.row.consent == "granted") {
            None => Consent::Absent,
            Some(at) if withdrawn.is_some_and(|w| w >= at) => Consent::Absent,
            Some(at) => match &visitor {
                Some(v) if app.withdrawals.after(&keys, at, (app.clock)()).is_none() => {
                    checked.row.visitor_id.clone_from(v);
                    Consent::Stands(Arc::new(Granted { at, keys: keys.clone() }))
                }
                Some(_) => Consent::Withheld,
                // The batch's newest grant was held back by a withdrawal heard before the request came (held_before):
                // this one, no newer, was too. A page that keeps no cookie never had a visitor to withhold.
                None if keeps && held_before.is_some() => Consent::Withheld,
                None => Consent::Absent,
            },
        };
        let written = if checked.category != Category::Money {
            app.lanes.rest(checked.row, consent)
        } else if tokio::time::Instant::now() >= budget_end {
            // The request has spent its time: this one is not tried, the page sends it again.
            inc(&app.health.money_out_of_time);
            false
        } else {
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
    if full > 0 {
        tracing::warn!(full, "/e: the engine keeps as many event ids as it may: not taken (503)");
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
    if newest.is_some() && !keeps {
        inc(&app.health.cookies_not_kept);
    }
    if newest.is_some() && keeps {
        match (&visitor, held_after) {
            (Some(v), None) => set_cookies.push(cookie(COOKIE, v, COOKIE_MAX_AGE)),
            // Withdrawn, or a grant held back: the visitor's cookie goes. A deletion cannot be ordered: answered for a
            // withdrawal at :55 and applied after the answer of a grant at :58 sent meanwhile, it takes that grant's
            // cookie too, and the visitor's next grant makes a new one. Two visitors where there was one, never a
            // visitor kept past a withdrawal (CodeRabbit #321).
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
    Json(app.health.snapshot(buffered, pending, app.lanes.oldest_waiting()))
}
