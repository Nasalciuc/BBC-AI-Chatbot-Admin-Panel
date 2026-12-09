//! The two lanes of part 2. "Money" (a lead, or the way to one): one INSERT for the event, at once, its token the
//! event's id, and the client is answered only after it is written. "Rest": a buffer written every 30 s or at
//! 5,000 rows, its token a hash of the batch's ids; a batch that fails is sent again as it was, so it lands once.
//! A write that failed may have landed all the same, its answer lost, and the token holds only while ClickHouse
//! keeps it: the money lane looks an event up before every write, the rest lane a batch before every retry.
//!
//! No INSERT starts with the visitor of a withdrawal the engine has heard: a row given with consent waits (in the
//! buffer up to a batch's time, on a lead's lookup, on a retry), and each INSERT asks again, as it starts, whether
//! the consent its rows stand on was withdrawn meanwhile. Those rows go as the session's alone. A row whose INSERT
//! is under way, or done, keeps the visitor: it was given with consent (CodeRabbit #321).
//! The withdrawals are remembered for minutes only (withdrawals::KEEP_MS), and ClickHouse can be away for longer.
//! So the rest lane asks every waiting row, the batch's and the buffer's, before each question it puts to
//! ClickHouse: before each part of a batch's lookup (LOOKUP_IDS ids each, however large the batch), and the batch's
//! rows once more as the INSERT starts. Within a try two asks are one answer of ClickHouse apart (15 s at most,
//! sink.rs); between tries, the INSERT and a batch's time (config::MAX_BATCH_SECONDS keeps that under the time a
//! withdrawal is kept). A withdrawal is on the row long before it is forgotten (CodeRabbit #321).

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use bbc_core::Row;
use sha2::{Digest, Sha256};
use tokio::sync::{Mutex as AsyncMutex, Notify, watch};
use tokio::time::Instant;

use crate::config::Config;
use crate::health::Health;
use crate::sink::{LOOKUP_IDS, Sink};
use crate::withdrawals::{Granted, Withdrawals};

/// What a row's visitor stands on; None for a row that names none.
type Standing = Option<Arc<Granted>>;

/// The batch being written, its token, and whether a write of it was tried: a try that failed, or that the stop cut
/// short, may have landed with its answer lost, so the next one looks the rows up first (CodeRabbit #321). The
/// token alone is no proof: ClickHouse keeps the last 1,000 blocks of the table, and nothing bounds how many other
/// writes come before the retry.
struct Pending {
    rows: Vec<Row>,
    /// One for each row, in the rows' order.
    standing: Vec<Standing>,
    token: String,
    tried: bool,
}

pub struct Lanes<S: Sink> {
    sink: Arc<S>,
    health: Arc<Health>,
    withdrawals: Arc<Withdrawals>,
    batch_rows: usize,
    buffer_rows: usize,
    batch_every: std::time::Duration,
    buffer: Mutex<Buffer>,
    /// The batch being written: kept until ClickHouse takes it, then the next one is cut.
    pending: AsyncMutex<Option<Pending>>,
    /// Its rows, readable while a write holds the batch (for /health, and the stop's last check; CodeRabbit #321).
    pending_rows: AtomicUsize,
    full: Notify,
    shutdown_drain: Duration,
    clock: fn() -> i64,
}

/// The rows waiting for the next batch, and whether the engine still takes any: closed once the stop's writer is
/// about to write the last of them, so no row comes in after it has looked (CodeRabbit #321).
#[derive(Default)]
struct Buffer {
    rows: Vec<(Row, Standing)>,
    closed: bool,
}

/// The batch's token: the same rows always give the same one.
pub fn token(rows: &[Row]) -> String {
    let mut hash = Sha256::new();
    for row in rows {
        hash.update(row.event_id.as_bytes());
        hash.update(b"\n");
    }
    hash.finalize().iter().take(16).map(|b| format!("{b:02x}")).collect()
}

impl<S: Sink> Lanes<S> {
    pub fn new(
        sink: Arc<S>,
        health: Arc<Health>,
        withdrawals: Arc<Withdrawals>,
        cfg: &Config,
        clock: fn() -> i64,
    ) -> Lanes<S> {
        Lanes {
            sink,
            health,
            withdrawals,
            batch_rows: cfg.batch_rows,
            buffer_rows: cfg.buffer_rows,
            batch_every: cfg.batch_every,
            buffer: Mutex::new(Buffer::default()),
            pending: AsyncMutex::new(None),
            pending_rows: AtomicUsize::new(0),
            full: Notify::new(),
            shutdown_drain: cfg.shutdown_drain,
            clock,
        }
    }

    /// A money event, written now and alone. Err when ClickHouse did not take it: the client sends it again.
    ///
    /// First the table is asked whether it holds the event already: a write ClickHouse took whose answer was lost
    /// comes back as a retry, maybe hours later or in the next month's partition, where the token no longer covers
    /// it (Sink::exists, CodeRabbit #321). A failed lookup writes nothing: without it the token is no guarantee, so
    /// the page sends the event again.
    ///
    /// `standing` is what the row's visitor stands on: the lookup can take seconds, so a withdrawal heard by the
    /// time the INSERT starts takes the visitor from the row.
    pub async fn money(&self, mut row: Row, standing: Option<&Granted>) -> Result<(), String> {
        match self.sink.exists(&row).await {
            Ok(true) => {
                self.health.money_already_written.fetch_add(1, Ordering::Relaxed);
                self.health.ok((self.clock)());
                return Ok(());
            }
            Ok(false) => {}
            Err(e) => {
                self.health.money_lookups_failed.fetch_add(1, Ordering::Relaxed);
                self.health.money_failed.fetch_add(1, Ordering::Relaxed);
                self.health.error((self.clock)(), e.clone());
                tracing::error!(event_id = %row.event_id, event = row.event, error = %e,
                    "money event not written: the lookup for an earlier write failed");
                return Err(e);
            }
        }
        if standing.is_some_and(|granted| self.withdrawn(&mut row, granted)) {
            self.health.rows_visitor_withheld.fetch_add(1, Ordering::Relaxed);
        }
        let token = row.event_id.clone();
        match self.sink.insert(std::slice::from_ref(&row), &token).await {
            Ok(()) => {
                self.health.money_written.fetch_add(1, Ordering::Relaxed);
                self.health.ok((self.clock)());
                Ok(())
            }
            Err(e) => {
                self.health.money_failed.fetch_add(1, Ordering::Relaxed);
                self.health.error((self.clock)(), e.clone());
                tracing::error!(event_id = %row.event_id, event = row.event, error = %e, "money event not written");
                Err(e)
            }
        }
    }

    /// True when the consent the row stands on was withdrawn and the row named the visitor: it no longer does.
    fn withdrawn(&self, row: &mut Row, granted: &Granted) -> bool {
        let withdrawn = row.has_visitor() && self.withdrawals.since(granted, (self.clock)());
        if withdrawn {
            row.forget_visitor();
        }
        withdrawn
    }

    /// Asks every waiting row, the batch's and the buffer's, whether its consent still stands: before each question
    /// to ClickHouse, so no row waits on ClickHouse from one ask to the next for longer than one answer.
    fn ask_waiting(&self, batch: &mut Pending) {
        self.ask(batch.rows.iter_mut().zip(&mut batch.standing));
        let mut buffer = self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        self.ask(buffer.rows.iter_mut().map(|(row, standing)| (row, standing)));
    }

    /// Asks every one of these waiting rows whether its consent still stands, and takes the visitor from those whose
    /// does not: counted, and not asked again.
    fn ask<'r>(&self, waiting: impl Iterator<Item = (&'r mut Row, &'r mut Standing)>) {
        let mut withheld = 0;
        for (row, standing) in waiting {
            if standing.as_deref().is_some_and(|granted| self.withdrawn(row, granted)) {
                *standing = None;
                withheld += 1;
            }
        }
        if withheld > 0 {
            self.health.rows_visitor_withheld.fetch_add(withheld, Ordering::Relaxed);
        }
    }

    /// A row for the next batch, with what its visitor stands on. False when the buffer is full, or the engine is
    /// stopping: the row is not taken, it is counted, and the page sends it again (503).
    pub fn rest(&self, row: Row, standing: Standing) -> bool {
        let mut buffer = self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        if buffer.closed {
            self.health.rest_rows_refused_stopping.fetch_add(1, Ordering::Relaxed);
            return false;
        }
        if buffer.rows.len() >= self.buffer_rows {
            self.health.rest_rows_refused_full.fetch_add(1, Ordering::Relaxed);
            return false;
        }
        buffer.rows.push((row, standing));
        if buffer.rows.len() >= self.batch_rows {
            self.full.notify_one();
        }
        true
    }

    /// No row is taken from now on (main, at the stop, before the writer's last rounds): what the buffer holds is all
    /// the writer has to write.
    pub fn close(&self) {
        self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner()).closed = true;
    }

    pub fn buffered(&self) -> usize {
        self.buffer.lock().map(|b| b.rows.len()).unwrap_or(0)
    }

    pub fn pending(&self) -> usize {
        self.pending_rows.load(Ordering::Relaxed)
    }

    /// (buffered, pending), read together under the buffer's lock: a batch is cut from the buffer, and its rows
    /// counted as pending, under that same lock, so no row is seen in both or in neither (CodeRabbit #321). A write
    /// holds the batch, not the buffer: this answers while ClickHouse has not.
    pub fn counts(&self) -> (usize, usize) {
        let buffer = self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        (buffer.rows.len(), self.pending_rows.load(Ordering::Relaxed))
    }

    /// Writes the batch waiting, or cuts the next one and writes it. Ok(rows written); Err when ClickHouse did not
    /// take it, which stays waiting for the next try with the same rows and token (a row's visitor alone can go by
    /// then, withdrawn meanwhile). A batch tried before is looked up
    /// first: the rows the table holds are taken out of it, and the rest goes with a token of its own. A lookup that
    /// fails leaves the batch waiting, unsent. Safe to cut at any await (the stop's deadline does): the batch stays
    /// waiting, marked as tried.
    pub async fn flush(&self) -> Result<usize, String> {
        let mut pending = self.pending.lock().await;
        if pending.is_none() {
            let mut buffer = self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
            if buffer.rows.is_empty() {
                return Ok(0);
            }
            let cut = buffer.rows.len().min(self.batch_rows);
            let (rows, standing): (Vec<Row>, Vec<Standing>) = buffer.rows.drain(..cut).unzip();
            let token = token(&rows);
            self.pending_rows.store(rows.len(), Ordering::Relaxed);
            *pending = Some(Pending { rows, standing, token, tried: false });
        }
        let batch = pending.as_mut().expect("a batch is waiting");
        // Every waiting row is asked now, before ClickHouse is asked anything: the batch's rows, as their INSERT is
        // about to start (first try or not), and the buffer's, which wait behind it. A lookup or an INSERT that
        // fails ends this try, and the engine forgets a withdrawal within minutes: asked after them, a row could
        // outwait the withdrawal while ClickHouse is away and be written with its visitor. The token is the ids', so
        // it stays.
        self.ask_waiting(batch);
        if batch.tried {
            // Part by part, every waiting row asked before each: a batch of 50,000 is 50 lookups, minutes of them
            // with a slow ClickHouse, and a withdrawal heard during the first must reach the rows before it is
            // forgotten (CodeRabbit #321).
            let mut looked: Result<std::collections::HashSet<u128>, String> = Ok(Default::default());
            for start in (0..batch.rows.len()).step_by(LOOKUP_IDS) {
                if start > 0 {
                    self.ask_waiting(batch);
                }
                let end = (start + LOOKUP_IDS).min(batch.rows.len());
                match self.sink.existing(&batch.rows[start..end]).await {
                    Ok(part) => {
                        if let Ok(held) = looked.as_mut() {
                            held.extend(part);
                        }
                    }
                    Err(e) => {
                        looked = Err(e);
                        break;
                    }
                }
            }
            match looked {
                Ok(held) => {
                    let before = batch.rows.len();
                    let left: Vec<bool> = batch
                        .rows
                        .iter()
                        .map(|r| !uuid::Uuid::parse_str(&r.event_id).is_ok_and(|u| held.contains(&u.as_u128())))
                        .collect();
                    // The rows and what they stand on, together: one for each row, before and after.
                    let mut keep = left.iter();
                    batch.rows.retain(|_| keep.next().is_some_and(|k| *k));
                    let mut keep = left.iter();
                    batch.standing.retain(|_| keep.next().is_some_and(|k| *k));
                    let found = before - batch.rows.len();
                    if found > 0 {
                        self.health.rest_rows_already_written.fetch_add(found as u64, Ordering::Relaxed);
                        tracing::warn!(found, left = batch.rows.len(), "a batch's rows were in the table already");
                    }
                    self.pending_rows.store(batch.rows.len(), Ordering::Relaxed);
                    if batch.rows.is_empty() {
                        self.health.ok((self.clock)());
                        *pending = None;
                        return Ok(0);
                    }
                    if found > 0 {
                        // What is left was never written: a batch of its own, with a token of its own.
                        batch.token = token(&batch.rows);
                    }
                }
                Err(e) => {
                    self.health.rest_lookups_failed.fetch_add(1, Ordering::Relaxed);
                    self.health.error((self.clock)(), e.clone());
                    tracing::error!(rows = batch.rows.len(), error = %e, "batch lookup failed, kept for the next try");
                    return Err(e);
                }
            }
        }
        // The lookup's last part took its time: the batch's rows once more, as the INSERT starts.
        self.ask(batch.rows.iter_mut().zip(&mut batch.standing));
        // Marked before the INSERT goes: a try cut while it waits is looked up before the next one.
        batch.tried = true;
        let written = self.sink.insert(&batch.rows, &batch.token).await;
        match written {
            Ok(()) => {
                let n = batch.rows.len();
                self.health.rest_rows_written.fetch_add(n as u64, Ordering::Relaxed);
                self.health.rest_batches_written.fetch_add(1, Ordering::Relaxed);
                self.health.ok((self.clock)());
                self.pending_rows.store(0, Ordering::Relaxed);
                *pending = None;
                Ok(n)
            }
            Err(e) => {
                self.health.rest_batches_failed.fetch_add(1, Ordering::Relaxed);
                self.health.error((self.clock)(), e.clone());
                tracing::error!(rows = batch.rows.len(), token = %batch.token, error = %e,
                    "batch not written, kept for the next try");
                Err(e)
            }
        }
    }

    /// The writer: a batch every `batch_every`, or sooner when the buffer holds a batch's worth, until main sends
    /// the stop's deadline (the signal's time plus ENGINE_SHUTDOWN_SECONDS, after the server has answered what it
    /// had in flight). Then what is buffered is written, tried again until the deadline and never past it: a try
    /// still running then is cut, as is a round still running when the stop comes (CodeRabbit #321). Err when rows
    /// are left unwritten: they are lost with the process, and main exits with an error that says so.
    pub async fn run(self: Arc<Self>, mut stop: watch::Receiver<Option<Instant>>) -> Result<(), String> {
        let mut tick = tokio::time::interval(self.batch_every);
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        let deadline = loop {
            let round = async {
                tokio::select! {
                    _ = tick.tick() => {}
                    _ = self.full.notified() => {}
                }
                // A full buffer is written batch after batch; a failure waits for the next tick.
                while self.flush().await.is_ok_and(|n| n > 0) && self.buffered() >= self.batch_rows {}
            };
            // The stop first: once it is there, no new round starts.
            tokio::select! {
                biased;
                deadline = stopped(&mut stop, self.shutdown_drain) => break deadline,
                () = round => {}
            }
        };
        let mut error = "the deadline had passed before the first try".to_string();
        loop {
            let (buffered, pending) = self.counts();
            if buffered == 0 && pending == 0 {
                return Ok(());
            }
            // No try starts at or past the deadline: one cut there would leave rows half sent (CodeRabbit #321).
            if Instant::now() >= deadline {
                let left = buffered + pending;
                tracing::error!(left, error = %error, "rows not written at shutdown: lost");
                return Err(format!("{left} rows not written at shutdown: {error}"));
            }
            error = match tokio::time::timeout_at(deadline, self.flush()).await {
                Ok(Ok(_)) => continue,
                Ok(Err(e)) => e,
                Err(_) => "a write still unanswered at the deadline, cut".to_string(),
            };
            tokio::time::sleep_until(deadline.min(Instant::now() + Duration::from_millis(250))).await;
        }
    }
}

/// The stop's deadline, once main sends it; `drain` from now when main is gone without one.
async fn stopped(stop: &mut watch::Receiver<Option<Instant>>, drain: Duration) -> Instant {
    loop {
        if let Some(deadline) = *stop.borrow_and_update() {
            return deadline;
        }
        if stop.changed().await.is_err() {
            return Instant::now() + drain;
        }
    }
}
