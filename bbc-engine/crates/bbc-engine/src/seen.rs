//! The event ids the engine took in the last day: an event sent twice (a retry, a page shown again) is written once
//! (the schema's header, 001_events.sql). A retried INSERT is the other half: its insert_deduplication_token.
//! The ids are kept by the hour they came in, and an hour goes only once its last millisecond is a whole day old: an
//! id is kept a day at least, and an hour more at most (CodeRabbit #321).

use std::collections::{BTreeMap, HashMap};
use std::sync::Mutex;

const HOUR_MS: i64 = 3_600_000;

/// The most ids kept at once, a day's: some 70 MB at most, and many days of the sites' events. A stream of made-up
/// ids stops here, not at the machine's memory: past it a new id is not taken (Claim::Full), and an id kept is never
/// dropped before its day, since a copy sent again would then be written twice (CodeRabbit #321).
pub const MAX_IDS: usize = 1_000_000;

/// What the engine knows of an event id it is given.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Claim {
    /// Not seen: the caller writes it, and it is marked as being written.
    New,
    /// Being written now by another request (a money event's INSERT not yet answered): this copy is answered "send
    /// again", never "taken", since that write may still fail (CodeRabbit #321).
    Writing,
    /// Written, or in the batch the engine will write: this copy is a duplicate.
    Taken,
    /// Not seen, and the engine keeps as many ids as it may: not taken, the page sends it again (503) once the
    /// oldest hour has gone (CodeRabbit #321).
    Full,
}

pub struct Seen {
    keep_hours: usize,
    max_ids: usize,
    /// Each hour's ids, with whether their write is done, keyed by the hour. Hours do not come in order: a request
    /// takes its time once and may claim after a later request has, behind a money write it waited for (CodeRabbit
    /// #321).
    hours: Mutex<BTreeMap<i64, HashMap<u128, bool>>>,
}

impl Seen {
    pub fn new(keep_hours: usize) -> Seen {
        Seen::with_max(keep_hours, MAX_IDS)
    }

    /// At most `max_ids` kept at once.
    pub fn with_max(keep_hours: usize, max_ids: usize) -> Seen {
        Seen { keep_hours: keep_hours.max(1), max_ids, hours: Mutex::new(BTreeMap::new()) }
    }

    /// What the id is, and for a new one, marked as being written from now on. One lock for the look and the mark,
    /// so two copies sent at once are not both new. An id already kept is answered whatever the count.
    pub fn claim(&self, id: u128, now_ms: i64) -> Claim {
        let hour = now_ms.div_euclid(HOUR_MS);
        let mut hours = self.hours.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        // Hour h goes in hour h + keep_hours + 1, not h + keep_hours: an id taken in h's last millisecond would go
        // after keep_hours - 1 hours, and its copy sent again within the day would be written twice. Every hour that
        // old goes, an hour claimed late included: one left behind a later hour would hold its room an hour more, and
        // new events would get 503 for it (CodeRabbit #321).
        hours.retain(|h, _| *h >= hour - self.keep_hours as i64);
        if let Some(done) = hours.values().find_map(|ids| ids.get(&id)) {
            return if *done { Claim::Taken } else { Claim::Writing };
        }
        if hours.values().map(HashMap::len).sum::<usize>() >= self.max_ids {
            return Claim::Full;
        }
        hours.entry(hour).or_default().insert(id, false);
        Claim::New
    }

    /// The event is written, or in the batch the engine will write: a copy of it is a duplicate from now on.
    pub fn done(&self, id: u128) {
        let mut hours = self.hours.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        for ids in hours.values_mut() {
            if let Some(done) = ids.get_mut(&id) {
                *done = true;
            }
        }
    }

    /// The event was not written after all (its write failed): a retry may take it again.
    pub fn release(&self, id: u128) {
        let mut hours = self.hours.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        for ids in hours.values_mut() {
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
        assert_eq!(seen.claim(7, t), Claim::New);
        seen.done(7);
        assert_eq!(seen.claim(7, t + 1), Claim::Taken);
        assert_eq!(seen.claim(7, t + 23 * HOUR_MS), Claim::Taken);
        assert_eq!(seen.claim(7, t + 25 * HOUR_MS), Claim::New);
    }

    #[test]
    fn an_id_taken_in_the_last_millisecond_of_its_hour_is_kept_a_whole_day() {
        // CodeRabbit #321: the hour went once the clock reached it + 24 hours, so an id taken at 00:59:59.999 went
        // at 00:00 the next day, 23 hours later, and a copy sent again within its day was taken as new.
        let seen = Seen::new(24);
        let t = 1_796_724_000_000 + HOUR_MS - 1;
        assert_eq!(seen.claim(7, t), Claim::New);
        seen.done(7);
        assert_eq!(seen.claim(7, t + 1), Claim::Taken, "the next hour");
        assert_eq!(seen.claim(7, t + 23 * HOUR_MS + 1), Claim::Taken, "23 hours on, where it went");
        assert_eq!(seen.claim(7, t + 24 * HOUR_MS), Claim::Taken, "a whole day on");
        assert_eq!(seen.claim(7, t + 24 * HOUR_MS + 1), Claim::New, "past its day, its hour goes");
    }

    #[test]
    fn control_an_id_taken_as_its_hour_begins_goes_an_hour_after_its_day() {
        // The other end: an hour is kept whole, so its first id stays up to 25 hours, and not one millisecond more.
        let seen = Seen::new(24);
        let t = 1_796_724_000_000;
        assert_eq!(seen.claim(8, t), Claim::New);
        seen.done(8);
        assert_eq!(seen.claim(8, t + 25 * HOUR_MS - 1), Claim::Taken, "25 hours less a millisecond");
        assert_eq!(seen.claim(8, t + 25 * HOUR_MS), Claim::New, "25 hours");
    }

    #[test]
    fn an_hour_claimed_after_a_later_one_still_goes_when_its_day_is_over() {
        // CodeRabbit #321: a request takes its time once, waits for a money write, then claims: hour h can come
        // after hour h + 1. Two ids at most. Hour h still goes once its day is over, and its room with it.
        let t = 1_796_724_000_000;
        let seen = Seen::with_max(24, 2);
        assert_eq!(seen.claim(1, t + HOUR_MS), Claim::New, "hour h + 1");
        assert_eq!(seen.claim(2, t + HOUR_MS - 1), Claim::New, "hour h, claimed after it");
        assert_eq!(seen.claim(3, t + 25 * HOUR_MS), Claim::New, "hour h has gone, and id 2 with it");
        // Control: hour h + 1 is in its day still, and its id is kept.
        assert_eq!(seen.claim(1, t + 25 * HOUR_MS), Claim::Writing);
        assert_eq!(seen.claim(2, t + 25 * HOUR_MS), Claim::Full, "id 2 is new again, and the room is taken");
    }

    #[test]
    fn an_id_being_written_is_neither_new_nor_taken() {
        let seen = Seen::new(24);
        assert_eq!(seen.claim(8, 0), Claim::New);
        assert_eq!(seen.claim(8, 1), Claim::Writing);
        seen.done(8);
        assert_eq!(seen.claim(8, 2), Claim::Taken);
    }

    #[test]
    fn a_released_id_is_new_again() {
        let seen = Seen::new(24);
        assert_eq!(seen.claim(9, 0), Claim::New);
        seen.release(9);
        assert_eq!(seen.claim(9, 1), Claim::New);
    }

    #[test]
    fn past_its_most_ids_a_new_one_waits_and_none_kept_is_dropped() {
        // CodeRabbit #321: two ids at most. A third is not taken; the two kept still answer as they are, so a copy
        // of either is never written twice. Room comes back when one is released, or when their hour goes.
        let t = 1_796_724_000_000;
        let seen = Seen::with_max(24, 2);
        assert_eq!((seen.claim(1, t), seen.claim(2, t + 1)), (Claim::New, Claim::New));
        seen.done(1);
        assert_eq!(seen.claim(3, t + 2), Claim::Full);
        assert_eq!((seen.claim(1, t + 3), seen.claim(2, t + 4)), (Claim::Taken, Claim::Writing));
        seen.release(2);
        assert_eq!(seen.claim(3, t + 5), Claim::New);
        assert_eq!(seen.claim(4, t + 6), Claim::Full);
        assert_eq!(seen.claim(4, t + 25 * HOUR_MS), Claim::New, "a day later the old hour is gone");
    }

    #[test]
    fn control_under_its_most_ids_every_new_one_is_taken() {
        let seen = Seen::with_max(24, 3);
        assert_eq!([seen.claim(1, 0), seen.claim(2, 1), seen.claim(3, 2)], [Claim::New; 3]);
    }
}
