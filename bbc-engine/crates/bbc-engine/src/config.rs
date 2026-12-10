//! The engine's settings, from the environment. A setting that cannot be read stops the start: an engine that
//! runs with a wrong one loses events without a word.

use std::env;
use std::time::Duration;

/// Debug shows every setting but the password, and of CLICKHOUSE_URL its scheme, host and port (CodeRabbit #321).
#[derive(Clone)]
pub struct Config {
    /// PORT (Railway sets it).
    pub port: u16,
    /// CLICKHOUSE_URL, e.g. http://clickhouse.railway.internal:8123: its HTTP interface. The address alone: a user,
    /// a password or a query in it stops the start (`address`).
    pub clickhouse_url: String,
    /// CLICKHOUSE_USER (bbc_engine: INSERT and SELECT on bbc.*) and CLICKHOUSE_PASSWORD.
    pub clickhouse_user: String,
    pub clickhouse_password: String,
    /// ENGINE_TABLE, bbc.events.
    pub table: String,
    /// ENGINE_ALLOWED_ORIGINS, comma separated: the pages that may send events from a browser.
    pub allowed_origins: Vec<String>,
    /// ENGINE_COOKIE_SITES, comma separated (buybusinessclass.com, businessclass-tickets.com): the sites the engine
    /// serves. A page keeps the engine's cookies (SameSite=Lax) only when the engine's address is of its own site:
    /// read for a browser too old to say so itself (routes::keeps_cookies).
    pub cookie_sites: Vec<String>,
    /// The "rest" lane: a batch every ENGINE_BATCH_SECONDS (30) or at ENGINE_BATCH_ROWS (5,000), the rules of part 2.
    pub batch_every: Duration,
    pub batch_rows: usize,
    /// The most bytes a batch holds, as the JSONEachRow it is sent as: BATCH_BYTES, from no variable (a test sets
    /// its own).
    pub batch_bytes: usize,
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
            cookie_sites,
            batch_every,
            batch_rows,
            batch_bytes,
            buffer_rows,
            shutdown_drain,
            country_headers,
            city_headers,
        } = self;
        f.debug_struct("Config")
            .field("port", port)
            .field("clickhouse_url", &shown(clickhouse_url))
            .field("clickhouse_user", clickhouse_user)
            .field("clickhouse_password", &"<redacted>")
            .field("table", table)
            .field("allowed_origins", allowed_origins)
            .field("cookie_sites", cookie_sites)
            .field("batch_every", batch_every)
            .field("batch_rows", batch_rows)
            .field("batch_bytes", batch_bytes)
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

/// The most rows in a batch: a batch must be one block of ClickHouse's INSERT (under max_insert_block_size rows), so
/// it is one part, written whole or not at all, and a retry's lookup that finds one of its rows finds all of it
/// (lanes.rs).
pub const MAX_BATCH_ROWS: u64 = 100_000;

/// The most bytes in a batch, as the JSONEachRow it is sent as, for the same block: ClickHouse parses an INSERT in
/// chunks of min_chunk_bytes_for_parallel_parsing (parallel parsing is on by default), and its docs promise one block
/// only under one chunk ("Transactional (ACID) support"). 8 MiB leaves room under the 10 MiB of a chunk. A row is at
/// most some tens of KB (bbc-core clips its texts and lists), so 5,000 of them could pass a chunk. The CI job
/// clickhouse reads these numbers here and the server's settings as bbc_engine has them, and sends a batch of nearly
/// this many bytes, which must be one part of one block (tests/check_server.py, check_one_block; CodeRabbit #321).
pub const BATCH_BYTES: usize = 8 << 20;

/// ClickHouse's own numbers, its defaults (26.11), that a batch stays under: the chunk of parallel parsing and the
/// rows of an INSERT's block. The build stops when a batch could pass them.
const CLICKHOUSE_PARSING_CHUNK_BYTES: usize = 10 << 20;
const CLICKHOUSE_INSERT_BLOCK_ROWS: u64 = 1_048_449;
const _: () = assert!(BATCH_BYTES < CLICKHOUSE_PARSING_CHUNK_BYTES && MAX_BATCH_ROWS < CLICKHOUSE_INSERT_BLOCK_ROWS);

fn batch_rows(rows: u64) -> Result<usize, String> {
    if rows > MAX_BATCH_ROWS {
        return Err(format!(
            "ENGINE_BATCH_ROWS is {rows}, over {MAX_BATCH_ROWS}: a batch must stay one block of ClickHouse's INSERT, \
             one part written whole"
        ));
    }
    Ok(rows as usize)
}

fn batch_every(seconds: u64) -> Result<Duration, String> {
    if seconds > MAX_BATCH_SECONDS {
        return Err(format!(
            "ENGINE_BATCH_SECONDS is {seconds}, over {MAX_BATCH_SECONDS}: a waiting row must be asked about its \
             consent again before the engine forgets a withdrawal"
        ));
    }
    Ok(Duration::from_secs(seconds))
}

/// CLICKHOUSE_URL is the server's address and nothing more: http(s), a host, a port maybe. A user or a password in it
/// would be shown wherever the address is (the settings' Debug, an error of the client), and a query is no part of
/// an address: the start stops, its message naming what is wrong and never the URL (CodeRabbit #321). The user and
/// the password go in CLICKHOUSE_USER and CLICKHOUSE_PASSWORD.
fn address(url: &str) -> Result<(), String> {
    let parsed = reqwest::Url::parse(url).map_err(|e| format!("CLICKHOUSE_URL is no address: {e}"))?;
    if !matches!(parsed.scheme(), "http" | "https") || parsed.host_str().is_none() {
        return Err("CLICKHOUSE_URL is no http(s) address with a host".into());
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("CLICKHOUSE_URL carries a user or a password: give them in CLICKHOUSE_USER and \
                    CLICKHOUSE_PASSWORD"
            .into());
    }
    if parsed.query().is_some() || parsed.fragment().is_some() {
        return Err("CLICKHOUSE_URL carries a query or a fragment: the address alone, please".into());
    }
    Ok(())
}

/// The address as it may be shown: its scheme, host and port.
fn shown(url: &str) -> String {
    match reqwest::Url::parse(url) {
        Ok(u) => format!(
            "{}://{}{}",
            u.scheme(),
            u.host_str().unwrap_or(""),
            u.port().map(|p| format!(":{p}")).unwrap_or_default()
        ),
        Err(_) => "<not an address>".into(),
    }
}

const SITE_ORIGINS: &str = "https://buybusinessclass.com,https://www.buybusinessclass.com,\
https://businessclass-tickets.com,https://www.businessclass-tickets.com";
const COOKIE_SITES: &str = "buybusinessclass.com,businessclass-tickets.com";

impl Config {
    pub fn from_env() -> Result<Config, String> {
        Config::from_vars(|name| env::var(name).ok())
    }

    /// The settings, each read by `get`: the environment, or a test's own.
    pub fn from_vars(get: impl Fn(&str) -> Option<String>) -> Result<Config, String> {
        let var = |name: &str| get(name).map(|v| v.trim().to_string()).filter(|v| !v.is_empty());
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
        address(&clickhouse_url)?;
        Ok(Config {
            port: u16::try_from(number("PORT", 8080)?).map_err(|e| format!("PORT: {e}"))?,
            clickhouse_url,
            clickhouse_user: var("CLICKHOUSE_USER").unwrap_or_else(|| "bbc_engine".into()),
            // The password as it is, never trimmed: the server takes its variable's value whole
            // (server/bbc-entrypoint.sh hashes it so), and a space at either end is part of it (CodeRabbit #321).
            clickhouse_password: get("CLICKHOUSE_PASSWORD")
                .filter(|v| !v.is_empty())
                .ok_or("CLICKHOUSE_PASSWORD is not set")?,
            table: var("ENGINE_TABLE").unwrap_or_else(|| "bbc.events".into()),
            allowed_origins: list("ENGINE_ALLOWED_ORIGINS", SITE_ORIGINS),
            cookie_sites: list("ENGINE_COOKIE_SITES", COOKIE_SITES)
                .into_iter()
                .map(|s| s.trim_matches('.').to_string())
                .filter(|s| !s.is_empty())
                .collect(),
            batch_every: batch_every(number("ENGINE_BATCH_SECONDS", 30)?)?,
            batch_rows: batch_rows(number("ENGINE_BATCH_ROWS", 5_000)?)?,
            batch_bytes: BATCH_BYTES,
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
            cookie_sites: COOKIE_SITES.split(',').map(String::from).collect(),
            batch_every: Duration::from_secs(30),
            batch_rows: 5_000,
            batch_bytes: BATCH_BYTES,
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
    fn a_batch_stays_under_one_block_of_clickhouse_s_insert() {
        // CodeRabbit #321: a batch is one part only while it is one block of the INSERT.
        assert_eq!(batch_rows(5_000), Ok(5_000));
        assert_eq!(batch_rows(MAX_BATCH_ROWS), Ok(MAX_BATCH_ROWS as usize));
        assert!(batch_rows(MAX_BATCH_ROWS + 1).unwrap_err().starts_with("ENGINE_BATCH_ROWS"));
    }

    #[test]
    fn debug_never_shows_the_password() {
        // CodeRabbit #321: a {cfg:?} in a log or a panic.
        let shown = format!("{:?}", Config::for_tests());
        assert!(!shown.contains("not-a-password") && shown.contains("clickhouse_password: \"<redacted>\""), "{shown}");
        // Control: the other settings are there.
        assert!(shown.contains("clickhouse_user: \"bbc_engine\"") && shown.contains("batch_rows: 5000"), "{shown}");
    }

    /// The variables of a start, CLICKHOUSE_URL given.
    fn with_url(url: &'static str) -> impl Fn(&str) -> Option<String> {
        move |name| match name {
            "CLICKHOUSE_URL" => Some(url.to_string()),
            "CLICKHOUSE_PASSWORD" => Some("not-a-password".to_string()),
            _ => None,
        }
    }

    #[test]
    fn a_url_that_carries_a_user_a_password_or_a_query_stops_the_start_and_is_never_shown() {
        // CodeRabbit #321: CLICKHOUSE_URL=http://bbc_engine:...@host:8123 put the password in {cfg:?}, and in the
        // start's error, which named the URL.
        for url in [
            "http://bbc_engine:url-secret@ch.internal:8123",
            "http://url-secret@ch.internal:8123",
            "http://ch.internal:8123/?password=url-secret",
            "http://ch.internal:8123/#url-secret",
            "ftp://bbc_engine:url-secret@ch.internal",
        ] {
            let refused = Config::from_vars(with_url(url)).unwrap_err();
            assert!(refused.starts_with("CLICKHOUSE_URL") && !refused.contains("url-secret"), "{url}: {refused}");
        }
        // Control: the server's address alone starts, and is shown as it is.
        let cfg = Config::from_vars(with_url("http://clickhouse.railway.internal:8123")).unwrap();
        let shown = format!("{cfg:?}");
        assert!(shown.contains("clickhouse_url: \"http://clickhouse.railway.internal:8123\""), "{shown}");
    }

    #[test]
    fn the_password_is_read_as_it_is_and_the_other_settings_trimmed() {
        // CodeRabbit #321: the server hashes CH_ENGINE_PASSWORD whole, spaces at its ends too.
        let vars = |password: &'static str| {
            move |name: &str| match name {
                "CLICKHOUSE_URL" => Some("http://clickhouse.railway.internal:8123".to_string()),
                "CLICKHOUSE_PASSWORD" => Some(password.to_string()),
                "CLICKHOUSE_USER" => Some("  bbc_engine \n".to_string()),
                "ENGINE_BATCH_ROWS" => Some(" 100 ".to_string()),
                _ => None,
            }
        };
        let cfg = Config::from_vars(vars("  a password, spaced \n")).unwrap();
        assert_eq!(cfg.clickhouse_password, "  a password, spaced \n");
        // Control: a name and a number are trimmed as before.
        assert_eq!((cfg.clickhouse_user.as_str(), cfg.batch_rows), ("bbc_engine", 100));
        assert_eq!(Config::from_vars(vars("")).unwrap_err(), "CLICKHOUSE_PASSWORD is not set");
    }

    #[test]
    fn debug_shows_of_the_url_its_scheme_host_and_port_alone() {
        // A Config built otherwise than from the variables: Debug still shows no user, password or query.
        let cfg = Config {
            clickhouse_url: "https://bbc_engine:url-secret@ch.internal:8443/x?password=url-secret".into(),
            ..Config::for_tests()
        };
        let shown = format!("{cfg:?}");
        assert!(
            !shown.contains("url-secret") && shown.contains("clickhouse_url: \"https://ch.internal:8443\""),
            "{shown}"
        );
    }
}
