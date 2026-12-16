//! The consent withdrawals the engine answered in the last minutes, by visitor and by session. A batch with consent
//! granted can still be waiting on its write (a lead's INSERT) when the page withdraws: the withdrawal's answer
//! clears the cookie first, and the lead's answer, last to arrive, would set it again. It reads this first and does
//! not; a batch from before a withdrawal heard here counts as one from before the browser's latest withdrawal cookie
//! (CodeRabbit #321).
//! A withdrawal and an INSERT are ordered by one gate: the INSERT is admitted once its rows are asked a last time,
//! under the gate, and a withdrawal is heard (noted) only when no INSERT is being admitted. So the withdrawal reached
//! those rows, or found their INSERT under way, never something between (CodeRabbit #321).
//! This process only: there is one engine.

use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::{Mutex, RwLock, RwLockReadGuard};

/// How long a withdrawal is kept: far longer than any request takes to answer, since a request's money writes stop at
/// routes::REQUEST_BUDGET (60 s).
pub const KEEP_MS: i64 = 5 * 60 * 1000;
const MINUTE_MS: i64 = 60_000;
/// The most visitors and sessions kept. A new one past it is not kept (counted, withdrawals_not_kept): the cookie a
/// late answer sets then goes with the visitor's next batch, which carries the withdrawal's cookie. One already kept
/// is always updated.
const MAX_KEYS: usize = 100_000;

/// What a row's visitor stands on: the consent's time (the page's clock) and who its request was to the withdrawals,
/// its visitor and every session of its batch. A row keeps it from the request to its INSERT, so a write that starts
/// later (a batch from the buffer, a lead after its lookup) can ask whether the consent still stands.
#[derive(Debug)]
pub struct Granted {
    pub at: i64,
    pub keys: Vec<u128>,
}

#[derive(Default)]
pub struct Withdrawals {
    /// By the minute the engine heard them: each visitor's or session's latest withdrawal (the page's clock, ms). Old
    /// minutes go whole, so nothing is ever scanned key by key.
    minutes: Mutex<VecDeque<(i64, HashMap<u128, i64>)>>,
    /// The order of withdrawals and INSERTs: held shared while an INSERT is admitted, alone while a withdrawal is
    /// noted. Taken before `minutes`, never the other way round.
    gate: RwLock<()>,
}

impl Withdrawals {
    /// A withdrawal at `at` (the page's clock) for these visitors and sessions. False when a new one could not be kept.
    /// It waits for the INSERTs being admitted (milliseconds: their rows asked a last time, never ClickHouse's
    /// answer); an INSERT admitted after it finds it. The engine's `clock` is read once the gate and the registry are
    /// held, not before the wait: the withdrawal is kept KEEP_MS from when it is recorded (CodeRabbit #321).
    pub fn note(&self, keys: &[u128], at: i64, clock: impl FnOnce() -> i64) -> bool {
        let _heard = self.gate.write().unwrap_or_else(|poisoned| poisoned.into_inner());
        let mut minutes = self.minutes.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        let now_ms = clock();
        let minute = now_ms.div_euclid(MINUTE_MS);
        forget_old(&mut minutes, now_ms);
        if minutes.back().is_none_or(|(m, _)| *m < minute) {
            minutes.push_back((minute, HashMap::new()));
        }
        let mut room = MAX_KEYS.saturating_sub(minutes.iter().map(|(_, heard)| heard.len()).sum());
        let mut kept = true;
        let mut seen = HashSet::with_capacity(keys.len());
        for key in keys {
            if !seen.insert(*key) {
                continue;
            }
            // The key's latest so far moves to this minute with the new one: kept KEEP_MS from now. A key already
            // kept always is; a new one only while there is room. Moved, not copied: each key sits in one minute, so
            // the room counts keys, not copies (CodeRabbit #321).
            let before = minutes.iter_mut().filter_map(|(_, heard)| heard.remove(key)).max();
            if before.is_none() {
                if room == 0 {
                    kept = false;
                    continue;
                }
                room -= 1;
            }
            let heard = &mut minutes.back_mut().expect("a minute is there").1;
            heard.insert(*key, before.map_or(at, |b| b.max(at)));
        }
        kept
    }

    /// Held while an INSERT is admitted: its rows asked a last time whether their consent stands, then the guard
    /// dropped and the INSERT sent. No withdrawal is heard meanwhile, so each one comes before the asks, and the rows
    /// lose the visitor, or after, and the INSERT is under way with it. Never held across an await: a withdrawal
    /// never waits for ClickHouse. Not taken twice by one thread.
    pub fn admit(&self) -> RwLockReadGuard<'_, ()> {
        self.gate.read().unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// The latest withdrawal of these visitors and sessions heard in the last minutes at or after `granted_at` (the
    /// page's clock): a consent given then or before counts for nothing any more (a tie goes to the withdrawal, as
    /// with the withdrawal cookies).
    pub fn after(&self, keys: &[u128], granted_at: i64, now_ms: i64) -> Option<i64> {
        self.latest(keys, now_ms).filter(|at| *at >= granted_at)
    }

    /// Whether the consent was withdrawn since it was given: a withdrawal heard for its visitor or sessions, at or
    /// after its time.
    pub fn since(&self, granted: &Granted, now_ms: i64) -> bool {
        self.after(&granted.keys, granted.at, now_ms).is_some()
    }

    /// The latest withdrawal of these visitors and sessions heard in the last minutes.
    pub fn latest(&self, keys: &[u128], now_ms: i64) -> Option<i64> {
        let minutes = self.minutes.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        minutes
            .iter()
            .filter(|(m, _)| !too_old(*m, now_ms))
            .flat_map(|(_, heard)| keys.iter().filter_map(|key| heard.get(key)))
            .max()
            .copied()
    }
}

/// A minute whose every withdrawal was heard more than KEEP_MS ago.
fn too_old(minute: i64, now_ms: i64) -> bool {
    (minute + 1) * MINUTE_MS <= now_ms - KEEP_MS
}

fn forget_old(minutes: &mut VecDeque<(i64, HashMap<u128, i64>)>, now_ms: i64) {
    while minutes.front().is_some_and(|(m, _)| too_old(*m, now_ms)) {
        minutes.pop_front();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use std::sync::mpsc::RecvTimeoutError;
    use std::time::Duration;

    #[test]
    fn a_withdrawal_is_heard_only_once_the_insert_being_admitted_is() {
        // CodeRabbit #321: the rows of an INSERT are asked a last time under the gate. A withdrawal sent meanwhile is
        // heard after them, never between two of them.
        let w = Arc::new(Withdrawals::default());
        let admitted = w.admit();
        let (heard, hear) = std::sync::mpsc::channel();
        let noting = {
            let w = w.clone();
            std::thread::spawn(move || heard.send(w.note(&[1], 5_000, || 100)).expect("the test listens"))
        };
        assert_eq!(hear.recv_timeout(Duration::from_millis(200)), Err(RecvTimeoutError::Timeout));
        // Reading is not noting: the asks under the gate find nothing yet.
        assert_eq!(w.latest(&[1], 200), None);
        drop(admitted);
        assert_eq!(hear.recv_timeout(Duration::from_secs(5)), Ok(true));
        noting.join().expect("the withdrawal was noted");
        assert_eq!(w.latest(&[1], 200), Some(5_000));
    }

    #[test]
    fn control_insertions_admitted_together_never_wait_for_each_other() {
        // The money lane's leads and the rest lane's batch may be admitted at once: neither waits on the other.
        let w = Arc::new(Withdrawals::default());
        let admitted = w.admit();
        let (done, finished) = std::sync::mpsc::channel();
        let other = {
            let w = w.clone();
            std::thread::spawn(move || {
                let _also = w.admit();
                done.send(w.latest(&[1], 100)).expect("the test listens");
            })
        };
        assert_eq!(finished.recv_timeout(Duration::from_secs(5)), Ok(None), "admitted alongside");
        other.join().expect("the other admission ended");
        drop(admitted);
        assert!(w.note(&[1], 5_000, || 100), "and a withdrawal after both is heard at once");
    }

    #[test]
    fn a_withdrawal_is_kept_from_when_it_is_recorded_not_from_before_its_wait() {
        // CodeRabbit #321: the request asks for the withdrawal at 59,999 ms and gets the gate at 60,001, once an
        // admission ends. Kept from 59,999 it would sit in the minute before and go at 360,000, under 5 minutes after
        // it was recorded; read once the gate is held, the clock gives 60,001 and it stays.
        use std::sync::atomic::{AtomicI64, Ordering};
        let w = Arc::new(Withdrawals::default());
        let clock = Arc::new(AtomicI64::new(59_999));
        let admitted = w.admit();
        let (heard, hear) = std::sync::mpsc::channel();
        let noting = {
            let (w, clock) = (w.clone(), clock.clone());
            std::thread::spawn(move || {
                heard.send(w.note(&[1], 5_000, || clock.load(Ordering::SeqCst))).expect("the test listens")
            })
        };
        assert_eq!(hear.recv_timeout(Duration::from_millis(200)), Err(RecvTimeoutError::Timeout));
        clock.store(60_001, Ordering::SeqCst);
        drop(admitted);
        assert_eq!(hear.recv_timeout(Duration::from_secs(5)), Ok(true));
        noting.join().expect("the withdrawal was noted");
        assert_eq!(w.after(&[1], 4_000, 360_000), Some(5_000));
        assert_eq!(w.after(&[1], 4_000, 60_001 + KEEP_MS + MINUTE_MS), None, "and goes in its own time");
        // Control: recorded at 59,999, it goes at 360,000, as its minute does.
        let early = Withdrawals::default();
        assert!(early.note(&[1], 5_000, || 59_999));
        assert_eq!((early.after(&[1], 4_000, 359_999), early.after(&[1], 4_000, 360_000)), (Some(5_000), None));
    }

    #[test]
    fn a_withdrawal_at_or_after_the_consent_is_found_by_visitor_or_session() {
        let w = Withdrawals::default();
        assert!(w.note(&[1, 2], 5_000, || 100));
        assert_eq!(w.after(&[1], 4_000, 200), Some(5_000));
        assert_eq!(w.after(&[9, 2], 4_000, 200), Some(5_000));
        // A tie goes to the withdrawal; a consent given after it stands.
        assert_eq!(w.after(&[1], 5_000, 200), Some(5_000));
        assert_eq!(w.after(&[1, 2], 6_000, 200), None);
        assert_eq!(w.after(&[3], 4_000, 200), None);
        assert_eq!(w.latest(&[2, 3], 200), Some(5_000));
    }

    #[test]
    fn a_withdrawal_heard_long_ago_is_forgotten() {
        let w = Withdrawals::default();
        w.note(&[1], 5_000, || 100);
        assert_eq!(w.after(&[1], 4_000, 100 + KEEP_MS - 1), Some(5_000));
        assert_eq!(w.after(&[1], 4_000, 100 + KEEP_MS + MINUTE_MS), None);
    }

    #[test]
    fn a_kept_key_is_updated_even_when_no_new_one_fits() {
        // CodeRabbit #321: at capacity, a newer withdrawal of a visitor already kept still counts.
        let w = Withdrawals::default();
        let full: Vec<u128> = (10..10 + MAX_KEYS as u128).collect();
        assert!(w.note(&full, 1_000, || 100));
        assert!(!w.note(&[1], 2_000, || 200), "no room for a new key");
        assert!(w.note(&[10], 3_000, || MINUTE_MS + 200), "a kept key is renewed");
        assert_eq!(w.after(&[10], 2_500, MINUTE_MS + 300), Some(3_000));
        assert_eq!(w.latest(&[1], MINUTE_MS + 300), None);
    }

    #[test]
    fn a_renewed_key_takes_no_second_place() {
        // CodeRabbit #321: one place left, a kept key renewed in a new minute, and a new key still fits.
        let w = Withdrawals::default();
        let all_but_one: Vec<u128> = (10..9 + MAX_KEYS as u128).collect();
        assert!(w.note(&all_but_one, 1_000, || 100));
        assert!(w.note(&[10], 2_000, || MINUTE_MS + 100), "a kept key is renewed");
        assert!(w.note(&[1], 3_000, || MINUTE_MS + 200), "the last place is still free");
        assert!(!w.note(&[2], 4_000, || MINUTE_MS + 300), "and then there is none");
        assert_eq!((w.latest(&[10], MINUTE_MS + 400), w.latest(&[1], MINUTE_MS + 400)), (Some(2_000), Some(3_000)));
    }
}
