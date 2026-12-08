//! The two lanes of part 2. "Money" (a lead, or the way to one): one INSERT for the event, at once, its token the
//! event's id, and the client is answered only after it is written. "Rest": a buffer written every 30 s or at
//! 5,000 rows, its token a hash of the batch's ids; a batch that fails is sent again as it was, so it lands once.
//! The token is trusted only while ClickHouse holds it: past that, both lanes look their rows up first.

use std::sync::{Arc, Mutex};

use bbc_core::Row;
use sha2::{Digest, Sha256};
use tokio::sync::{Mutex as AsyncMutex, Notify, watch};

use crate::config::Config;
use crate::health::Health;
use crate::sink::Sink;

/// How long a failing batch is sent again on its token alone. ClickHouse keeps the last 1,000 tokens of the table;
/// while a batch waits, the rest lane writes nothing else, and the money lane's few rows a minute cannot use up
/// 1,000 in 10 minutes. After that, the batch's rows are looked up before it is sent again (CodeRabbit #321).
pub const LOOK_UP_AFTER: std::time::Duration = std::time::Duration::from_secs(600);

/// The batch being written, its token, and since when it has been tried.
struct Pending {
    rows: Vec<Row>,
    token: String,
    since: tokio::time::Instant,
}

pub struct Lanes<S: Sink> {
    sink: Arc<S>,
    health: Arc<Health>,
    batch_rows: usize,
    buffer_rows: usize,
    batch_every: std::time::Duration,
    buffer: Mutex<Vec<Row>>,
    /// The batch being written: kept until ClickHouse takes it, then the next one is cut.
    pending: AsyncMutex<Option<Pending>>,
    full: Notify,
    shutdown_drain: std::time::Duration,
    clock: fn() -> i64,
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
    pub fn new(sink: Arc<S>, health: Arc<Health>, cfg: &Config, clock: fn() -> i64) -> Lanes<S> {
        Lanes {
            sink,
            health,
            batch_rows: cfg.batch_rows,
            buffer_rows: cfg.buffer_rows,
            batch_every: cfg.batch_every,
            buffer: Mutex::new(Vec::new()),
            pending: AsyncMutex::new(None),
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
    pub async fn money(&self, row: Row) -> Result<(), String> {
        match self.sink.exists(&row).await {
            Ok(true) => {
                self.health.money_already_written.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                self.health.ok((self.clock)());
                return Ok(());
            }
            Ok(false) => {}
            Err(e) => {
                self.health.money_lookups_failed.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                self.health.money_failed.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                self.health.error((self.clock)(), e.clone());
                tracing::error!(event_id = %row.event_id, event = row.event, error = %e,
                    "money event not written: the lookup for an earlier write failed");
                return Err(e);
            }
        }
        let token = row.event_id.clone();
        match self.sink.insert(std::slice::from_ref(&row), &token).await {
            Ok(()) => {
                self.health.money_written.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                self.health.ok((self.clock)());
                Ok(())
            }
            Err(e) => {
                self.health.money_failed.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                self.health.error((self.clock)(), e.clone());
                tracing::error!(event_id = %row.event_id, event = row.event, error = %e, "money event not written");
                Err(e)
            }
        }
    }

    /// A row for the next batch. False when the buffer is full: the row is dropped and counted.
    pub fn rest(&self, row: Row) -> bool {
        let mut buffer = self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        if buffer.len() >= self.buffer_rows {
            self.health.rest_rows_dropped.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
            return false;
        }
        buffer.push(row);
        if buffer.len() >= self.batch_rows {
            self.full.notify_one();
        }
        true
    }

    pub fn buffered(&self) -> usize {
        self.buffer.lock().map(|b| b.len()).unwrap_or(0)
    }

    pub fn pending(&self) -> usize {
        self.pending.try_lock().map(|p| p.as_ref().map_or(0, |p| p.rows.len())).unwrap_or(0)
    }

    /// Writes the batch waiting, or cuts the next one and writes it. Ok(rows written); Err when ClickHouse did not
    /// take it, which stays waiting for the next try with the same rows and token. A batch still waiting after
    /// LOOK_UP_AFTER is looked up first: the rows the table holds are taken out of it, and the rest goes with a token
    /// of its own. A lookup that fails leaves the batch waiting, unsent.
    pub async fn flush(&self) -> Result<usize, String> {
        let mut pending = self.pending.lock().await;
        if pending.is_none() {
            let mut buffer = self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
            if buffer.is_empty() {
                return Ok(0);
            }
            let cut = buffer.len().min(self.batch_rows);
            let rows: Vec<Row> = buffer.drain(..cut).collect();
            let token = token(&rows);
            *pending = Some(Pending { rows, token, since: tokio::time::Instant::now() });
        }
        let batch = pending.as_mut().expect("a batch is waiting");
        if batch.since.elapsed() >= LOOK_UP_AFTER {
            match self.sink.existing(&batch.rows).await {
                Ok(held) => {
                    let before = batch.rows.len();
                    batch
                        .rows
                        .retain(|r| !uuid::Uuid::parse_str(&r.event_id).is_ok_and(|u| held.contains(&u.as_u128())));
                    let found = before - batch.rows.len();
                    if found > 0 {
                        self.health
                            .rest_rows_already_written
                            .fetch_add(found as u64, std::sync::atomic::Ordering::Relaxed);
                        tracing::warn!(found, left = batch.rows.len(), "a batch's rows were in the table already");
                    }
                    if batch.rows.is_empty() {
                        self.health.ok((self.clock)());
                        *pending = None;
                        return Ok(0);
                    }
                    if found > 0 {
                        // What is left was never written: a batch of its own, trusted on its token again.
                        batch.token = token(&batch.rows);
                        batch.since = tokio::time::Instant::now();
                    }
                }
                Err(e) => {
                    self.health.rest_lookups_failed.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                    self.health.error((self.clock)(), e.clone());
                    tracing::error!(rows = batch.rows.len(), error = %e, "batch lookup failed, kept for the next try");
                    return Err(e);
                }
            }
        }
        let (rows, t) = (&batch.rows, &batch.token);
        match self.sink.insert(rows, t).await {
            Ok(()) => {
                let n = rows.len();
                self.health.rest_rows_written.fetch_add(n as u64, std::sync::atomic::Ordering::Relaxed);
                self.health.rest_batches_written.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                self.health.ok((self.clock)());
                *pending = None;
                Ok(n)
            }
            Err(e) => {
                self.health.rest_batches_failed.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                self.health.error((self.clock)(), e.clone());
                tracing::error!(rows = rows.len(), token = %t, error = %e, "batch not written, kept for the next try");
                Err(e)
            }
        }
    }

    /// The writer: a batch every `batch_every`, or sooner when the buffer holds a batch's worth. On shutdown, what
    /// is buffered is written before the engine stops, tried again for `shutdown_drain` (CodeRabbit #321). Err when
    /// rows are left unwritten then: they are lost with the process, and main exits with an error that says so.
    pub async fn run(self: Arc<Self>, mut shutdown: watch::Receiver<bool>) -> Result<(), String> {
        let mut tick = tokio::time::interval(self.batch_every);
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            tokio::select! {
                _ = tick.tick() => {}
                _ = self.full.notified() => {}
                _ = shutdown.changed() => break,
            }
            // A full buffer is written batch after batch; a failure waits for the next tick.
            while self.flush().await.is_ok_and(|n| n > 0) && self.buffered() >= self.batch_rows {}
        }
        let give_up = tokio::time::Instant::now() + self.shutdown_drain;
        while self.buffered() > 0 || self.pending() > 0 {
            if let Err(e) = self.flush().await {
                if tokio::time::Instant::now() >= give_up {
                    let left = self.buffered() + self.pending();
                    tracing::error!(left, error = %e, "rows not written at shutdown: lost");
                    return Err(format!("{left} rows not written at shutdown: {e}"));
                }
                tokio::time::sleep(std::time::Duration::from_millis(250)).await;
            }
        }
        Ok(())
    }
}
