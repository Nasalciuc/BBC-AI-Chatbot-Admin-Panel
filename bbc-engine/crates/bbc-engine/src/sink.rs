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

pub trait Sink: Send + Sync + 'static {
    /// Writes the rows; the same `token` with the same rows writes them once, however often it is sent.
    fn insert(&self, rows: &[Row], token: &str) -> impl Future<Output = Result<(), String>> + Send;
}

pub struct ClickHouse {
    client: reqwest::Client,
    url: String,
    user: String,
    password: String,
    query: String,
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
}
