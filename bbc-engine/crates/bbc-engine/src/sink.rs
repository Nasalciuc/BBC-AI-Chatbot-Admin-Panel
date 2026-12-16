//! Where rows go: ClickHouse's HTTP interface, one INSERT … FORMAT JSONEachRow per write, with its
//! insert_deduplication_token so a write sent again lands once (rule 1 of part 5).

use std::collections::HashSet;
use std::future::Future;
use std::time::Duration;

use bbc_core::Row;

/// The columns written, in the table's order: every column of bbc.events but the alias received_at.
pub const COLUMNS: [&str; 23] = [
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

/// The money lookup (sql/money_lookup.sql, the file the CI job clickhouse runs against the server), its comments
/// taken out, on the engine's table.
pub fn money_lookup(table: &str) -> String {
    include_str!("../sql/money_lookup.sql")
        .lines()
        .filter(|line| !line.trim_start().starts_with("--"))
        .collect::<Vec<_>>()
        .join("\n")
        .replace("bbc.events", table)
}

/// How many rows one batch lookup names: 1,000 copies (id, ts and lag_ms each) make about 80 KB of query, far under
/// ClickHouse's max_query_size (256 KiB), whatever ENGINE_BATCH_ROWS is.
pub const LOOKUP_IDS: usize = 1_000;

/// The batch lookup (sql/batch_lookup.sql, the file the CI job clickhouse fills the same way and runs against the
/// server), its comments taken out, on the engine's table, for these rows (at most LOOKUP_IDS): the query, and its
/// bounds, the oldest and newest ts. Each row is named by its own copy, ('<event_id>', '<ts>', <lag_ms>). The copies
/// go in the query's text, so a row whose id or ts is not in the shape the checks give is left out, never written
/// into it. None when no row is left.
pub fn batch_lookup(table: &str, rows: &[Row]) -> Option<(String, String, String)> {
    let named: Vec<(uuid::Uuid, &Row)> = rows
        .iter()
        .filter(|r| plain_ts(&r.ts))
        .filter_map(|r| uuid::Uuid::parse_str(&r.event_id).ok().map(|id| (id, r)))
        .collect();
    let oldest = named.iter().map(|(_, r)| r.ts.as_str()).min()?;
    let newest = named.iter().map(|(_, r)| r.ts.as_str()).max()?;
    let copies: Vec<String> =
        named.iter().map(|(id, r)| format!("('{}', '{}', {})", id.hyphenated(), r.ts, r.lag_ms)).collect();
    let sql = include_str!("../sql/batch_lookup.sql")
        .lines()
        .filter(|line| !line.trim_start().starts_with("--"))
        .collect::<Vec<_>>()
        .join("\n")
        .replace("bbc.events", table)
        .replace("COPIES", &copies.join(", "));
    Some((sql, oldest.to_string(), newest.to_string()))
}

/// A ts as the checks write it, "YYYY-MM-DD hh:mm:ss.fff": digits and those separators, nothing that ends a quote.
fn plain_ts(ts: &str) -> bool {
    ts.len() == 23
        && ts.bytes().enumerate().all(|(i, b)| match i {
            4 | 7 => b == b'-',
            10 => b == b' ',
            13 | 16 => b == b':',
            19 => b == b'.',
            _ => b.is_ascii_digit(),
        })
}

/// The longest the engine waits for one answer of ClickHouse, an INSERT's or a lookup's, the whole request: the
/// engine's profile stops a query at 10 s (server/users.d/bbc.xml); the client waits a little longer. The time a row
/// can wait between two asks about its consent is counted in these (config::MAX_BATCH_SECONDS).
pub const ANSWER_SECONDS: u64 = 15;

pub trait Sink: Send + Sync + 'static {
    /// Writes the rows. The same `token` with the same rows writes them once while ClickHouse still holds the token:
    /// it keeps the last 1,000 blocks of the table, and only within one month's partition. A write that failed may
    /// have landed all the same (its answer lost), so the callers look the rows up before they write again
    /// (Sink::exists before every money event, Sink::existing before every retry of a batch).
    fn insert(&self, rows: &[Row], token: &str) -> impl Future<Output = Result<(), String>> + Send;

    /// Whether the table holds this event already: a write ClickHouse took whose answer was lost, sent again by the
    /// page. By site, event and id, in every month the table keeps: the copy may come days later and with another
    /// time than the first (CodeRabbit #321).
    fn exists(&self, row: &Row) -> impl Future<Output = Result<bool, String>> + Send;

    /// The ids (as u128) of these rows whose own copy the table holds already: a batch whose last write failed. A
    /// row's copy is its id with the ts and lag_ms it came with, so the moment it reached the engine: a batch's rows
    /// keep them from try to try, so a copy an earlier try wrote is found. A copy of the same event that an earlier
    /// request brought (the page's again, a day on, after the engine had forgotten the id) came at another time: it is
    /// not this row, and is not found (sql/batch_lookup.sql, CodeRabbit #321).
    fn existing(&self, rows: &[Row]) -> impl Future<Output = Result<HashSet<u128>, String>> + Send;
}

pub struct ClickHouse {
    client: reqwest::Client,
    url: String,
    user: String,
    password: String,
    query: String,
    lookup: String,
    table: String,
}

impl ClickHouse {
    pub fn new(cfg: &crate::config::Config) -> Result<ClickHouse, String> {
        let client = reqwest::Client::builder()
            .timeout(Duration::from_secs(ANSWER_SECONDS))
            .build()
            .map_err(|e| format!("http client: {e}"))?;
        Ok(ClickHouse {
            client,
            url: cfg.clickhouse_url.trim_end_matches('/').to_string() + "/",
            user: cfg.clickhouse_user.clone(),
            password: cfg.clickhouse_password.clone(),
            query: format!("INSERT INTO {} ({}) FORMAT JSONEachRow", cfg.table, COLUMNS.join(", ")),
            // By the sort key's first two columns (site, event), then the id: the event's few granules of each month.
            lookup: money_lookup(&cfg.table),
            table: cfg.table.clone(),
        })
    }
}

/// A lookup's answer, read whole or not at all: an answer cut on the way is an error, never fewer rows found (the
/// batch would go again without them, CodeRabbit #321).
async fn answer(response: reqwest::Response) -> Result<String, String> {
    let status = response.status();
    response.text().await.map_err(|e| format!("clickhouse {status}: the answer was cut: {e}"))
}

/// What /health may show of an error of this sink: its class, in fixed words, and an answer's status code. The error's
/// own text names ClickHouse's address, the query and, for a lookup, the event's id: the log has it (CodeRabbit #321).
pub fn class(error: &str) -> String {
    if error.starts_with("clickhouse unreachable") {
        return "clickhouse unreachable".into();
    }
    if error.starts_with("row not serialized") {
        return "row not serialized".into();
    }
    if error.contains("the answer was cut") {
        return "clickhouse answer cut".into();
    }
    if error.contains("answered the INSERT with") {
        return "clickhouse error after its 200".into();
    }
    if error.starts_with("clickhouse answered the lookup") || error.starts_with("lookup:") {
        return "clickhouse lookup answer unreadable".into();
    }
    match error.strip_prefix("clickhouse ").and_then(|rest| rest.get(..3)) {
        Some(code) if code.bytes().all(|b| b.is_ascii_digit()) => format!("clickhouse status {code}"),
        _ => "clickhouse error".into(),
    }
}

/// The rows as JSONEachRow: one JSON object a line.
pub fn json_each_row(rows: &[Row]) -> Result<String, String> {
    let mut body = String::with_capacity(rows.len() * 400);
    for row in rows {
        body.push_str(&serde_json::to_string(row).map_err(|e| format!("row not serialized: {e}"))?);
        body.push('\n');
    }
    Ok(body)
}

impl Sink for ClickHouse {
    async fn insert(&self, rows: &[Row], token: &str) -> Result<(), String> {
        let body = json_each_row(rows)?;
        let response = self
            .client
            .post(&self.url)
            .query(&[
                ("query", self.query.as_str()),
                ("insert_deduplication_token", token),
                // A field the table lacks is an error, never a silent loss (part 5).
                ("input_format_skip_unknown_fields", "0"),
            ])
            .basic_auth(&self.user, Some(&self.password))
            .header("content-type", "application/x-ndjson")
            .body(body)
            .send()
            .await
            .map_err(|e| format!("clickhouse unreachable: {e}"))?;
        let status = response.status();
        if !status.is_success() {
            let text = response.text().await.unwrap_or_default();
            return Err(format!("clickhouse {status}: {}", text.chars().take(300).collect::<String>()));
        }
        // A 2xx confirms the INSERT only with no text after it, blank space aside: ClickHouse can write an error after
        // the status it has sent (its HTTP interface's docs), and an answer cut on the way proves nothing. An INSERT's
        // answer is empty (the CI job clickhouse checks it, check_engine_rows); any text is no confirmation, and the
        // batch waits for its retry, whose lookup knows whether it landed (CodeRabbit #321).
        let text = answer(response).await?;
        if text.trim().is_empty() {
            return Ok(());
        }
        Err(format!("clickhouse {status}: answered the INSERT with {:?}", text.chars().take(300).collect::<String>()))
    }

    async fn exists(&self, row: &Row) -> Result<bool, String> {
        let response = self
            .client
            .post(&self.url)
            .query(&[
                ("param_site", row.site.as_str()),
                ("param_event", row.event),
                ("param_id", row.event_id.as_str()),
            ])
            .basic_auth(&self.user, Some(&self.password))
            .body(self.lookup.clone())
            .send()
            .await
            .map_err(|e| format!("clickhouse unreachable: {e}"))?;
        let status = response.status();
        let text = answer(response).await?;
        if !status.is_success() {
            return Err(format!("clickhouse {status}: {}", text.chars().take(300).collect::<String>()));
        }
        match text.trim() {
            "1" => Ok(true),
            "0" => Ok(false),
            other => Err(format!("clickhouse answered the lookup with {other:?}")),
        }
    }

    async fn existing(&self, rows: &[Row]) -> Result<HashSet<u128>, String> {
        let mut held = HashSet::new();
        for part in rows.chunks(LOOKUP_IDS) {
            // The copies go in the query's text: a batch's would not fit an address.
            let Some((sql, oldest, newest)) = batch_lookup(&self.table, part) else {
                continue;
            };
            let response = self
                .client
                .post(&self.url)
                .query(&[("param_oldest", oldest.as_str()), ("param_newest", newest.as_str())])
                .basic_auth(&self.user, Some(&self.password))
                .body(sql)
                .send()
                .await
                .map_err(|e| format!("clickhouse unreachable: {e}"))?;
            let status = response.status();
            let text = answer(response).await?;
            if !status.is_success() {
                return Err(format!("clickhouse {status}: {}", text.chars().take(300).collect::<String>()));
            }
            for line in text.lines().map(str::trim).filter(|l| !l.is_empty()) {
                held.insert(uuid::Uuid::parse_str(line).map_err(|e| format!("lookup: {e}"))?.as_u128());
            }
        }
        Ok(held)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_error_s_class_is_fixed_words_and_a_status_code() {
        // CodeRabbit #321: each of the sink's errors, as it writes them, and what /health keeps of it.
        let id = "0193a9b2-7c3e-7d4f-8a1b-000000000001";
        for (error, shown) in [
            (
                format!("clickhouse unreachable: error sending request for url (http://ch:8123/?param_id={id})"),
                "clickhouse unreachable",
            ),
            (
                format!("clickhouse 500 Internal Server Error: Code: 62. Syntax error near '{id}'"),
                "clickhouse status 500",
            ),
            ("clickhouse 200 OK: the answer was cut: error decoding response body".into(), "clickhouse answer cut"),
            (
                format!("clickhouse 200 OK: answered the INSERT with \"Code: 241. DB::Exception: {id}\""),
                "clickhouse error after its 200",
            ),
            (format!("clickhouse answered the lookup with \"{id}\""), "clickhouse lookup answer unreadable"),
            (format!("lookup: invalid character: {id}x"), "clickhouse lookup answer unreadable"),
            ("row not serialized: key must be a string".into(), "row not serialized"),
            ("clickhouse down".into(), "clickhouse error"),
        ] {
            assert_eq!(class(&error), shown, "{error}");
        }
    }
}
