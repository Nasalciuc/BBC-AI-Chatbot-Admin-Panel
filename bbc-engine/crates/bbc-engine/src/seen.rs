//! The event ids the engine took in the last day: an event sent twice (a retry, a page shown again) is written once
//! (the schema's header, 001_events.sql). A retried INSERT is the other half: its insert_deduplication_token.

use std::collections::{HashSet, VecDeque};
use std::sync::Mutex;

const HOUR_MS: i64 = 3_600_000;

pub struct Seen {
    keep_hours: usize,
    hours: Mutex<VecDeque<(i64, HashSet<u128>)>>,
}

impl Seen {
    pub fn new(keep_hours: usize) -> Seen {
        Seen { keep_hours: keep_hours.max(1), hours: Mutex::new(VecDeque::new()) }
    }

    /// True when the id is new, and from now on it is not: the caller writes the event. False for one already
    /// taken. One lock for the look and the mark, so two copies sent at once are not both new.
    pub fn claim(&self, id: u128, now_ms: i64) -> bool {
        let hour = now_ms.div_euclid(HOUR_MS);
        let mut hours = self.hours.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        while hours.front().is_some_and(|(h, _)| *h <= hour - self.keep_hours as i64) {
            hours.pop_front();
        }
        if hours.iter().any(|(_, ids)| ids.contains(&id)) {
            return false;
        }
        if hours.back().is_none_or(|(h, _)| *h != hour) {
            hours.push_back((hour, HashSet::new()));
        }
        hours.back_mut().expect("just pushed").1.insert(id);
        true
    }

    /// The event was not written after all (its write failed): a retry may take it again.
    pub fn release(&self, id: u128) {
        let mut hours = self.hours.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        for (_, ids) in hours.iter_mut() {
            ids.remove(&id);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_id_is_taken_once_for_a_day() {
        let seen = Seen::new(24);
        let t = 1_796_724_000_000;
        assert!(seen.claim(7, t));
        assert!(!seen.claim(7, t + 1));
        assert!(!seen.claim(7, t + 23 * HOUR_MS));
        assert!(seen.claim(7, t + 25 * HOUR_MS));
    }

    #[test]
    fn a_released_id_is_new_again() {
        let seen = Seen::new(24);
        assert!(seen.claim(9, 0));
        seen.release(9);
        assert!(seen.claim(9, 1));
    }
}
