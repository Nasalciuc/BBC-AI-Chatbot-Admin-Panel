//! Where rows go: ClickHouse's HTTP interface, one INSERT … FORMAT JSONEachRow per write, with its
//! insert_deduplication_token so a write sent again lands once (rule 1 of part 5).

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

/// How far back from a money event's time the engine looks for an earlier write of it: the checks keep a time
/// within 7 days of its arrival, and a page sends a money event again within those 7 days or never.
pub const LOOK_BACK_DAYS: u32 = 8;

pub trait Sink: Send + Sync + 'static {
    /// Writes the rows; the same `token` with the same rows writes them once, however often it is sent.
    fn insert(&self, rows: &[Row], token: &str) -> impl Future<Output = Result<(), String>> + Send;

    /// Whether the table holds this event already: a write ClickHouse took whose answer was lost, sent again. The
    /// token alone does not cover it: ClickHouse keeps the last 1,000 tokens of a table, about seven hours of ours,
    /// and only within one month's partition (CodeRabbit #321).
    fn exists(&self, row: &Row) -> impl Future<Output = Result<bool, String>> + Send;
}

pub struct ClickHouse {
    client: reqwest::Client,
    url: String,
    user: String,
    password: String,
    query: String,
    lookup: String,
}

impl ClickHouse {
    pub fn new(cfg: &crate::config::Config) -> Result<ClickHouse, String> {
        let client = reqwest::Client::builder()
            // The engine's profile stops a query at 10 s (server/users.d/bbc.xml); the client waits a little longer.
            .timeout(Duration::from_secs(15))
            .build()
            .map_err(|e| format!("http client: {e}"))?;
        Ok(ClickHouse {
            client,
            url: cfg.clickhouse_url.trim_end_matches('/').to_string() + "/",
            user: cfg.clickhouse_user.clone(),
            password: cfg.clickhouse_password.clone(),
            query: format!("INSERT INTO {} ({}) FORMAT JSONEachRow", cfg.table, COLUMNS.join(", ")),
            // By the sort key (site, event, the days around the time), then the id: a few granules read.
            lookup: format!(
                "SELECT count() > 0 FROM {} WHERE site = {{site:String}} AND event = {{event:String}} \
                 AND ts >= {{ts:DateTime64(3, 'UTC')}} - INTERVAL {LOOK_BACK_DAYS} DAY \
                 AND ts <= {{ts:DateTime64(3, 'UTC')}} + INTERVAL 1 DAY AND event_id = {{id:UUID}} FORMAT TSV",
                cfg.table
            ),
        })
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
                ("param_ts", row.ts.as_str()),
                ("param_id", row.event_id.as_str()),
            ])
            .basic_auth(&self.user, Some(&self.password))
            .body(self.lookup.clone())
            .send()
            .await
            .map_err(|e| format!("clickhouse unreachable: {e}"))?;
        let status = response.status();
        let text = response.text().await.unwrap_or_default();
        if !status.is_success() {
            return Err(format!("clickhouse {status}: {}", text.chars().take(300).collect::<String>()));
        }
        match text.trim() {
            "1" => Ok(true),
            "0" => Ok(false),
            other => Err(format!("clickhouse answered the lookup with {other:?}")),
        }
    }
}
