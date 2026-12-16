//! The cases of part 5 (prototype/module5.py), one by one, and the contract's own: every row the table would
//! have taken wrong without an error is refused here, or kept right.

use serde_json::{Value, json};

use super::*;

/// 2026-12-08 10:00:00.000 UTC.
const ARRIVAL: i64 = 1_796_724_000_000;
const EID: &str = "0193a9b2-7c3e-7d4f-8a1b-2c3d4e5f6a7b";
const SID: &str = "0193a9b2-0000-7000-8000-000000000001";
const VID: &str = "0193a9b2-1111-7111-8111-111111111111";

fn ctx() -> Context {
    Context {
        arrival_ms: ARRIVAL,
        skew_ms: 0,
        cookie_visitor: Some(VID.into()),
        source: "google".into(),
        medium: "cpc".into(),
        campaign: "usa-europe".into(),
        device: "mobile",
        country: "US".into(),
        city: "Miami".into(),
    }
}

fn lead() -> Value {
    json!({
        "event_id": EID, "ts": "2026-12-08T09:59:58.250Z", "site": "bbc", "event": "quote_form_submitted",
        "session_id": SID, "page": "/business-class-flights/frankfurt", "pos": "route.hero.form",
        "ab": ["form_left:fl_a"], "consent": "granted", "build": "site-2026.12.08",
        "route_from": "jfk", "route_to": "FRA", "cabin": "business", "passengers": 2,
        "props": {"form": "hero", "placement": "hero", "lead_score": 71, "good_lead": true, "days_out": 40},
    })
}

fn with(mut v: Value, key: &str, value: Value) -> Value {
    v.as_object_mut().unwrap().insert(key.into(), value);
    v
}

fn without(mut v: Value, key: &str) -> Value {
    v.as_object_mut().unwrap().remove(key);
    v
}

fn ok(v: &Value) -> Checked {
    check(v, &ctx()).unwrap_or_else(|r| panic!("refused for {}", r.as_str()))
}

#[test]
fn a_lead_is_a_money_row_with_every_column() {
    let c = ok(&lead());
    assert_eq!(c.category, Category::Money);
    assert_eq!(c.notes, Notes::default());
    let row = c.row;
    assert_eq!(row.ts, "2026-12-08 09:59:58.250");
    assert_eq!(row.lag_ms, 1_750);
    assert_eq!((row.site.as_str(), row.event, row.category), ("bbc", "quote_form_submitted", "money"));
    assert_eq!(row.visitor_id, VID);
    assert_eq!(
        (row.route_from.as_str(), row.route_to.as_str(), row.cabin, row.passengers),
        ("JFK", "FRA", "business", 2)
    );
    assert_eq!((row.source.as_str(), row.device, row.country.as_str()), ("google", "mobile", "US"));
    let props: Value = serde_json::from_str(&row.props).unwrap();
    assert_eq!(
        props,
        json!({"days_out": 40, "form": "hero", "good_lead": true, "lead_score": 71, "placement": "hero"})
    );
}

#[test]
fn the_row_s_fields_are_the_table_s_in_its_order() {
    let line = serde_json::to_value(ok(&lead()).row).unwrap();
    let keys: Vec<&str> = line.as_object().unwrap().keys().map(String::as_str).collect();
    let mut expected = vec![
        "event_id",
        "ts",
        "lag_ms",
        "site",
        "event",
        "category",
        "visitor_id",
        "session_id",
        "page",
        "pos",
        "source",
        "medium",
        "campaign",
        "device",
        "country",
        "consent",
        "ab",
        "build",
        "route_from",
        "route_to",
        "cabin",
        "passengers",
        "props",
    ];
    // serde_json's map is sorted: the same set is what matters to JSONEachRow, which reads by name.
    expected.sort_unstable();
    assert_eq!(keys, expected);
}

// ── the time (part 5: a number lands in year 58905, a missing one in 1970) ─────────────────────────────────────

#[test]
fn a_time_sent_as_a_number_is_refused() {
    for ts in [json!(1_796_724_000_123_i64), json!(1_796_724_000), json!(null)] {
        assert_eq!(check(&with(lead(), "ts", ts.clone()), &ctx()).unwrap_err(), Refusal::Ts, "{ts}");
    }
    assert_eq!(check(&without(lead(), "ts"), &ctx()).unwrap_err(), Refusal::Ts);
    assert_eq!(check(&with(lead(), "ts", json!("yesterday")), &ctx()).unwrap_err(), Refusal::Ts);
}

#[test]
fn a_time_in_the_table_s_own_text_is_read_as_utc() {
    assert_eq!(ok(&with(lead(), "ts", json!("2026-12-08 09:59:58.250"))).row.ts, "2026-12-08 09:59:58.250");
    assert_eq!(ok(&with(lead(), "ts", json!("2026-12-08T11:59:58.250+02:00"))).row.ts, "2026-12-08 09:59:58.250");
}

#[test]
fn the_browser_clock_s_error_is_corrected_by_the_batch() {
    // The browser is 3 minutes slow: it sent at 09:57:00 by its clock, the engine took it at 10:00:00.
    let c = check(&lead(), &Context { skew_ms: 180_000, ..ctx() }).unwrap();
    assert_eq!(c.row.ts, "2026-12-08 10:02:58.250");
    assert!(!c.notes.clock_fixed);
}

#[test]
fn a_time_out_of_bounds_is_the_arrival_s() {
    for ts in ["2026-11-30T09:59:59Z", "2026-12-08T10:05:01Z", "1970-01-01T00:00:00Z", "2099-01-01T00:00:00Z"] {
        let c = ok(&with(lead(), "ts", json!(ts)));
        assert_eq!((c.row.ts.as_str(), c.row.lag_ms), ("2026-12-08 10:00:00.000", 0), "{ts}");
        assert!(c.notes.clock_fixed);
    }
    // Inside the bounds: kept as sent.
    assert!(!ok(&with(lead(), "ts", json!("2026-12-01T10:00:01Z"))).notes.clock_fixed);
}

// ── the envelope ────────────────────────────────────────────────────────────────────────────────────────────────

#[test]
fn an_envelope_field_missing_or_wrong_refuses_the_event() {
    let cases: [(&str, Value, Refusal); 11] = [
        ("event_id", json!("not-a-uuid"), Refusal::EventId),
        ("event_id", json!("00000000-0000-0000-0000-000000000000"), Refusal::EventId),
        ("site", json!("bbc.com"), Refusal::Site),
        ("site", json!(1), Refusal::Site),
        ("event", json!("lead_made"), Refusal::Event),
        ("event", json!("Quote_Form_Submitted"), Refusal::Event),
        ("session_id", json!(""), Refusal::SessionId),
        ("page", json!("frankfurt"), Refusal::Page),
        ("page", json!(42), Refusal::Page),
        ("consent", json!("yes"), Refusal::Consent),
        ("consent", json!(true), Refusal::Consent),
    ];
    for (field, value, refusal) in cases {
        assert_eq!(check(&with(lead(), field, value.clone()), &ctx()).unwrap_err(), refusal, "{field}={value}");
    }
    for (field, refusal) in [
        ("event_id", Refusal::EventId),
        ("site", Refusal::Site),
        ("event", Refusal::Event),
        ("session_id", Refusal::SessionId),
        ("page", Refusal::Page),
        ("consent", Refusal::Consent),
    ] {
        assert_eq!(check(&without(lead(), field), &ctx()).unwrap_err(), refusal, "{field}");
    }
    assert_eq!(check(&json!([lead()]), &ctx()).unwrap_err(), Refusal::NotAnObject);
}

#[test]
fn the_site_and_the_consent_are_read_in_any_case() {
    let c = ok(&with(with(lead(), "site", json!(" BCT ")), "consent", json!("Granted")));
    assert_eq!((c.row.site.as_str(), c.row.consent), ("bct", "granted"));
}

#[test]
fn the_engine_reads_a_consent_as_the_check_does() {
    // CodeRabbit #321: the engine's cookie follows only a consent a row can carry.
    for (value, read) in [
        (json!(" Denied "), Some("denied")),
        (json!("essential"), Some("essential")),
        (json!("yes"), None),
        (json!(true), None),
    ] {
        let e = with(lead(), "consent", value.clone());
        assert_eq!((consent_of(&e), check(&e, &ctx()).ok().map(|c| c.row.consent)), (read, read), "{value}");
    }
    assert_eq!(consent_of(&without(lead(), "consent")), None);
}

#[test]
fn an_event_sent_by_posthog_s_name_is_the_contract_s() {
    let c = ok(&with(lead(), "event", json!("quote_form_submitting")));
    assert_eq!((c.row.event, c.row.category), ("quote_form_sent", "money"));
    assert!(c.notes.posthog_name);
    assert_eq!(ok(&with(with(lead(), "event", json!("$pageview")), "props", json!({}))).row.event, "page_viewed");
}

#[test]
fn a_gen3_score_is_a_product_row_with_its_seven_props() {
    // gen3/README.md: the site logs each score as gen3_scored, and the engine keeps what the score read, the visit's
    // start its read found among it, in milliseconds since 1970: a whole number past 32 bits (CodeRabbit #321).
    let trip_free = ["route_from", "route_to", "cabin", "passengers"].into_iter().fold(lead(), without);
    let props = json!({
        "gen3_t": 30, "gen3_seq": "V:0 q:4.1 K:4.1 Fe:9.8", "gen3_at": 30.012, "gen3_start": 1_796_585_132_000_i64,
        "gen3_model": "live_safe_t30", "gen3_version": "gen3-bc-2026-12-10", "gen3_score": 0.43,
    });
    let c = ok(&with(with(trip_free.clone(), "event", json!("gen3_scored")), "props", props.clone()));
    assert_eq!((c.row.event, c.row.category, c.category), ("gen3_scored", "product", Category::Product));
    assert_eq!(serde_json::from_str::<Value>(&c.row.props).unwrap(), props);
    assert_eq!(c.notes, Notes::default());
    // Control: a score sent as text is dropped and counted; the event stays.
    let c =
        ok(&with(with(trip_free, "event", json!("gen3_scored")), "props", json!({"gen3_t": 30, "gen3_score": "0.43"})));
    assert_eq!((c.row.event, c.row.props.as_str(), c.notes.props_dropped), ("gen3_scored", r#"{"gen3_t":30}"#, 1));
}

#[test]
fn a_failed_gen3_score_request_is_a_tech_row_apart_from_the_scores() {
    // gen3/README.md: a request for a score that failed is logged as gen3_score_failed, so an outage of the scoring
    // service shows apart from the visits it finds not eligible, which log nothing (CodeRabbit #321).
    let trip_free = ["route_from", "route_to", "cabin", "passengers"].into_iter().fold(lead(), without);
    let failed = |props: Value| ok(&with(with(trip_free.clone(), "event", json!("gen3_score_failed")), "props", props));
    let status = json!({"gen3_t": 30, "gen3_reason": "status", "gen3_status": 503});
    let c = failed(status.clone());
    assert_eq!((c.row.event, c.row.category, c.category), ("gen3_score_failed", "tech", Category::Tech));
    assert_eq!(serde_json::from_str::<Value>(&c.row.props).unwrap(), status);
    assert_eq!(c.notes, Notes::default());
    // No answer has no status: the null is kept.
    let network = json!({"gen3_t": 0, "gen3_reason": "network", "gen3_status": null});
    let c = failed(network.clone());
    assert_eq!((serde_json::from_str::<Value>(&c.row.props).unwrap(), c.notes.props_dropped), (network, 0));
    // Control: a reason the contract does not name, and a time sent as text, are dropped and counted; the event stays.
    let c = failed(json!({"gen3_t": "30", "gen3_reason": "timeout", "gen3_status": 504}));
    assert_eq!(
        (c.row.event, c.row.props.as_str(), c.notes.props_dropped),
        ("gen3_score_failed", r#"{"gen3_status":504}"#, 2)
    );
}

#[test]
fn the_page_is_its_path_only() {
    let c = ok(&with(lead(), "page", json!("https://buybusinessclass.com/flights/rome?gclid=abc#top")));
    assert_eq!(c.row.page, "/flights/rome");
    assert!(c.notes.page_trimmed);
    assert_eq!(ok(&with(lead(), "page", json!("https://buybusinessclass.com"))).row.page, "/");
    // A slash in the query or the fragment of an address without a path is no path: the page is the root
    // (CodeRabbit #321).
    for page in ["https://buybusinessclass.com?next=/flights/rome", "https://buybusinessclass.com#/flights/rome"] {
        let c = ok(&with(lead(), "page", json!(page)));
        assert_eq!((c.row.page.as_str(), c.notes.page_trimmed), ("/", true), "{page}");
    }
    // Control: a real path keeps itself, its query cut, a slash in that query too.
    let c = ok(&with(lead(), "page", json!("http://buybusinessclass.com/flights/rome?next=/x#/y")));
    assert_eq!(c.row.page, "/flights/rome");
    let c = ok(&with(lead(), "page", json!("/thank-you/ana@gmail.com")));
    assert_eq!((c.row.page.as_str(), c.notes.scrubbed), ("/thank-you/[email]", 1));
    // A path of digits keeps them: no phone number is looked for in a path (CodeRabbit #321).
    for path in ["/2026/12/08/09", "/1234567890"] {
        let c = ok(&with(lead(), "page", json!(path)));
        assert_eq!((c.row.page.as_str(), c.notes.scrubbed), (path, 0));
    }
}

#[test]
fn a_visitor_without_consent_is_the_session_alone() {
    for consent in ["denied", "unknown", "essential"] {
        assert_eq!(ok(&with(lead(), "consent", json!(consent))).row.visitor_id, SID, "{consent}");
    }
    let no_cookie = Context { cookie_visitor: None, ..ctx() };
    assert_eq!(check(&lead(), &no_cookie).unwrap().row.visitor_id, SID);
}

#[test]
fn a_row_that_forgets_its_visitor_is_the_one_check_builds_without_the_cookie() {
    // The engine takes the visitor from a row whose consent was withdrawn before it was written.
    let mut row = ok(&lead()).row;
    assert!(row.has_visitor());
    row.forget_visitor();
    assert!(!row.has_visitor());
    let no_cookie = Context { cookie_visitor: None, ..ctx() };
    assert_eq!(row, check(&lead(), &no_cookie).unwrap().row);
    // A row without consent names no visitor to forget.
    assert!(!ok(&with(lead(), "consent", json!("denied"))).row.has_visitor());
}

#[test]
fn pos_and_the_test_sides_keep_only_their_shape() {
    let c = ok(&with(
        with(lead(), "pos", json!("Route.Hero.Form")),
        "ab",
        json!(["form_left:fl_a", "form_left:fl_a", "Contact_Test:FIELD", "no-colon", 7]),
    ));
    assert_eq!(c.row.pos, "route.hero.form");
    assert_eq!(c.row.ab, vec!["form_left:fl_a", "contact_test:field"]);
    assert_eq!(c.notes.ab_dropped, 3);
    let c = ok(&with(lead(), "pos", json!("a.b.c.d")));
    assert!(c.row.pos.is_empty() && c.notes.pos_dropped);
}

#[test]
fn a_field_the_table_does_not_have_is_counted_never_written() {
    // Part 5: a misspelt field is lost without an error. The row is built from the contract's fields only.
    let c = ok(&with(with(lead(), "pasengers", json!(3)), "email", json!("a@b.co")));
    assert_eq!(c.notes.unknown_fields, 2);
    assert_eq!(c.row.passengers, 2);
}

// ── the trip ───────────────────────────────────────────────────────────────────────────────────────────────────

#[test]
fn passengers_out_of_bounds_are_left_empty_and_counted() {
    // Part 5: 300 in a UInt8 is 44, without an error.
    for n in [json!(300), json!(-1), json!(10), json!("2"), json!(2.5)] {
        let c = ok(&with(lead(), "passengers", n.clone()));
        assert_eq!((c.row.passengers, c.notes.trip_dropped), (0, 1), "{n}");
    }
    assert_eq!(ok(&with(lead(), "passengers", json!(3.0))).row.passengers, 3);
}

#[test]
fn a_wrong_route_or_cabin_is_left_empty_and_the_lead_kept() {
    let c = ok(&with(with(with(lead(), "route_from", json!("JFKX")), "route_to", json!(7)), "cabin", json!("luxury")));
    assert_eq!((c.row.route_from.as_str(), c.row.route_to.as_str(), c.row.cabin), ("", "", ""));
    assert_eq!(c.notes.trip_dropped, 3);
    assert_eq!(c.category, Category::Money);
    assert_eq!(ok(&with(lead(), "cabin", json!("Premium Economy"))).row.cabin, "premium");
    assert_eq!(ok(&with(lead(), "cabin", json!("premium_economy"))).row.cabin, "premium");
}

#[test]
fn an_event_without_a_trip_carries_none() {
    let shown = with(with(lead(), "event", json!("proactive_shown")), "props", json!({"trigger": "quote"}));
    let c = ok(&shown);
    assert_eq!((c.row.route_from.as_str(), c.row.route_to.as_str(), c.row.cabin, c.row.passengers), ("", "", "", 0));
    assert_eq!(c.notes.trip_dropped, 4);
    assert_eq!(c.category, Category::Product);
}

// ── the props ──────────────────────────────────────────────────────────────────────────────────────────────────

#[test]
fn a_prop_unknown_or_of_the_wrong_type_is_dropped_and_counted() {
    let props = json!({
        "form": "hero", "lead_score": "71", "good_lead": "yes", "days_out": 40.0, "lead_class": null,
        "email": "ana@gmail.com", "nonsense": [1, 2],
    });
    let c = ok(&with(lead(), "props", props));
    let kept: Value = serde_json::from_str(&c.row.props).unwrap();
    assert_eq!(kept, json!({"days_out": 40, "form": "hero"}));
    assert_eq!(c.notes.props_dropped, 5);
}

#[test]
fn null_is_kept_only_where_the_contract_allows_it() {
    let seen = with(
        with(lead(), "event", json!("quote_price_seen")),
        "props",
        json!({"price": null, "price_shown": 1240, "trip_type": null}),
    );
    let c = ok(&seen);
    let kept: Value = serde_json::from_str(&c.row.props).unwrap();
    assert_eq!(kept, json!({"price": null, "price_shown": 1240}));
    assert_eq!(c.notes.props_dropped, 1);
}

#[test]
fn personal_data_never_reaches_a_prop() {
    let left = with(
        with(lead(), "event", json!("chat_channel_given")),
        "props",
        json!({"tunnel": "sales", "channel": "email", "where": "call me at +1 305 555 0100",
                                    "auto": true}),
    );
    // A text that is a phone number goes whole; one with an email loses the email.
    let c = ok(&with(left.clone(), "props", json!({"tunnel": "sales", "where": "+1 305 555 0100"})));
    assert_eq!(serde_json::from_str::<Value>(&c.row.props).unwrap()["where"], "[phone]");
    let c = ok(&with(left, "props", json!({"tunnel": "sales", "where": "ana@gmail.com wrote"})));
    assert_eq!(serde_json::from_str::<Value>(&c.row.props).unwrap()["where"], "[email] wrote");
    assert_eq!(c.notes.scrubbed, 1);
}

#[test]
fn an_identifier_of_digits_keeps_its_value_and_a_phone_number_still_goes() {
    // CodeRabbit #321: request_id and lead_id are of kind `id`: ten digits are the request's id, never "[phone]",
    // and an email in one still goes. Control: a text prop that is a phone number is still taken out.
    let seen = |props: Value| {
        let c = ok(&with(with(lead(), "event", json!("quote_price_seen")), "props", props));
        (serde_json::from_str::<Value>(&c.row.props).unwrap(), c.notes.scrubbed)
    };
    let (props, scrubbed) = seen(json!({"request_id": "1234567890", "lead_id": "0721123456", "quote_ref": "Q-1"}));
    assert_eq!(
        (props["request_id"].clone(), props["lead_id"].clone(), props["quote_ref"].clone(), scrubbed),
        (json!("1234567890"), json!("0721123456"), json!("Q-1"), 0)
    );
    let (props, scrubbed) = seen(json!({"lead_id": "ana@gmail.com"}));
    assert_eq!((props["lead_id"].clone(), scrubbed), (json!("[email]"), 1));
    let (props, scrubbed) = seen(json!({"shown_in": "0721123456"}));
    assert_eq!((props["shown_in"].clone(), scrubbed), (json!("[phone]"), 1));
}

#[test]
fn an_enum_a_list_and_a_date_keep_their_values() {
    let blocked = with(
        with(lead(), "event", json!("quote_form_blocked")),
        "props",
        json!({"fields": ["email", "phone"], "form": "hero"}),
    );
    let kept: Value = serde_json::from_str(&ok(&blocked).row.props).unwrap();
    assert_eq!(kept["fields"], json!(["email", "phone"]));
    let closed = with(with(lead(), "event", json!("chat_closed")), "props", json!({"tunnel": "billing"}));
    let c = ok(&closed);
    assert_eq!((c.row.props.as_str(), c.notes.props_dropped), ("{}", 1));
    let search = with(
        with(lead(), "event", json!("search_submitted")),
        "props",
        json!({"depart_date": "2027-05-01", "return_date": "2027-02-30", "adults": 2}),
    );
    let kept: Value = serde_json::from_str(&ok(&search).row.props).unwrap();
    assert_eq!(kept, json!({"adults": 2, "depart_date": "2027-05-01"}));
}

#[test]
fn a_long_text_is_cut_and_counted() {
    let c = ok(&with(lead(), "props", json!({"form": "x".repeat(600)})));
    let kept: Value = serde_json::from_str(&c.row.props).unwrap();
    assert_eq!(kept["form"].as_str().unwrap().chars().count(), MAX_TEXT);
    assert_eq!(c.notes.truncated, 1);
}

#[test]
fn the_session_s_city_goes_on_session_started_only() {
    let started = json!({
        "event_id": EID, "ts": "2026-12-08T09:59:00Z", "site": "bbc", "event": "session_started",
        "session_id": SID, "page": "/", "consent": "granted",
        "props": {"landing": "/flights/rome", "city": "Paris", "click_ids": ["gclid"]},
    });
    let kept: Value = serde_json::from_str(&ok(&started).row.props).unwrap();
    assert_eq!(kept["city"], "Miami");
    assert_eq!(kept["click_ids"], json!(["gclid"]));
    let kept: Value = serde_json::from_str(&ok(&lead()).row.props).unwrap();
    assert!(kept.get("city").is_none());
}

#[test]
fn every_refusal_has_its_name() {
    let names: Vec<&str> = Refusal::ALL.iter().map(|r| r.as_str()).collect();
    assert_eq!(names, ["not_an_object", "event_id", "ts", "site", "event", "session_id", "page", "consent"]);
}

#[test]
fn every_row_tells_when_the_engine_took_it() {
    // CodeRabbit #321: a visitor's erasure waits until the engine holds no row taken before it (/health's
    // oldest_waiting_ms). A row's ts and lag_ms give the arrival back: the time kept, corrected by the batch's skew,
    // or replaced for being out of bounds (a week back, minutes ahead). Control: a ts not in the shape gives none.
    for v in
        [lead(), with(lead(), "ts", json!("2026-11-20T10:00:00Z")), with(lead(), "ts", json!("2026-12-08T10:10:00Z"))]
    {
        assert_eq!(ok(&v).row.received_ms(), Some(ARRIVAL), "{v}");
    }
    let skewed = check(&lead(), &Context { skew_ms: 3_000, ..ctx() }).unwrap_or_else(|r| panic!("{}", r.as_str()));
    assert_eq!((skewed.row.ts.as_str(), skewed.row.received_ms()), ("2026-12-08 10:00:01.250", Some(ARRIVAL)));
    let mut odd = ok(&lead()).row;
    odd.ts = "yesterday".into();
    assert_eq!(odd.received_ms(), None);
}
