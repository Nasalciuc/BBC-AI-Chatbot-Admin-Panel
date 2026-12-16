//! bbc-engine: /e takes the site's and the widget's events, checks each by the event contract (bbc-core) and
//! writes bbc.events in ClickHouse on two lanes (the rules of parts 2 and 5, bbc-engine/clickhouse/README.md).

pub mod config;
pub mod health;
pub mod lanes;
pub mod routes;
pub mod seen;
pub mod sink;
pub mod withdrawals;

/// Now, in ms since 1970, UTC.
pub fn now_ms() -> i64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_millis() as i64).unwrap_or(0)
}
