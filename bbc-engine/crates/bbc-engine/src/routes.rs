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
use bbc_core::{Context, campaign, check, device, parse_time};
use serde::Deserialize;
use serde_json::{Value, json};
use uuid::Uuid;

use crate::config::Config;
use crate::health::Health;
use crate::lanes::Lanes;
use crate::seen::Seen;
use crate::sink::Sink;

/// The most a batch may weigh and hold.
pub const MAX_BODY: usize = 64 * 1024;
pub const MAX_EVENTS: usize = 200;
/// The engine's first-party cookie: the visitor, set only with consent granted.
pub const COOKIE: &str = "bbc_vid";
/// 400 days: the longest a browser keeps a cookie.
const COOKIE_MAX_AGE: u64 = 400 * 24 * 3600;
/// A batch whose clock is further off than this is read without the correction.
const MAX_SKEW_MS: i64 = 7 * 24 * 3600 * 1000;

pub struct App<S: Sink> {
    pub cfg: Config,
    pub health: Arc<Health>,
    pub seen: Seen,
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

fn cookie(value: &str, max_age: u64) -> HeaderValue {
    HeaderValue::from_str(&format!("{COOKIE}={value}; Path=/; Max-Age={max_age}; Secure; HttpOnly; SameSite=Lax"))
        .expect("a cookie of a UUID is a header value")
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
    let granted = batch
        .events
        .iter()
        .rev()
        .find_map(|e| e.get("consent").and_then(Value::as_str))
        .is_some_and(|c| c.trim().eq_ignore_ascii_case("granted"));
    let had = cookie_visitor(&headers);
    let (visitor, set_cookie) = match (granted, had) {
        (true, Some(v)) => (Some(v.clone()), Some(cookie(&v, COOKIE_MAX_AGE))),
        (true, None) => {
            let v = Uuid::now_v7().hyphenated().to_string();
            (Some(v.clone()), Some(cookie(&v, COOKIE_MAX_AGE)))
        }
        (false, Some(_)) => (None, Some(cookie("", 0))),
        (false, None) => (None, None),
    };
    let utm = batch.utm.unwrap_or_default();
    let ctx = Context {
        arrival_ms: now,
        skew_ms,
        cookie_visitor: visitor,
        source: campaign::normalize(utm.source.as_deref()),
        medium: campaign::normalize(utm.medium.as_deref()),
        campaign: campaign::normalize(utm.campaign.as_deref()),
        device: device::of(user_agent),
        country: country(geo(&headers, &app.cfg.country_headers)),
        city: geo(&headers, &app.cfg.city_headers).map(|c| c.chars().take(80).collect()).unwrap_or_default(),
    };

    let (mut accepted, mut duplicates, mut retry) = (0u32, 0u32, false);
    let mut refused: Vec<Value> = Vec::new();
    for raw in &batch.events {
        let checked = match check(raw, &ctx) {
            Ok(c) => c,
            Err(r) => {
                app.health.refusal(r);
                refused.push(json!({"event_id": raw.get("event_id").and_then(Value::as_str), "reason": r.as_str()}));
                continue;
            }
        };
        let id = Uuid::parse_str(&checked.row.event_id).map(|u| u.as_u128()).unwrap_or_default();
        if !app.seen.claim(id, now) {
            duplicates += 1;
            inc(&app.health.duplicates);
            continue;
        }
        let written = if checked.category == Category::Money {
            app.lanes.money(checked.row).await.is_ok()
        } else {
            app.lanes.rest(checked.row)
        };
        if !written {
            // Not taken: a retry of the batch may take it again.
            app.seen.release(id);
            retry = true;
            continue;
        }
        app.health.note(&checked.notes);
        accepted += 1;
        inc(&app.health.accepted);
    }

    let status = if retry { StatusCode::SERVICE_UNAVAILABLE } else { StatusCode::OK };
    let answer = json!({"accepted": accepted, "duplicates": duplicates, "refused": refused, "retry": retry});
    let mut response = (status, Json(answer)).into_response();
    if let Some(c) = set_cookie {
        response.headers_mut().insert(header::SET_COOKIE, c);
    }
    with_origin(response, origin)
}

async fn health<S: Sink>(State(app): State<Arc<App<S>>>) -> Json<Value> {
    Json(app.health.snapshot(app.lanes.buffered(), app.lanes.pending()))
}
