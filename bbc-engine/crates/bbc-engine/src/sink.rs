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

/// How many ids one batch lookup names: 1,000 make about 40 KB of query, far under ClickHouse's max_query_size
/// (256 KiB), whatever ENGINE_BATCH_ROWS is.
pub const LOOKUP_IDS: usize = 1_000;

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

    /// The ids (as u128) of these rows that the table holds already: a batch whose last write failed. A batch's
    /// rows keep the time they came with, so a row an earlier try wrote holds the same `ts`.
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
        if status.is_success() {
            return Ok(());
        }
        let text = response.text().await.unwrap_or_default();
        Err(format!("clickhouse {status}: {}", text.chars().take(300).collect::<String>()))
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
            // The ids go in the query's text, read back as UUIDs here first: a batch's would not fit an address.
            let ids: Vec<String> = part
                .iter()
                .filter_map(|r| uuid::Uuid::parse_str(&r.event_id).ok())
                .map(|u| format!("'{}'", u.hyphenated()))
                .collect();
            let (Some(oldest), Some(newest)) =
                (part.iter().map(|r| r.ts.as_str()).min(), part.iter().map(|r| r.ts.as_str()).max())
            else {
                continue;
            };
            if ids.is_empty() {
                continue;
            }
            let sql = format!(
                "SELECT toString(event_id) FROM {} WHERE ts >= {{oldest:DateTime64(3, 'UTC')}} \
                 AND ts <= {{newest:DateTime64(3, 'UTC')}} AND event_id IN ({}) FORMAT TSV",
                self.table,
                ids.join(",")
            );
            let response = self
                .client
                .post(&self.url)
                .query(&[("param_oldest", oldest), ("param_newest", newest)])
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
