//! The two lanes of part 2. "Money" (a lead, or the way to one): one INSERT for the event, at once, its token the
//! event's id, and the client is answered only after it is written. "Rest": a buffer written every 30 s or at
//! 5,000 rows, its token a hash of the batch's ids; a batch that fails is sent again as it was, so it lands once.
//! A write that failed may have landed all the same, its answer lost, and the token holds only while ClickHouse
//! keeps it: the money lane looks an event up before every write, the rest lane a batch before every retry.
//! A batch holds one month's rows, the table's partition, so ClickHouse writes it as one part, whole or not at all
//! (see `cut`).
//!
//! No INSERT starts with the visitor of a withdrawal the engine has heard: a row given with consent waits (in the
//! buffer a batch's time, or longer behind a batch tried again; on a lead's lookup; on a retry), and each INSERT asks
//! again, as it is admitted, whether the consent its rows stand on was withdrawn meanwhile. Those rows go as the
//! session's alone, counted (rows_visitor_withheld) once ClickHouse acknowledges their INSERT (Consent::Withheld says
//! what that count is). The admission and the withdrawals share one gate
//! (Withdrawals::admit): a withdrawal is heard before the rows' last ask, and they lose the visitor, or after the
//! INSERT was admitted, and it is under way. A row whose INSERT is under way, or done, keeps the visitor: it was given
//! with consent (CodeRabbit #321).
//! The withdrawals are remembered for minutes only (withdrawals::KEEP_MS), and ClickHouse can be away for longer.
//! So the rest lane asks every waiting row, the batch's and the buffer's, before each question it puts to
//! ClickHouse: before each part of a batch's lookup (LOOKUP_IDS ids each, however large the batch), and as the
//! INSERT is admitted. Within a try two asks are one answer of ClickHouse apart (sink::ANSWER_SECONDS); between
//! tries, that try's last answer and a batch's time (config::MAX_BATCH_SECONDS keeps that under the time a
//! withdrawal is kept). A withdrawal is on the row long before it is forgotten (CodeRabbit #321).

use std::sync::atomic::{AtomicI64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use bbc_core::Row;
use sha2::{Digest, Sha256};
use tokio::sync::{Mutex as AsyncMutex, Notify, watch};
use tokio::time::Instant;

use crate::config::Config;
use crate::health::{Health, Lane};
use crate::sink::{LOOKUP_IDS, Sink};
use crate::withdrawals::{Granted, Withdrawals};

/// What a row's visitor stands on, from the request to its INSERT.
pub enum Consent {
    /// The row names no visitor: nothing to ask.
    Absent,
    /// The row names the visitor on this consent: each INSERT asks again whether it still stands.
    Stands(Arc<Granted>),
    /// Given with consent, the visitor taken by a withdrawal the engine heard first (while the row waited, or before
    /// its request came): sent as the session's alone. Counted (rows_visitor_withheld) once ClickHouse acknowledges
    /// the INSERT that carried it so; never for a row refused (503) or found written already on a retry, which sends
    /// nothing. The count is of what the engine sent and ClickHouse acknowledged, not of what the table keeps: an
    /// earlier try sent with the visitor that timed out and landed only after the retry's lookup makes ClickHouse take
    /// the retry as a duplicate (the same token) and keep that first copy, visitor and all. Rare, and the answer does
    /// not tell the engine (CodeRabbit #321).
    Withheld,
}

/// The batch being written, its token, and whether a write of it was tried: a try that failed, or that the stop cut
/// short, may have landed with its answer lost, so the next one looks the rows up first (CodeRabbit #321). The
/// token alone is no proof: ClickHouse keeps the last 1,000 blocks of the table, and nothing bounds how many other
/// writes come before the retry.
struct Pending {
    rows: Vec<Row>,
    /// One for each row, in the rows' order.
    consent: Vec<Consent>,
    token: String,
    tried: bool,
}

pub struct Lanes<S: Sink> {
    sink: Arc<S>,
    health: Arc<Health>,
    withdrawals: Arc<Withdrawals>,
    batch_rows: usize,
    batch_bytes: usize,
    buffer_rows: usize,
    batch_every: std::time::Duration,
    buffer: Mutex<Buffer>,
    /// The batch being written: kept until ClickHouse takes it, then the next one is cut.
    pending: AsyncMutex<Option<Pending>>,
    /// Its rows, readable while a write holds the batch (for /health, and the stop's last check; CodeRabbit #321).
    pending_rows: AtomicUsize,
    /// When the engine took the oldest of them (Row::received_ms), NONE_WAITING without a batch: readable as its
    /// count is, for /health's oldest_waiting_ms.
    pending_oldest: AtomicI64,
    full: Notify,
    shutdown_drain: Duration,
    clock: fn() -> i64,
}

/// The rows waiting for the next batch, and whether the engine still takes any: closed once the stop's writer is
/// about to write the last of them, so no row comes in after it has looked (CodeRabbit #321).
#[derive(Default)]
struct Buffer {
    rows: Vec<(Row, Consent)>,
    closed: bool,
}

/// No row waiting: the batch's oldest time when there is no batch.
const NONE_WAITING: i64 = i64::MAX;

/// When the engine took a row; one whose time cannot be read counts as the oldest of all, so an erasure waits for it.
fn taken_at(row: &Row) -> i64 {
    row.received_ms().unwrap_or(i64::MIN)
}

/// The month of a row's part: the table is PARTITION BY toYYYYMM(ts), and ts is "YYYY-MM-DD hh:mm:ss.fff", UTC.
fn month(row: &Row) -> &str {
    row.ts.get(..7).unwrap_or(&row.ts)
}

/// The next batch, out of the buffer: up to `most` rows and `max_bytes` (config::BATCH_BYTES), in their order, all of
/// the first row's month; the other months' rows, and the rows past the bytes, keep their place for the batches after.
/// The month's rows go in their order: once one does not fit, the month's later rows wait behind it, even one small
/// enough to fit, and only a row the batch may still take is serialized to be measured (CodeRabbit #321). The first
/// row always goes, whatever its size, so the buffer moves on. One month is one partition, and ClickHouse writes an
/// INSERT of one partition, under one block (the rows and bytes config.rs bounds), as one part, whole or not at all.
/// So a try whose answer was lost lands whole if it lands, even after the retry's lookup, and the retry, the same
/// rows under the same token, is kept once. Over two months, one
/// part could land after that lookup while the other was found, and the rows left would go again under a token of
/// their own and be written twice (CodeRabbit #321).
fn cut(rows: &mut Vec<(Row, Consent)>, most: usize, max_bytes: usize) -> (Vec<Row>, Vec<Consent>) {
    let first = rows.first().map(|(row, _)| month(row).to_owned()).unwrap_or_default();
    let (mut taken, mut consent) = (Vec::new(), Vec::new());
    let mut kept = Vec::with_capacity(rows.len());
    let (mut bytes, mut full) = (0, false);
    for (row, given) in rows.drain(..) {
        if !full && month(&row) == first {
            let fits = taken.len() < most && {
                let size = serde_json::to_vec(&row).map_or(0, |line| line.len() + 1);
                let fits = taken.is_empty() || bytes + size <= max_bytes;
                bytes += if fits { size } else { 0 };
                fits
            };
            if fits {
                taken.push(row);
                consent.push(given);
                continue;
            }
            full = true;
        }
        kept.push((row, given));
    }
    *rows = kept;
    (taken, consent)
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
            batch_bytes: cfg.batch_bytes,
            buffer_rows: cfg.buffer_rows,
            batch_every: cfg.batch_every,
            buffer: Mutex::new(Buffer::default()),
            pending: AsyncMutex::new(None),
            pending_rows: AtomicUsize::new(0),
            pending_oldest: AtomicI64::new(NONE_WAITING),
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
    /// `consent` is what the row's visitor stands on: the lookup can take seconds, so a withdrawal heard by the time
    /// the INSERT is admitted takes the visitor from the row.
    pub async fn money(&self, mut row: Row, consent: Consent) -> Result<(), String> {
        match self.sink.exists(&row).await {
            Ok(true) => {
                self.health.money_already_written.fetch_add(1, Ordering::Relaxed);
                self.health.ok(Lane::Money, (self.clock)());
                return Ok(());
            }
            Ok(false) => {}
            Err(e) => {
                self.health.money_lookups_failed.fetch_add(1, Ordering::Relaxed);
                self.health.money_failed.fetch_add(1, Ordering::Relaxed);
                self.health.error(Lane::Money, (self.clock)(), "money lookup", &e);
                tracing::error!(event_id = %row.event_id, event = row.event, error = %e,
                    "money event not written: the lookup for an earlier write failed");
                return Err(e);
            }
        }
        // Admitted: asked a last time under the withdrawals' gate, which no withdrawal crosses meanwhile, and the gate
        // dropped before the INSERT goes, so a withdrawal never waits for ClickHouse (CodeRabbit #321).
        let withheld = {
            let _admitted = self.withdrawals.admit();
            match &consent {
                Consent::Stands(granted) => self.withdrawn(&mut row, granted),
                Consent::Withheld => true,
                Consent::Absent => false,
            }
        };
        let token = row.event_id.clone();
        match self.sink.insert(std::slice::from_ref(&row), &token).await {
            Ok(()) => {
                self.health.money_written.fetch_add(1, Ordering::Relaxed);
                if withheld {
                    // Written as the session's alone: counted now that it is (CodeRabbit #321).
                    self.health.rows_visitor_withheld.fetch_add(1, Ordering::Relaxed);
                }
                self.health.ok(Lane::Money, (self.clock)());
                Ok(())
            }
            Err(e) => {
                self.health.money_failed.fetch_add(1, Ordering::Relaxed);
                self.health.error(Lane::Money, (self.clock)(), "money insert", &e);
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
        self.ask(batch.rows.iter_mut().zip(&mut batch.consent));
        let mut buffer = self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        self.ask(buffer.rows.iter_mut().map(|(row, consent)| (row, consent)));
    }

    /// Asks every one of these waiting rows whether its consent still stands, and takes the visitor from those whose
    /// does not: withheld from then on, and not asked again. Counted once written (flush), not here: an ask takes
    /// the visitor from a copy, and the retry may find the row written already (CodeRabbit #321).
    fn ask<'r>(&self, waiting: impl Iterator<Item = (&'r mut Row, &'r mut Consent)>) {
        for (row, consent) in waiting {
            let withdrawn = match consent {
                Consent::Stands(granted) => self.withdrawn(row, granted),
                Consent::Absent | Consent::Withheld => false,
            };
            if withdrawn {
                *consent = Consent::Withheld;
            }
        }
    }

    /// A row for the next batch, with what its visitor stands on. False when the buffer is full, or the engine is
    /// stopping: the row is not taken, it is counted, and the page sends it again (503).
    pub fn rest(&self, row: Row, consent: Consent) -> bool {
        let mut buffer = self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        if buffer.closed {
            self.health.rest_rows_refused_stopping.fetch_add(1, Ordering::Relaxed);
            return false;
        }
        if buffer.rows.len() >= self.buffer_rows {
            self.health.rest_rows_refused_full.fetch_add(1, Ordering::Relaxed);
            return false;
        }
        buffer.rows.push((row, consent));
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

    /// When the engine took the oldest row it still holds for this lane, in the buffer or in the batch waiting, even
    /// while a write holds it (ms since 1970, UTC; None when it holds none). A visitor's erasure waits until this is
    /// past its own start: a row taken before it and written after its DELETE would bring the visitor back
    /// (clickhouse/README.md, 6.2; CodeRabbit #321). Read under the buffer's lock, as counts is: a batch cut meanwhile
    /// is in one place or the other, never in neither.
    pub fn oldest_waiting(&self) -> Option<i64> {
        let buffer = self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        let oldest = buffer.rows.iter().map(|(row, _)| taken_at(row)).min().unwrap_or(NONE_WAITING);
        Some(oldest.min(self.pending_oldest.load(Ordering::Relaxed))).filter(|at| *at != NONE_WAITING)
    }

    /// The rows of the batch waiting when a write of it was tried and never confirmed: they may be in the table.
    /// None while a write holds the batch.
    fn unconfirmed(&self) -> Option<usize> {
        let pending = self.pending.try_lock().ok()?;
        Some(pending.as_ref().filter(|batch| batch.tried).map_or(0, |batch| batch.rows.len()))
    }

    /// Writes the batch waiting, or cuts the next one and writes it. Ok(rows written); Err when ClickHouse did not
    /// take it, which stays waiting for the next try with the same rows and token (a row's visitor alone can go by
    /// then, withdrawn meanwhile). A batch tried before is looked up first: one row of it in the table, by its own
    /// copy (Sink::existing), is all of it there (it is one part), and nothing goes; none, it goes again as it was. A
    /// lookup that fails leaves the batch waiting, unsent. Safe to cut at any await (the stop's deadline does): the
    /// batch stays waiting, marked as tried.
    ///
    /// A batch ClickHouse keeps refusing holds the lane, and the rows behind it, by design: its rows are never
    /// dropped. What refuses every batch alike (the table and the contract out of step) would take every row dropped,
    /// and a row the checks built that the table refuses is a defect of the checks. The buffer bounds the rows held,
    /// not the wait: past ENGINE_BUFFER_ROWS new rows are refused (503), and a page must send them again (a rule for
    /// the bbc-track SDK: no page sends to /e yet). /health says since when the lane fails, whatever the money lane
    /// writes (Lane::Rest; README, the rest lane; CodeRabbit #321).
    pub async fn flush(&self) -> Result<usize, String> {
        self.flush_by(None).await
    }

    /// As flush, and no INSERT starts at or past `deadline` (the stop's): the lookup before it can end there, and an
    /// INSERT started then would still be on its way when the process goes (CodeRabbit #321). The batch then stays
    /// waiting, as after a lookup that failed.
    pub async fn flush_by(&self, deadline: Option<Instant>) -> Result<usize, String> {
        let mut pending = self.pending.lock().await;
        if pending.is_none() {
            let mut buffer = self.buffer.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
            if buffer.rows.is_empty() {
                return Ok(0);
            }
            let (rows, consent) = cut(&mut buffer.rows, self.batch_rows, self.batch_bytes);
            let token = token(&rows);
            self.pending_rows.store(rows.len(), Ordering::Relaxed);
            self.pending_oldest.store(rows.iter().map(taken_at).min().unwrap_or(NONE_WAITING), Ordering::Relaxed);
            *pending = Some(Pending { rows, consent, token, tried: false });
        }
        let batch = pending.as_mut().expect("a batch is waiting");
        // Every waiting row, the batch's and the buffer's (which waits behind it), is asked before each question to
        // ClickHouse: a lookup or an INSERT that fails ends this try, and the engine forgets a withdrawal within
        // minutes, so a row asked only after them could outwait the withdrawal while ClickHouse is away and be
        // written with its visitor. The token is the ids', so it stays.
        if batch.tried {
            // One row of the batch in the table is all of it there: a batch is one part (cut), and ClickHouse writes
            // a part whole. A row counts by its own copy, its id with the ts and lag_ms it came with (Sink::existing):
            // only a try of this batch writes that. A copy of the same event that an earlier request brought (the page
            // sent it again a day on, after Seen had forgotten the id) came at another time and is not found: taken
            // for the batch, it kept the batch's other rows from ever going (CodeRabbit #321). Nor must every row be
            // found: the try may land during the lookup, as below. The table is asked part by part, every waiting row
            // asked before each, the first too (a batch of 50,000 is 50 lookups, minutes of them with a slow
            // ClickHouse, and a withdrawal heard during the first must reach the rows before it is forgotten). The try
            // may land between two parts: the first find nothing and a later one its rows. The batch is all there
            // still, and nothing goes again; taking only the rows found and sending the rest under a token of their
            // own wrote those twice (CodeRabbit #321). A part that finds rows ends the lookup. None found, the batch
            // goes again as it was: the same rows under the same token, so a try that lands later still is kept once.
            let mut landed = false;
            for start in (0..batch.rows.len()).step_by(LOOKUP_IDS) {
                self.ask_waiting(batch);
                let end = (start + LOOKUP_IDS).min(batch.rows.len());
                match self.sink.existing(&batch.rows[start..end]).await {
                    Ok(found) if !found.is_empty() => {
                        landed = true;
                        break;
                    }
                    Ok(_) => {}
                    Err(e) => {
                        self.health.rest_lookups_failed.fetch_add(1, Ordering::Relaxed);
                        self.health.error(Lane::Rest, (self.clock)(), "batch lookup", &e);
                        tracing::error!(rows = batch.rows.len(), error = %e, "batch lookup failed, kept for the next try");
                        return Err(e);
                    }
                }
            }
            if landed {
                let rows = batch.rows.len();
                self.health.rest_rows_already_written.fetch_add(rows as u64, Ordering::Relaxed);
                tracing::warn!(rows, "a batch tried before was in the table already");
                self.health.ok(Lane::Rest, (self.clock)());
                self.pending_rows.store(0, Ordering::Relaxed);
                self.pending_oldest.store(NONE_WAITING, Ordering::Relaxed);
                *pending = None;
                return Ok(0);
            }
        }
        if deadline.is_some_and(|d| Instant::now() >= d) {
            return Err("the stop's deadline came before the INSERT".into());
        }
        // Admitted: every waiting row asked a last time under the withdrawals' gate, which no withdrawal crosses
        // meanwhile; the gate is dropped before the INSERT goes, so a withdrawal never waits for ClickHouse. The
        // buffer's rows too: they next wait for this INSERT's answer and a batch's time, not for the lookup's last
        // part on top (CodeRabbit #321).
        {
            let _admitted = self.withdrawals.admit();
            self.ask_waiting(batch);
        }
        // Marked before the INSERT goes: a try cut while it waits is looked up before the next one.
        batch.tried = true;
        let written = self.sink.insert(&batch.rows, &batch.token).await;
        match written {
            Ok(()) => {
                let n = batch.rows.len();
                // The rows written as the session's alone, counted now that they are (CodeRabbit #321).
                let withheld = batch.consent.iter().filter(|c| matches!(c, Consent::Withheld)).count();
                self.health.rows_visitor_withheld.fetch_add(withheld as u64, Ordering::Relaxed);
                self.health.rest_rows_written.fetch_add(n as u64, Ordering::Relaxed);
                self.health.rest_batches_written.fetch_add(1, Ordering::Relaxed);
                self.health.ok(Lane::Rest, (self.clock)());
                self.pending_rows.store(0, Ordering::Relaxed);
                self.pending_oldest.store(NONE_WAITING, Ordering::Relaxed);
                *pending = None;
                Ok(n)
            }
            Err(e) => {
                self.health.rest_batches_failed.fetch_add(1, Ordering::Relaxed);
                self.health.error(Lane::Rest, (self.clock)(), "batch insert", &e);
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
    /// are left unwritten: they go with the process, and main exits with an error that says how many, and how many
    /// of them were in a batch tried before, which may have landed.
    pub async fn run(self: Arc<Self>, mut stop: watch::Receiver<Option<Instant>>) -> Result<(), String> {
        let mut tick = tokio::time::interval(self.batch_every);
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        let deadline = loop {
            let round = async {
                tokio::select! {
                    _ = tick.tick() => {}
                    _ = self.full.notified() => {}
                }
                // A full buffer is written batch after batch, also after a batch found in the table already (Ok(0)):
                // its round may have been the full buffer's one call. A failure waits for the next tick (CodeRabbit
                // #321).
                while self.flush().await.is_ok() && self.buffered() >= self.batch_rows {}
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
                // The rows of a batch tried before may have landed, its answer lost: not confirmed, rather than lost.
                // The buffer's were never sent (CodeRabbit #321).
                let unconfirmed = self.unconfirmed().unwrap_or(pending);
                let (left, lost) = (buffered + pending, (buffered + pending).saturating_sub(unconfirmed));
                tracing::error!(left, lost, unconfirmed, error = %error, "rows not written at shutdown");
                return Err(format!(
                    "{left} rows not confirmed written at shutdown: {lost} never sent, {unconfirmed} in a batch tried \
                     before, which may have landed: {error}"
                ));
            }
            error = match tokio::time::timeout_at(deadline, self.flush_by(Some(deadline))).await {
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
