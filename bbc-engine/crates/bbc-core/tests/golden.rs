//! The rows the checks give for a set of events, kept in bbc-engine/clickhouse/tests/fixtures/engine_rows.jsonl.
//! CI's `clickhouse` job inserts that file into the real table as bbc_engine, the way the engine does, and reads
//! every value back (tests/check_server.py, check_engine_rows): the rows the engine builds are rows the table
//! stores as they are. This test fails when the checks give other rows than the file holds; to write the file
//! anew: BBC_WRITE_FIXTURES=1 cargo test -p bbc-core --test golden.
//!
//! What it covers is check() and the rows it builds, not what the request gives them: ctx() hard-codes the source,
//! the medium, the campaign, the device and the country, so campaign::normalize, device::of and the robot check
//! (which bbc-engine's routes run on the request) are not run here. Their own unit tests cover them, and a change
//! there does not change this file (CodeRabbit #321).

use bbc_core::{Context, check};
use serde_json::{Value, json};

const FIXTURE: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../../clickhouse/tests/fixtures/engine_rows.jsonl");
/// 2026-12-08 10:00:00 UTC.
const ARRIVAL: i64 = 1_796_724_000_000;
const SID: &str = "0193a9b2-0000-7000-8000-0000000000c1";
const VID: &str = "0193a9b2-1111-7111-8111-1111111111c1";

fn ctx() -> Context {
    Context {
        arrival_ms: ARRIVAL,
        skew_ms: 0,
        cookie_visitor: Some(VID.into()),
        source: "google".into(),
        medium: "cpc".into(),
        campaign: "usa to europe".into(),
        device: "mobile",
        country: "MD".into(),
        city: "Chișinău".into(),
    }
}

fn event(n: u32, name: &str, extra: Value) -> Value {
    let mut e = json!({
        "event_id": format!("0193a9b2-7c3e-7d4f-8a1b-0000000000{n:02}"), "ts": "2026-12-08T09:59:58.250Z",
        "site": "bbc", "event": name, "session_id": SID, "page": "/business-class-flights/frankfurt",
        "consent": "granted", "build": "ci",
    });
    for (k, v) in extra.as_object().unwrap() {
        e[k] = v.clone();
    }
    e
}

fn lines() -> String {
    let events = [
        event(
            1,
            "quote_form_submitted",
            json!({
                "route_from": "jfk", "route_to": "FRA", "cabin": "business", "passengers": 2, "pos": "route.hero.form",
                "ab": ["form_left:fl_a", "contact_test:field"],
                "props": {"form": "hero", "placement": "hero", "lead_score": 71, "good_lead": true, "days_out": 40},
            }),
        ),
        event(
            2,
            "proactive_eligible",
            json!({
                "props": {"trigger": "quote", "arm": "proactive", "offer_ms": 1234, "widget_start_s": 1.5, "site": "bbc"},
            }),
        ),
        event(
            3,
            "session_started",
            json!({
                "page": "https://buybusinessclass.com/?gclid=abc",
                "props": {"landing": "/", "referrer": "https://www.google.com/", "click_ids": ["gclid"], "lang": "ro-MD"},
            }),
        ),
        event(
            4,
            "quote_price_seen",
            json!({
                "route_from": "MIA", "route_to": "FCO", "cabin": "Premium Economy", "passengers": 9,
                "props": {"price": null, "price_shown": 1240, "price_cabin": "business", "quote_ref": "Q-2026-120345"},
            }),
        ),
        event(
            5,
            "chat_channel_given",
            json!({
                "consent": "denied", "props": {"tunnel": "sales", "channel": "email", "where": "+1 305 555 0100"},
            }),
        ),
        event(6, "page_viewed", json!({"ts": "2026-11-01T00:00:00Z", "page": "/"})),
        event(
            7,
            "search_submitted",
            json!({
                "ts": "2026-12-08T11:59:00.000+02:00", "route_from": "ORD", "route_to": "ATH", "cabin": "first",
                "passengers": 1, "props": {"trip_type": "round_trip", "depart_date": "2027-05-01", "adults": 1},
            }),
        ),
    ];
    let mut out = String::new();
    for e in &events {
        let row = check(e, &ctx()).unwrap_or_else(|r| panic!("{} refused: {}", e["event"], r.as_str())).row;
        out.push_str(&serde_json::to_string(&row).unwrap());
        out.push('\n');
    }
    out
}

#[test]
fn the_fixture_is_what_the_checks_give() {
    let text = lines();
    if std::env::var_os("BBC_WRITE_FIXTURES").is_some() {
        std::fs::create_dir_all(std::path::Path::new(FIXTURE).parent().unwrap()).unwrap();
        std::fs::write(FIXTURE, &text).unwrap();
    }
    let kept = std::fs::read_to_string(FIXTURE).expect("the fixture: BBC_WRITE_FIXTURES=1 cargo test --test golden");
    assert_eq!(kept, text, "the checks give other rows than the fixture: write it anew and look at the diff");
}
