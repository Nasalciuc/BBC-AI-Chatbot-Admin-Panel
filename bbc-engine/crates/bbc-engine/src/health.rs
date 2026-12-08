//! Every event the engine does not write as it came is counted here and shown at /health (rule 2 of CLAUDE.md:
//! a failure the system does not count is one the client finds).

use std::sync::Mutex;
use std::sync::atomic::{AtomicI64, AtomicU64, Ordering};

use bbc_core::{Notes, Refusal};
use serde_json::{Value, json};

#[derive(Default)]
pub struct Health {
    pub requests: AtomicU64,
    pub accepted: AtomicU64,
    pub duplicates: AtomicU64,
    /// Requests from a robot's user agent: nothing written.
    pub robots: AtomicU64,
    /// Requests from a page not in ENGINE_ALLOWED_ORIGINS.
    pub origins_refused: AtomicU64,
    /// Bodies that are no batch, or hold too many events.
    pub bad_bodies: AtomicU64,
    pub refused: [AtomicU64; Refusal::ALL.len()],
    pub props_dropped: AtomicU64,
    pub scrubbed: AtomicU64,
    pub truncated: AtomicU64,
    pub trip_dropped: AtomicU64,
    pub clock_fixed: AtomicU64,
    pub posthog_names: AtomicU64,
    pub unknown_fields: AtomicU64,
    pub ab_dropped: AtomicU64,
    pub pos_dropped: AtomicU64,
    pub pages_trimmed: AtomicU64,
    pub money_written: AtomicU64,
    pub money_failed: AtomicU64,
    /// Money events sent again that ClickHouse held already (an earlier write whose answer was lost): not written twice.
    pub money_already_written: AtomicU64,
    /// Lookups for an earlier write that failed: nothing written, the page asked to send again (503).
    pub money_lookups_failed: AtomicU64,
    /// Copies of a money event sent while its first write was still unanswered: told to send again.
    pub money_resent_while_writing: AtomicU64,
    /// Money events of a request past routes::REQUEST_BUDGET, not tried or cut while they waited: sent again (503).
    pub money_out_of_time: AtomicU64,
    pub rest_rows_written: AtomicU64,
    pub rest_batches_written: AtomicU64,
    pub rest_batches_failed: AtomicU64,
    /// Rows dropped because the buffer was full (ClickHouse away for long).
    pub rest_rows_dropped: AtomicU64,
    /// Rows refused while the engine stops, after its writer's last look at the buffer: sent again (503).
    pub rest_rows_refused_stopping: AtomicU64,
    /// Rows of a batch tried before that the table held already (a write whose answer was lost): not written twice.
    pub rest_rows_already_written: AtomicU64,
    /// Lookups for such a batch that failed: the batch waits for the next try.
    pub rest_lookups_failed: AtomicU64,
    /// Answers with consent granted that did not set the cookie: a withdrawal was answered while they were written.
    pub cookies_held_back: AtomicU64,
    /// Withdrawals not kept for such answers (a flood of them): the cookie then goes with the next batch.
    pub withdrawals_not_kept: AtomicU64,
    pub last_ok_ms: AtomicI64,
    /// The order of the writes' outcomes: the last error counts only when no write worked after it.
    outcomes: AtomicU64,
    last_ok_outcome: AtomicU64,
    pub last_error: Mutex<Option<(u64, i64, String)>>,
}

fn add(counter: &AtomicU64, n: u64) {
    if n > 0 {
        counter.fetch_add(n, Ordering::Relaxed);
    }
}

fn get(counter: &AtomicU64) -> u64 {
    counter.load(Ordering::Relaxed)
}

impl Health {
    pub fn refusal(&self, r: Refusal) {
        let i = Refusal::ALL.iter().position(|x| *x == r).expect("every refusal is in ALL");
        add(&self.refused[i], 1);
    }

    /// What the check changed or left out of an accepted event.
    pub fn note(&self, n: &Notes) {
        add(&self.props_dropped, u64::from(n.props_dropped));
        add(&self.scrubbed, u64::from(n.scrubbed));
        add(&self.truncated, u64::from(n.truncated));
        add(&self.trip_dropped, u64::from(n.trip_dropped));
        add(&self.clock_fixed, u64::from(n.clock_fixed));
        add(&self.posthog_names, u64::from(n.posthog_name));
        add(&self.unknown_fields, u64::from(n.unknown_fields));
        add(&self.ab_dropped, u64::from(n.ab_dropped));
        add(&self.pos_dropped, u64::from(n.pos_dropped));
        add(&self.pages_trimmed, u64::from(n.page_trimmed));
    }

    pub fn ok(&self, now_ms: i64) {
        let n = self.outcomes.fetch_add(1, Ordering::Relaxed) + 1;
        self.last_ok_outcome.store(n, Ordering::Relaxed);
        self.last_ok_ms.store(now_ms, Ordering::Relaxed);
    }

    pub fn error(&self, now_ms: i64, what: String) {
        let n = self.outcomes.fetch_add(1, Ordering::Relaxed) + 1;
        if let Ok(mut last) = self.last_error.lock() {
            *last = Some((n, now_ms, what));
        }
    }

    pub fn snapshot(&self, buffered: usize, pending: usize) -> Value {
        let refused: serde_json::Map<String, Value> = Refusal::ALL
            .iter()
            .zip(self.refused.iter())
            .map(|(r, n)| (r.as_str().to_string(), json!(get(n))))
            .collect();
        let last_error = self.last_error.lock().ok().and_then(|e| e.clone());
        let last_ok = self.last_ok_ms.load(Ordering::Relaxed);
        // The last write failed after the last one that worked: ClickHouse is not taking rows now.
        let failing = last_error.as_ref().is_some_and(|(n, _, _)| *n > self.last_ok_outcome.load(Ordering::Relaxed));
        json!({
            "status": if failing { "degraded" } else { "ok" },
            "contract_version": bbc_core::contract::CONTRACT_VERSION,
            "requests": get(&self.requests),
            "accepted": get(&self.accepted),
            "duplicates": get(&self.duplicates),
            "robots": get(&self.robots),
            "origins_refused": get(&self.origins_refused),
            "bad_bodies": get(&self.bad_bodies),
            "refused": refused,
            "changed": {
                "props_dropped": get(&self.props_dropped),
                "scrubbed": get(&self.scrubbed),
                "truncated": get(&self.truncated),
                "trip_dropped": get(&self.trip_dropped),
                "clock_fixed": get(&self.clock_fixed),
                "posthog_names": get(&self.posthog_names),
                "unknown_fields": get(&self.unknown_fields),
                "ab_dropped": get(&self.ab_dropped),
                "pos_dropped": get(&self.pos_dropped),
                "pages_trimmed": get(&self.pages_trimmed),
            },
            "money": {
                "written": get(&self.money_written),
                "failed": get(&self.money_failed),
                "already_written": get(&self.money_already_written),
                "lookups_failed": get(&self.money_lookups_failed),
                "resent_while_writing": get(&self.money_resent_while_writing),
                "out_of_time": get(&self.money_out_of_time),
            },
            "rest": {
                "rows_written": get(&self.rest_rows_written),
                "batches_written": get(&self.rest_batches_written),
                "batches_failed": get(&self.rest_batches_failed),
                "rows_dropped": get(&self.rest_rows_dropped),
                "rows_refused_stopping": get(&self.rest_rows_refused_stopping),
                "rows_already_written": get(&self.rest_rows_already_written),
                "lookups_failed": get(&self.rest_lookups_failed),
                "buffered": buffered,
                "pending": pending,
            },
            "consent": {
                "cookies_held_back": get(&self.cookies_held_back),
                "withdrawals_not_kept": get(&self.withdrawals_not_kept),
            },
            "clickhouse": {
                "last_ok_ms": if last_ok > 0 { json!(last_ok) } else { Value::Null },
                "last_error": last_error.map(|(_, at, what)| json!({"at_ms": at, "error": what})),
            },
        })
    }
}
