//! The engine's settings, from the environment. A setting that cannot be read stops the start: an engine that
//! runs with a wrong one loses events without a word.

use std::env;
use std::time::Duration;

/// Debug shows every setting but the password (CodeRabbit #321).
#[derive(Clone)]
pub struct Config {
    /// PORT (Railway sets it).
    pub port: u16,
    /// CLICKHOUSE_URL, e.g. http://clickhouse.railway.internal:8123: its HTTP interface.
    pub clickhouse_url: String,
    /// CLICKHOUSE_USER (bbc_engine: INSERT and SELECT on bbc.*) and CLICKHOUSE_PASSWORD.
    pub clickhouse_user: String,
    pub clickhouse_password: String,
    /// ENGINE_TABLE, bbc.events.
    pub table: String,
    /// ENGINE_ALLOWED_ORIGINS, comma separated: the pages that may send events from a browser.
    pub allowed_origins: Vec<String>,
    /// The "rest" lane: a batch every ENGINE_BATCH_SECONDS (30) or at ENGINE_BATCH_ROWS (5,000), the rules of part 2.
    pub batch_every: Duration,
    pub batch_rows: usize,
    /// ENGINE_BUFFER_ROWS: the most rows waiting for ClickHouse; past it, new rows are dropped and counted.
    pub buffer_rows: usize,
    /// ENGINE_SHUTDOWN_SECONDS (20): the whole stop, from SIGTERM: the requests in flight are answered and what is
    /// buffered is written within it, every try cut at its end; rows left then are logged as lost and the engine
    /// exits with an error. Railway waits this long only when the service's RAILWAY_DEPLOYMENT_DRAINING_SECONDS is
    /// at least as much (a few seconds more, for the exit).
    pub shutdown_drain: Duration,
    /// The host's geo headers, read in order: the first that has a value is the country (or the city).
    pub country_headers: Vec<String>,
    pub city_headers: Vec<String>,
}

impl std::fmt::Debug for Config {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let Config {
            port,
            clickhouse_url,
            clickhouse_user,
            clickhouse_password: _,
            table,
            allowed_origins,
            batch_every,
            batch_rows,
            buffer_rows,
            shutdown_drain,
            country_headers,
            city_headers,
        } = self;
        f.debug_struct("Config")
            .field("port", port)
            .field("clickhouse_url", clickhouse_url)
            .field("clickhouse_user", clickhouse_user)
            .field("clickhouse_password", &"<redacted>")
            .field("table", table)
            .field("allowed_origins", allowed_origins)
            .field("batch_every", batch_every)
            .field("batch_rows", batch_rows)
            .field("buffer_rows", buffer_rows)
            .field("shutdown_drain", shutdown_drain)
            .field("country_headers", country_headers)
            .field("city_headers", city_headers)
            .finish()
    }
}

/// The longest ENGINE_BATCH_SECONDS: a row that waits (ClickHouse away) is asked whether its consent was withdrawn
/// before each question the rest lane puts to ClickHouse, the batch's rows and the buffer's alike (lanes.rs), so
/// within a try two asks are one answer apart (sink::ANSWER_SECONDS), whatever ENGINE_BATCH_ROWS is. Between tries
/// come that try's last answer and a batch's time. 240 s keeps two asks under the 5 minutes a withdrawal is
/// remembered (withdrawals::KEEP_MS), so none is forgotten before it reaches the row.
pub const MAX_BATCH_SECONDS: u64 = 240;

/// The guard, at build time: a batch's time and two answers, one more than lanes.rs leaves between two asks, so a
/// change that adds one still fits, and 10 s for the engine's own work between them (a batch is serialized in
/// milliseconds), under the time a withdrawal is kept. A longer client timeout or batch time stops the build
/// (CodeRabbit #321).
const _: () =
    assert!((MAX_BATCH_SECONDS + 2 * crate::sink::ANSWER_SECONDS + 10) * 1000 < crate::withdrawals::KEEP_MS as u64);

fn batch_every(seconds: u64) -> Result<Duration, String> {
    if seconds > MAX_BATCH_SECONDS {
        return Err(format!(
            "ENGINE_BATCH_SECONDS is {seconds}, over {MAX_BATCH_SECONDS}: a waiting row must be asked about its \
             consent again before the engine forgets a withdrawal"
        ));
    }
    Ok(Duration::from_secs(seconds))
}

const SITE_ORIGINS: &str = "https://buybusinessclass.com,https://www.buybusinessclass.com,\
https://businessclass-tickets.com,https://www.businessclass-tickets.com";

impl Config {
    pub fn from_env() -> Result<Config, String> {
        let var = |name: &str| env::var(name).ok().map(|v| v.trim().to_string()).filter(|v| !v.is_empty());
        let number = |name: &str, default: u64| -> Result<u64, String> {
            match var(name) {
                None => Ok(default),
                Some(v) => {
                    v.parse::<u64>().ok().filter(|n| *n > 0).ok_or(format!("{name} is not a positive number: {v}"))
                }
            }
        };
        let list = |name: &str, default: &str| -> Vec<String> {
            var(name)
                .unwrap_or_else(|| default.to_string())
                .split(',')
                .map(|s| s.trim().to_ascii_lowercase())
                .filter(|s| !s.is_empty())
                .collect()
        };
        let clickhouse_url = var("CLICKHOUSE_URL").ok_or("CLICKHOUSE_URL is not set")?;
        if !(clickhouse_url.starts_with("http://") || clickhouse_url.starts_with("https://")) {
            return Err(format!("CLICKHOUSE_URL is no http(s) address: {clickhouse_url}"));
        }
        Ok(Config {
            port: u16::try_from(number("PORT", 8080)?).map_err(|e| format!("PORT: {e}"))?,
            clickhouse_url,
            clickhouse_user: var("CLICKHOUSE_USER").unwrap_or_else(|| "bbc_engine".into()),
            clickhouse_password: var("CLICKHOUSE_PASSWORD").ok_or("CLICKHOUSE_PASSWORD is not set")?,
            table: var("ENGINE_TABLE").unwrap_or_else(|| "bbc.events".into()),
            allowed_origins: list("ENGINE_ALLOWED_ORIGINS", SITE_ORIGINS),
            batch_every: batch_every(number("ENGINE_BATCH_SECONDS", 30)?)?,
            batch_rows: number("ENGINE_BATCH_ROWS", 5_000)? as usize,
            buffer_rows: number("ENGINE_BUFFER_ROWS", 200_000)? as usize,
            shutdown_drain: Duration::from_secs(number("ENGINE_SHUTDOWN_SECONDS", 20)?),
            country_headers: list("ENGINE_COUNTRY_HEADERS", "cf-ipcountry,x-vercel-ip-country,x-country-code"),
            city_headers: list("ENGINE_CITY_HEADERS", "cf-ipcity,x-vercel-ip-city"),
        })
    }

    /// A configuration for the tests: a sink stands in for ClickHouse.
    pub fn for_tests() -> Config {
        Config {
            port: 0,
            clickhouse_url: "http://clickhouse.invalid:8123".into(),
            clickhouse_user: "bbc_engine".into(),
            clickhouse_password: "not-a-password".into(),
            table: "bbc.events".into(),
            allowed_origins: vec!["https://buybusinessclass.com".into()],
            batch_every: Duration::from_secs(30),
            batch_rows: 5_000,
            buffer_rows: 200_000,
            shutdown_drain: Duration::from_millis(300),
            country_headers: vec!["cf-ipcountry".into()],
            city_headers: vec!["cf-ipcity".into()],
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_batch_s_time_stays_under_the_time_a_withdrawal_is_remembered() {
        assert_eq!(batch_every(30), Ok(Duration::from_secs(30)));
        assert_eq!(batch_every(MAX_BATCH_SECONDS), Ok(Duration::from_secs(MAX_BATCH_SECONDS)));
        assert!(batch_every(MAX_BATCH_SECONDS + 1).unwrap_err().contains("ENGINE_BATCH_SECONDS"));
        // The bound against the time a withdrawal is kept is checked as the engine is built (the guard above).
    }

    #[test]
    fn debug_never_shows_the_password() {
        // CodeRabbit #321: a {cfg:?} in a log or a panic.
        let shown = format!("{:?}", Config::for_tests());
        assert!(!shown.contains("not-a-password") && shown.contains("clickhouse_password: \"<redacted>\""), "{shown}");
        // Control: the other settings are there.
        assert!(shown.contains("clickhouse_user: \"bbc_engine\"") && shown.contains("batch_rows: 5000"), "{shown}");
    }
}
