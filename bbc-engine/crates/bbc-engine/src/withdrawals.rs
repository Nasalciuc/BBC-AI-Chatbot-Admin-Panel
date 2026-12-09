//! The consent withdrawals the engine answered in the last minutes, by visitor and by session. A batch with consent
//! granted can still be waiting on its write (a lead's INSERT) when the page withdraws: the withdrawal's answer
//! clears the cookie first, and the lead's answer, last to arrive, would set it again. It reads this first and does
//! not; a batch from before a withdrawal heard here counts as one from before the browser's latest withdrawal cookie
//! (CodeRabbit #321).
//! This process only: there is one engine.

use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::Mutex;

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
}

impl Withdrawals {
    /// A withdrawal at `at` (the page's clock) for these visitors and sessions. False when a new one could not be kept.
    pub fn note(&self, keys: &[u128], at: i64, now_ms: i64) -> bool {
        let minute = now_ms.div_euclid(MINUTE_MS);
        let mut minutes = self.minutes.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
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

    #[test]
    fn a_withdrawal_at_or_after_the_consent_is_found_by_visitor_or_session() {
        let w = Withdrawals::default();
        assert!(w.note(&[1, 2], 5_000, 100));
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
        w.note(&[1], 5_000, 100);
        assert_eq!(w.after(&[1], 4_000, 100 + KEEP_MS - 1), Some(5_000));
        assert_eq!(w.after(&[1], 4_000, 100 + KEEP_MS + MINUTE_MS), None);
    }

    #[test]
    fn a_kept_key_is_updated_even_when_no_new_one_fits() {
        // CodeRabbit #321: at capacity, a newer withdrawal of a visitor already kept still counts.
        let w = Withdrawals::default();
        let full: Vec<u128> = (10..10 + MAX_KEYS as u128).collect();
        assert!(w.note(&full, 1_000, 100));
        assert!(!w.note(&[1], 2_000, 200), "no room for a new key");
        assert!(w.note(&[10], 3_000, MINUTE_MS + 200), "a kept key is renewed");
        assert_eq!(w.after(&[10], 2_500, MINUTE_MS + 300), Some(3_000));
        assert_eq!(w.latest(&[1], MINUTE_MS + 300), None);
    }

    #[test]
    fn a_renewed_key_takes_no_second_place() {
        // CodeRabbit #321: one place left, a kept key renewed in a new minute, and a new key still fits.
        let w = Withdrawals::default();
        let all_but_one: Vec<u128> = (10..9 + MAX_KEYS as u128).collect();
        assert!(w.note(&all_but_one, 1_000, 100));
        assert!(w.note(&[10], 2_000, MINUTE_MS + 100), "a kept key is renewed");
        assert!(w.note(&[1], 3_000, MINUTE_MS + 200), "the last place is still free");
        assert!(!w.note(&[2], 4_000, MINUTE_MS + 300), "and then there is none");
        assert_eq!((w.latest(&[10], MINUTE_MS + 400), w.latest(&[1], MINUTE_MS + 400)), (Some(2_000), Some(3_000)));
    }
}
