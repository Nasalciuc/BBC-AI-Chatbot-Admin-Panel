//! The consent withdrawals the engine answered in the last minutes, by visitor and by session. A batch with consent
//! granted can still be waiting on its write (a lead's INSERT) when the page withdraws: the withdrawal's answer
//! clears the cookie first, and the lead's answer, last to arrive, would set it again. It reads this first and does
//! not (CodeRabbit #321). This process only: there is one engine.

use std::collections::HashMap;
use std::sync::Mutex;

/// Longer than any request waits on its writes (a lookup and an INSERT, 15 s each).
const KEEP_MS: i64 = 5 * 60 * 1000;
/// The most visitors and sessions kept. A flood of withdrawals past it is not kept, and counted: the cookie a late
/// answer sets then goes with the visitor's next batch, which carries the withdrawal's marker.
const MAX_KEYS: usize = 100_000;

#[derive(Default)]
pub struct Withdrawals {
    /// A visitor's or a session's id → when it withdrew (the page's clock, ms) and when the engine heard it.
    heard: Mutex<HashMap<u128, (i64, i64)>>,
}

impl Withdrawals {
    /// A withdrawal at `at` (the page's clock) for these visitors and sessions. False when it could not be kept.
    pub fn note(&self, keys: &[u128], at: i64, now_ms: i64) -> bool {
        let mut heard = self.heard.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        if heard.len() + keys.len() > MAX_KEYS {
            heard.retain(|_, (_, when)| *when > now_ms - KEEP_MS);
            if heard.len() + keys.len() > MAX_KEYS {
                return false;
            }
        }
        for key in keys {
            let entry = heard.entry(*key).or_insert((at, now_ms));
            *entry = (entry.0.max(at), now_ms);
        }
        true
    }

    /// The latest withdrawal of these visitors and sessions heard in the last minutes that came after `granted_at`
    /// (the page's clock): a consent given before it counts for nothing any more.
    pub fn after(&self, keys: &[u128], granted_at: i64, now_ms: i64) -> Option<i64> {
        let heard = self.heard.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        keys.iter()
            .filter_map(|key| heard.get(key))
            .filter(|(at, when)| *when > now_ms - KEEP_MS && *at > granted_at)
            .map(|(at, _)| *at)
            .max()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_withdrawal_after_the_consent_is_found_by_visitor_or_session() {
        let w = Withdrawals::default();
        assert!(w.note(&[1, 2], 5_000, 100));
        assert_eq!(w.after(&[1], 4_000, 200), Some(5_000));
        assert_eq!(w.after(&[9, 2], 4_000, 200), Some(5_000));
        // A consent given after the withdrawal stands.
        assert_eq!(w.after(&[1, 2], 6_000, 200), None);
        assert_eq!(w.after(&[3], 4_000, 200), None);
    }

    #[test]
    fn a_withdrawal_heard_long_ago_is_forgotten() {
        let w = Withdrawals::default();
        w.note(&[1], 5_000, 100);
        assert_eq!(w.after(&[1], 4_000, 100 + KEEP_MS), None);
    }
}
