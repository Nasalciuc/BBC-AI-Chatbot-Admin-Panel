//! Every event the engine does not write as it came is counted here and shown at /health (rule 2 of CLAUDE.md:
//! a failure the system does not count is one the client finds).

use std::sync::Mutex;
use std::sync::atomic::{AtomicU64, Ordering};

use bbc_core::{Notes, Refusal};
use serde_json::{Value, json};

#[derive(Default)]
pub struct Health {
    pub requests: AtomicU64,
    pub accepted: AtomicU64,
    pub duplicates: AtomicU64,
    /// New events not taken because the engine keeps as many event ids as it may (seen::MAX_IDS): sent again (503).
    pub ids_full: AtomicU64,
    /// Requests from a robot's user agent: nothing written.
    pub robots: AtomicU64,
    /// Requests from a page not in ENGINE_ALLOWED_ORIGINS.
    pub origins_refused: AtomicU64,
    /// Bodies that are no batch, hold too many events, weigh over routes::MAX_BODY (413) or could not be read.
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
    /// Rows refused because the buffer was full (ClickHouse away for long): the page is asked to send them again (503).
    /// Neither this nor rows_refused_stopping counts rows lost: a refused row was never taken, and one sent again
    /// later and taken is counted here all the same (CodeRabbit #321).
    pub rest_rows_refused_full: AtomicU64,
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
    /// Answers with a consent to a page that cannot keep the engine's cookies (another site than the engine's, as
    /// businessclass-tickets.com is to e.buybusinessclass.com): no visitor is made, no cookie set, and the rows go as
    /// the session's alone (routes::keeps_cookies, CodeRabbit #321).
    pub cookies_not_kept: AtomicU64,
    /// Rows given with consent and sent as the session's alone: the engine heard a withdrawal before their INSERT was
    /// admitted (before their request came, while an earlier write of the request waited, in the buffer, or during a
    /// lead's lookup). Counted once ClickHouse acknowledges that INSERT: a row refused (503), or found written already
    /// on a retry, is not. What ClickHouse acknowledged, not what it kept: lanes::Consent::Withheld names the rare
    /// duplicate it drops (CodeRabbit #321).
    pub rows_visitor_withheld: AtomicU64,
    /// The writes' outcomes, under one lock.
    outcomes: Mutex<Outcomes>,
}

/// The lane a write is of: each has its own last outcome, so a lead written cannot hide a batch that keeps failing,
/// nor a batch written a lead that does (CodeRabbit #321).
#[derive(Clone, Copy)]
pub enum Lane {
    Money,
    Rest,
}

/// The latest write that worked, the latest that failed, and for each lane since when its writes fail. Each outcome is
/// written down whole under the lock, in the order the writes publish them, and read the same way: a success that
/// paused before it was written down can never pass over a newer outcome (CodeRabbit #321).
#[derive(Default)]
struct Outcomes {
    last_ok_ms: Option<i64>,
    /// What failed, in fixed words (Health::error): /health answers anyone who asks.
    last_error: Option<(i64, String)>,
    /// Since when the lane's writes fail (the first failure after its last success): its last outcome was an error,
    /// and ClickHouse is not taking its rows now. None while its last outcome worked.
    money_failing_since: Option<i64>,
    rest_failing_since: Option<i64>,
}

impl Outcomes {
    fn failing_since(&mut self, lane: Lane) -> &mut Option<i64> {
        match lane {
            Lane::Money => &mut self.money_failing_since,
            Lane::Rest => &mut self.rest_failing_since,
        }
    }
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

    fn outcomes(&self) -> std::sync::MutexGuard<'_, Outcomes> {
        self.outcomes.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// A write of `lane` that worked: that lane's failures end; the other's do not (CodeRabbit #321).
    pub fn ok(&self, lane: Lane, now_ms: i64) {
        let mut o = self.outcomes();
        o.last_ok_ms = Some(now_ms);
        *o.failing_since(lane) = None;
    }

    /// A question to ClickHouse that failed: `what` it was ("money insert", …) and the sink's error, of which /health
    /// keeps only its class (sink::class). The error's own text names ClickHouse's address, the query and, for a
    /// lookup, the event's id: that goes to the log, at the failure, never to /health, which answers anyone who asks
    /// (CodeRabbit #321).
    pub fn error(&self, lane: Lane, now_ms: i64, what: &'static str, error: &str) {
        let class = crate::sink::class(error);
        let mut o = self.outcomes();
        o.last_error = Some((now_ms, format!("{what}: {class}")));
        o.failing_since(lane).get_or_insert(now_ms);
    }

    /// Everything /health shows. `oldest_waiting_ms` is Lanes::oldest_waiting: when the engine took the oldest row it
    /// still holds, in ms since 1970, UTC (null when none); an erasure waits until it is past its start
    /// (CodeRabbit #321). The status is "degraded" while either lane's last write failed, and each lane says since
    /// when (`failing_since_ms`, null while its last write worked).
    pub fn snapshot(&self, buffered: usize, pending: usize, oldest_waiting_ms: Option<i64>) -> Value {
        let refused: serde_json::Map<String, Value> = Refusal::ALL
            .iter()
            .zip(self.refused.iter())
            .map(|(r, n)| (r.as_str().to_string(), json!(get(n))))
            .collect();
        let (last_ok, last_error, money_failing, rest_failing) = {
            let o = self.outcomes();
            (o.last_ok_ms, o.last_error.clone(), o.money_failing_since, o.rest_failing_since)
        };
        json!({
            "status": if money_failing.is_some() || rest_failing.is_some() { "degraded" } else { "ok" },
            "contract_version": bbc_core::contract::CONTRACT_VERSION,
            "requests": get(&self.requests),
            "accepted": get(&self.accepted),
            "duplicates": get(&self.duplicates),
            "ids_full": get(&self.ids_full),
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
                "failing_since_ms": money_failing,
            },
            "rest": {
                "rows_written": get(&self.rest_rows_written),
                "batches_written": get(&self.rest_batches_written),
                "batches_failed": get(&self.rest_batches_failed),
                "rows_refused_full": get(&self.rest_rows_refused_full),
                "rows_refused_stopping": get(&self.rest_rows_refused_stopping),
                "rows_already_written": get(&self.rest_rows_already_written),
                "lookups_failed": get(&self.rest_lookups_failed),
                "buffered": buffered,
                "pending": pending,
                "oldest_waiting_ms": oldest_waiting_ms,
                "failing_since_ms": rest_failing,
            },
            "consent": {
                "cookies_held_back": get(&self.cookies_held_back),
                "withdrawals_not_kept": get(&self.withdrawals_not_kept),
                "cookies_not_kept": get(&self.cookies_not_kept),
                "rows_visitor_withheld": get(&self.rows_visitor_withheld),
            },
            "clickhouse": {
                "last_ok_ms": last_ok,
                "last_error": last_error.map(|(at, what)| json!({"at_ms": at, "error": what})),
            },
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_status_is_the_last_outcome_written_down() {
        // CodeRabbit #321: an outcome is written down whole under one lock; the status is the last one.
        let h = Health::default();
        assert_eq!(h.snapshot(0, 0, None)["status"], "ok");
        h.ok(Lane::Rest, 1);
        h.error(Lane::Rest, 2, "batch insert", "clickhouse unreachable: error sending request");
        assert_eq!(h.snapshot(0, 0, None)["status"], "degraded");
        h.ok(Lane::Rest, 3);
        let s = h.snapshot(0, 0, None);
        assert_eq!(
            (
                s["status"].clone(),
                s["clickhouse"]["last_ok_ms"].clone(),
                s["clickhouse"]["last_error"]["at_ms"].clone()
            ),
            (json!("ok"), json!(3), json!(2))
        );
    }

    #[test]
    fn a_lane_s_failure_stands_whatever_the_other_lane_writes() {
        // CodeRabbit #321: a lead written cleared the one flag, and /health said "ok" while a batch kept failing.
        let h = Health::default();
        h.error(Lane::Rest, 10, "batch insert", "clickhouse 500 Internal Server Error: Code: 53.");
        h.error(Lane::Rest, 40, "batch insert", "clickhouse 500 Internal Server Error: Code: 53.");
        h.ok(Lane::Money, 50);
        let s = h.snapshot(0, 1, None);
        assert_eq!((s["status"].clone(), s["rest"]["failing_since_ms"].clone()), (json!("degraded"), json!(10)));
        assert_eq!(s["money"]["failing_since_ms"], Value::Null);
        // The other way round: a batch written does not hide a lead that failed.
        h.ok(Lane::Rest, 60);
        h.error(Lane::Money, 70, "money insert", "clickhouse unreachable: error sending request");
        h.ok(Lane::Rest, 80);
        let s = h.snapshot(0, 0, None);
        assert_eq!((s["status"].clone(), s["money"]["failing_since_ms"].clone()), (json!("degraded"), json!(70)));
        // Control: each lane's own success ends its failure, and the status is ok again.
        h.ok(Lane::Money, 90);
        let s = h.snapshot(0, 0, None);
        assert_eq!(s["status"], "ok");
        assert_eq!(
            (s["rest"]["failing_since_ms"].clone(), s["money"]["failing_since_ms"].clone()),
            (Value::Null, Value::Null)
        );
    }

    #[test]
    fn health_shows_what_failed_in_fixed_words_never_the_error_s_text() {
        // CodeRabbit #321: a lookup's error names ClickHouse's address and the event's id; /health shows neither.
        let h = Health::default();
        let id = "0193a9b2-7c3e-7d4f-8a1b-000000000001";
        h.error(
            Lane::Money,
            5,
            "money lookup",
            &format!("clickhouse unreachable: error sending request for url (http://ch.internal:8123/?param_id={id})"),
        );
        let shown = h.snapshot(0, 0, None)["clickhouse"]["last_error"].to_string();
        assert!(shown.contains("money lookup: clickhouse unreachable"), "{shown}");
        assert!(!shown.contains(id) && !shown.contains("ch.internal") && !shown.contains("8123"), "{shown}");
    }
}
