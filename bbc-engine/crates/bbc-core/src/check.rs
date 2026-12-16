//! One event in, one row of bbc.events or a refusal out: the contract (contracts/events/registry.json) and the
//! rules of part 5 (bbc-engine/clickhouse/README.md). The table takes wrong rows without an error (a ts sent as
//! a number lands in year 58905, passengers 300 as 44, a misspelt field is lost), so nothing reaches it unchecked.
//!
//! The envelope decides: an event without a readable id, time, site, name, session, page or consent is refused.
//! What it carries does not: a prop the contract does not know, or of the wrong type, is dropped from the event and
//! counted (Notes), and the event is kept. A lead is never lost to a prop.

use chrono::{DateTime, NaiveDate, NaiveDateTime, Utc};
use serde::Serialize;
use serde_json::{Map, Value};
use uuid::Uuid;

use crate::contract::{self, CABINS, CONSENTS, Category, EventSpec, PASSENGERS_MAX, PropKind, SITES};
use crate::scrub::{scrub, scrub_email};

/// Rule 3 of part 2: a time further back than this, or further ahead than MAX_FUTURE_MS, is the arrival's.
pub const MAX_PAST_MS: i64 = 7 * 24 * 3600 * 1000;
pub const MAX_FUTURE_MS: i64 = 5 * 60 * 1000;
/// The longest text kept, in characters: a page, a prop.
pub const MAX_TEXT: usize = 512;
/// The most items a list prop keeps, and the most test sides an event carries.
pub const MAX_LIST: usize = 32;
pub const MAX_AB: usize = 16;

/// The fields an event may carry: the envelope the SDK sets, and its props.
const SENT: &[&str] = &[
    "event_id",
    "ts",
    "site",
    "event",
    "session_id",
    "page",
    "pos",
    "ab",
    "consent",
    "build",
    "route_from",
    "route_to",
    "cabin",
    "passengers",
    "props",
];

/// What the engine knows of the request the events came in.
#[derive(Clone, Debug, Default)]
pub struct Context {
    /// When the engine took the request: ms since 1970, UTC.
    pub arrival_ms: i64,
    /// The arrival less the batch's `sent_at`: the browser clock's error, added to every `ts`. 0 without one.
    pub skew_ms: i64,
    /// The engine's first-party cookie, when the visitor has one (it is set only with consent granted).
    pub cookie_visitor: Option<String>,
    /// The session's campaign, normalized (campaign::normalize).
    pub source: String,
    pub medium: String,
    pub campaign: String,
    /// device::of(user agent).
    pub device: &'static str,
    /// ISO 3166-1 alpha-2 from the host's geo headers, "" when unknown.
    pub country: String,
    /// The city from the same headers: put only on session_started.
    pub city: String,
}

/// One row of bbc.events, its columns in the table's order: serialized, one JSONEachRow line.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct Row {
    pub event_id: String,
    /// "YYYY-MM-DD hh:mm:ss.fff", UTC: never a number (part 5).
    pub ts: String,
    pub lag_ms: i32,
    pub site: String,
    pub event: &'static str,
    pub category: &'static str,
    pub visitor_id: String,
    pub session_id: String,
    pub page: String,
    pub pos: String,
    pub source: String,
    pub medium: String,
    pub campaign: String,
    pub device: &'static str,
    pub country: String,
    pub consent: &'static str,
    pub ab: Vec<String>,
    pub build: String,
    pub route_from: String,
    pub route_to: String,
    pub cabin: &'static str,
    pub passengers: u8,
    /// The props kept, as JSON text.
    pub props: String,
}

impl Row {
    /// Whether the row names the visitor the cookie gave, not the session alone.
    pub fn has_visitor(&self) -> bool {
        self.visitor_id != self.session_id
    }

    /// The row as the session's alone, as `check` builds one without consent to the cookie: for a row whose consent
    /// was withdrawn before it was written.
    pub fn forget_visitor(&mut self) {
        self.visitor_id.clone_from(&self.session_id);
    }

    /// When the engine took the row, ms since 1970, UTC: its ts and lag_ms, the table's received_at. For every row
    /// `check` builds, the arrival it was given, whether the time was kept, corrected or replaced (CodeRabbit #321).
    /// None for a ts not in its shape.
    pub fn received_ms(&self) -> Option<i64> {
        let at = NaiveDateTime::parse_from_str(&self.ts, "%Y-%m-%d %H:%M:%S%.3f").ok()?.and_utc().timestamp_millis();
        Some(at + i64::from(self.lag_ms))
    }
}

/// What was changed or left out on the way: every count reaches the engine's /health.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Notes {
    /// It came by PostHog's name.
    pub posthog_name: bool,
    /// Its time was outside [arrival − 7 days, arrival + 5 min]: the arrival's now.
    pub clock_fixed: bool,
    pub props_dropped: u32,
    pub scrubbed: u32,
    pub truncated: u32,
    /// A trip field that was wrong, or on an event that carries no trip.
    pub trip_dropped: u32,
    /// The page came as an address, or with a query string: only the path is kept.
    pub page_trimmed: bool,
    pub ab_dropped: u32,
    pub pos_dropped: bool,
    /// Fields that are neither the envelope's nor `props`.
    pub unknown_fields: u32,
}

#[derive(Clone, Debug)]
pub struct Checked {
    pub row: Row,
    pub category: Category,
    pub notes: Notes,
}

/// Why an event was refused: the envelope field that was missing or wrong.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Refusal {
    NotAnObject,
    EventId,
    Ts,
    Site,
    Event,
    SessionId,
    Page,
    Consent,
}

impl Refusal {
    pub fn as_str(self) -> &'static str {
        match self {
            Refusal::NotAnObject => "not_an_object",
            Refusal::EventId => "event_id",
            Refusal::Ts => "ts",
            Refusal::Site => "site",
            Refusal::Event => "event",
            Refusal::SessionId => "session_id",
            Refusal::Page => "page",
            Refusal::Consent => "consent",
        }
    }

    pub const ALL: [Refusal; 8] = [
        Refusal::NotAnObject,
        Refusal::EventId,
        Refusal::Ts,
        Refusal::Site,
        Refusal::Event,
        Refusal::SessionId,
        Refusal::Page,
        Refusal::Consent,
    ];
}

/// The row for one event, or why it cannot be one.
pub fn check(raw: &Value, ctx: &Context) -> Result<Checked, Refusal> {
    let obj = raw.as_object().ok_or(Refusal::NotAnObject)?;
    let mut notes =
        Notes { unknown_fields: obj.keys().filter(|k| !SENT.contains(&k.as_str())).count() as u32, ..Notes::default() };

    let event_id = uuid_of(obj.get("event_id")).ok_or(Refusal::EventId)?;
    let ts_ms = time_of(obj.get("ts")).ok_or(Refusal::Ts)?;
    let site = text(obj.get("site")).map(str::to_ascii_lowercase).ok_or(Refusal::Site)?;
    if !SITES.contains(&site.as_str()) {
        return Err(Refusal::Site);
    }
    let (spec, by_posthog) = text(obj.get("event")).and_then(contract::resolve).ok_or(Refusal::Event)?;
    notes.posthog_name = by_posthog;
    let session_id = uuid_of(obj.get("session_id")).ok_or(Refusal::SessionId)?;
    let (page, trimmed, page_scrubbed) = page_of(obj.get("page")).ok_or(Refusal::Page)?;
    notes.page_trimmed = trimmed;
    notes.scrubbed += u32::from(page_scrubbed);
    let consent = consent_of(raw).ok_or(Refusal::Consent)?;

    // The clock: the browser's error corrected by the batch's own sending time, then bounded (rule 3 of part 2).
    let mut at = ts_ms.saturating_add(ctx.skew_ms);
    if at < ctx.arrival_ms - MAX_PAST_MS || at > ctx.arrival_ms + MAX_FUTURE_MS {
        at = ctx.arrival_ms;
        notes.clock_fixed = true;
    }
    let ts = DateTime::<Utc>::from_timestamp_millis(at).ok_or(Refusal::Ts)?;
    let lag_ms = (ctx.arrival_ms - at).clamp(i64::from(i32::MIN), i64::from(i32::MAX)) as i32;

    // A visitor without consent to the cookie is the session alone: nothing ties two of their sessions.
    let visitor_id = match (&ctx.cookie_visitor, consent) {
        (Some(cookie), "granted") => cookie.clone(),
        _ => session_id.clone(),
    };

    let pos = match obj.get("pos") {
        None | Some(Value::Null) => String::new(),
        Some(v) => match text(Some(v)).map(str::to_ascii_lowercase) {
            Some(p) if p.is_empty() || is_pos(&p) => p,
            _ => {
                notes.pos_dropped = true;
                String::new()
            }
        },
    };
    let ab = ab_of(obj.get("ab"), &mut notes);
    let build = build_of(obj.get("build"), &mut notes);
    let (route_from, route_to, cabin, passengers) = trip_of(obj, spec, &mut notes);
    let props = props_of(obj.get("props"), spec, ctx, &mut notes);

    Ok(Checked {
        category: spec.category,
        notes,
        row: Row {
            event_id,
            ts: ts.format("%Y-%m-%d %H:%M:%S%.3f").to_string(),
            lag_ms,
            site,
            event: spec.name,
            category: spec.category.as_str(),
            visitor_id,
            session_id,
            page,
            pos,
            source: ctx.source.clone(),
            medium: ctx.medium.clone(),
            campaign: ctx.campaign.clone(),
            device: ctx.device,
            country: ctx.country.clone(),
            consent,
            ab,
            build,
            route_from,
            route_to,
            cabin,
            passengers,
            props,
        },
    })
}

fn text(v: Option<&Value>) -> Option<&str> {
    v.and_then(Value::as_str).map(str::trim)
}

/// The consent an event gives, as the contract names it; None for one the contract does not know. What `check` reads,
/// so the engine's cookie follows only a consent a row can carry (CodeRabbit #321).
pub fn consent_of(raw: &Value) -> Option<&'static str> {
    let consent = text(raw.get("consent"))?.to_ascii_lowercase();
    CONSENTS.iter().copied().find(|c| *c == consent)
}

/// A UUID, canonical and lower case; never the nil one.
fn uuid_of(v: Option<&Value>) -> Option<String> {
    let id = Uuid::parse_str(text(v)?).ok()?;
    (!id.is_nil()).then(|| id.hyphenated().to_string())
}

/// A time sent as text (ISO 8601 with its zone, or "YYYY-MM-DD hh:mm:ss.fff" in UTC), in ms. A number is refused:
/// ClickHouse reads epoch milliseconds as seconds (part 5, year 58905).
fn time_of(v: Option<&Value>) -> Option<i64> {
    parse_time(text(v)?)
}

/// A time as text, ISO 8601 with its zone or "YYYY-MM-DD hh:mm:ss.fff" in UTC, in ms since 1970.
pub fn parse_time(s: &str) -> Option<i64> {
    let s = s.trim();
    if let Ok(t) = DateTime::parse_from_rfc3339(s) {
        return Some(t.timestamp_millis());
    }
    NaiveDateTime::parse_from_str(s, "%Y-%m-%d %H:%M:%S%.f").ok().map(|t| t.and_utc().timestamp_millis())
}

/// The page's path: an address loses its host, a query string and a fragment go, an email in it is taken out. The
/// email alone: a path of digits (/2026/12/08/09) is no phone number (CodeRabbit #321).
/// (path, trimmed, scrubbed); None when there is no path.
fn page_of(v: Option<&Value>) -> Option<(String, bool, bool)> {
    let s = text(v)?;
    let mut trimmed = false;
    let mut path = s;
    if let Some(rest) = s.strip_prefix("https://").or_else(|| s.strip_prefix("http://")) {
        // The host ends at the first "/", "?" or "#": a slash in the query or the fragment is no path, and an address
        // with none has the root, "https://buybusinessclass.com?next=/flights/rome" too (CodeRabbit #321).
        path = match rest.find(['/', '?', '#']) {
            Some(i) if rest.as_bytes()[i] == b'/' => &rest[i..],
            _ => "/",
        };
        trimmed = true;
    }
    if let Some(i) = path.find(['?', '#']) {
        path = &path[..i];
        trimmed = true;
    }
    if !path.starts_with('/') {
        return None;
    }
    let (clean, scrubbed) = scrub_email(path);
    Some((clip(&clean, MAX_TEXT).0, trimmed, scrubbed))
}

/// data-bbc-pos: page.section.component, lower case, one to three parts.
fn is_pos(p: &str) -> bool {
    let parts: Vec<&str> = p.split('.').collect();
    (1..=3).contains(&parts.len())
        && parts.iter().all(|part| {
            !part.is_empty()
                && part.len() <= 40
                && part.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_' || b == b'-')
        })
}

/// The test sides, "test:side", lower case, each once: the others are dropped and counted.
fn ab_of(v: Option<&Value>, notes: &mut Notes) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let Some(v) = v else { return out };
    let Some(items) = v.as_array() else {
        if !v.is_null() {
            notes.ab_dropped += 1;
        }
        return out;
    };
    for item in items {
        let side = item.as_str().map(|s| s.trim().to_ascii_lowercase());
        match side {
            Some(s) if is_side(&s) && !out.contains(&s) && out.len() < MAX_AB => out.push(s),
            _ => notes.ab_dropped += 1,
        }
    }
    out
}

fn is_side(s: &str) -> bool {
    let word = |w: &str| {
        !w.is_empty() && w.len() <= 40 && w.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
    };
    matches!(s.split_once(':'), Some((test, side)) if word(test) && word(side))
}

fn build_of(v: Option<&Value>, notes: &mut Notes) -> String {
    let Some(s) = text(v) else { return String::new() };
    let clean: String = s.chars().filter(|c| !c.is_control()).collect();
    let (out, cut) = clip(&clean, 64);
    notes.truncated += u32::from(cut);
    out
}

/// The trip fields, on an event that carries a trip: a wrong one is left empty and counted. On any other event they
/// are no part of it.
fn trip_of(obj: &Map<String, Value>, spec: &EventSpec, notes: &mut Notes) -> (String, String, &'static str, u8) {
    let given = |k: &str| obj.get(k).is_some_and(|v| !v.is_null() && v.as_str() != Some(""));
    if !spec.trip {
        notes.trip_dropped +=
            ["route_from", "route_to", "cabin", "passengers"].iter().filter(|k| given(k)).count() as u32;
        return (String::new(), String::new(), "", 0);
    }
    let mut route = |k: &str| match obj.get(k) {
        Some(v) if given(k) => iata(v).unwrap_or_else(|| {
            notes.trip_dropped += 1;
            String::new()
        }),
        _ => String::new(),
    };
    let (from, to) = (route("route_from"), route("route_to"));
    let cabin = match obj.get("cabin") {
        Some(v) if given("cabin") => cabin_of(v).unwrap_or_else(|| {
            notes.trip_dropped += 1;
            ""
        }),
        _ => "",
    };
    let passengers = match obj.get("passengers") {
        Some(v) if given("passengers") => {
            whole(v).filter(|n| (0..=i64::from(PASSENGERS_MAX)).contains(n)).map(|n| n as u8).unwrap_or_else(|| {
                notes.trip_dropped += 1;
                0
            })
        }
        _ => 0,
    };
    (from, to, cabin, passengers)
}

fn iata(v: &Value) -> Option<String> {
    let s = v.as_str()?.trim();
    (s.len() == 3 && s.bytes().all(|b| b.is_ascii_alphabetic())).then(|| s.to_ascii_uppercase())
}

fn cabin_of(v: &Value) -> Option<&'static str> {
    let s = v.as_str()?.trim().to_ascii_lowercase().replace(['_', '-'], " ");
    let s = if s == "premium economy" { "premium".to_string() } else { s };
    CABINS.iter().copied().find(|c| *c == s)
}

/// An integer, also when sent as 3.0.
fn whole(v: &Value) -> Option<i64> {
    v.as_i64().or_else(|| v.as_f64().filter(|f| f.fract() == 0.0 && f.abs() < 9.0e15).map(|f| f as i64))
}

/// The props the contract knows for this event, of their type, without personal data; as JSON text.
fn props_of(v: Option<&Value>, spec: &EventSpec, ctx: &Context, notes: &mut Notes) -> String {
    let mut out = Map::new();
    match v {
        None | Some(Value::Null) => {}
        Some(Value::Object(given)) => {
            for (name, value) in given {
                let kept = spec.prop(name).and_then(|p| prop_value(p.kind, p.nullable, value, notes));
                match kept {
                    Some(value) => {
                        out.insert(name.clone(), value);
                    }
                    None => notes.props_dropped += 1,
                }
            }
        }
        Some(_) => notes.props_dropped += 1,
    }
    if spec.name == "session_started" && !ctx.city.is_empty() {
        out.insert("city".into(), Value::String(clip(&ctx.city, 80).0));
    }
    Value::Object(out).to_string()
}

fn prop_value(kind: PropKind, nullable: bool, v: &Value, notes: &mut Notes) -> Option<Value> {
    if v.is_null() {
        return nullable.then_some(Value::Null);
    }
    match kind {
        PropKind::Str => v.as_str().map(|s| Value::String(clean_text(s, MAX_TEXT, notes))),
        PropKind::Id => v.as_str().map(|s| Value::String(clean_id(s, notes))),
        PropKind::Int => whole(v).map(Value::from),
        PropKind::Num => v.as_f64().filter(|f| f.is_finite()).map(|_| v.clone()),
        PropKind::Bool => v.as_bool().map(Value::Bool),
        PropKind::StrList => {
            let items = v.as_array()?;
            if items.len() > MAX_LIST || !items.iter().all(Value::is_string) {
                return None;
            }
            Some(Value::Array(
                items.iter().filter_map(Value::as_str).map(|s| Value::String(clean_text(s, 128, notes))).collect(),
            ))
        }
        PropKind::Date => {
            let s = v.as_str()?.trim();
            NaiveDate::parse_from_str(s, "%Y-%m-%d").ok().map(|_| Value::String(s.to_string()))
        }
        PropKind::Iata => iata(v).map(Value::String),
        PropKind::Enum(values) => {
            let s = v.as_str()?.trim();
            values.contains(&s).then(|| Value::String(s.to_string()))
        }
    }
}

fn clean_text(s: &str, max: usize, notes: &mut Notes) -> String {
    let (clean, scrubbed) = scrub(s.trim());
    notes.scrubbed += u32::from(scrubbed);
    let (out, cut) = clip(&clean, max);
    notes.truncated += u32::from(cut);
    out
}

/// An identifier: its emails out, and nothing else (PropKind::Id).
fn clean_id(s: &str, notes: &mut Notes) -> String {
    let (clean, scrubbed) = scrub_email(s.trim());
    notes.scrubbed += u32::from(scrubbed);
    let (out, cut) = clip(&clean, MAX_TEXT);
    notes.truncated += u32::from(cut);
    out
}

/// At most `max` characters, cut on a character, and whether it was cut.
fn clip(s: &str, max: usize) -> (String, bool) {
    match s.char_indices().nth(max) {
        Some((i, _)) => (s[..i].to_string(), true),
        None => (s.to_string(), false),
    }
}

#[cfg(test)]
mod tests;
