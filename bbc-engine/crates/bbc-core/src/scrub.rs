//! What the engine takes out of a text before the row is built, and counts (the README of contracts/events): an
//! email anywhere in it, and the whole text when it is a phone number. A phone number inside a longer text is not
//! looked for, so one can reach bbc.events: a reference like "Q-2026-120345" reads like one. The contract keeps
//! contact details out of every prop; this is the net under that rule, and it catches only what it can tell apart.

use std::borrow::Cow;
use std::sync::OnceLock;

use regex::Regex;

fn email() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}").expect("email pattern"))
}

/// A whole text that is a phone number: digits with the signs a number is written with. A reference or an id
/// with letters ("Q-2026-120345", a UUID) is not one.
fn phone() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s*\+?[\d\s().\-/]{9,}\s*$").expect("phone pattern"))
}

/// The whole text is a phone number: 9 digits or more, with nothing but the signs a number is written with.
pub fn is_phone(text: &str) -> bool {
    phone().is_match(text) && text.chars().filter(char::is_ascii_digit).count() >= 9
}

/// A phone number as people write one: with a "+", or its digits in groups. A run of digits alone ("21345678901")
/// is no such number: in a campaign it is the campaign's id (campaign::normalize).
pub fn is_written_phone(text: &str) -> bool {
    is_phone(text) && text.trim().chars().any(|c| matches!(c, '+' | ' ' | '(' | ')' | '-' | '.' | '/'))
}

/// The text with its emails replaced, or "[phone]" for a text that is a phone number, and whether anything was
/// taken out. A phone number inside a longer text stays as it is.
pub fn scrub(text: &str) -> (Cow<'_, str>, bool) {
    if is_phone(text) {
        return (Cow::Borrowed("[phone]"), true);
    }
    match email().replace_all(text, "[email]") {
        Cow::Borrowed(same) => (Cow::Borrowed(same), false),
        Cow::Owned(changed) => (Cow::Owned(changed), true),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_email_and_a_phone_go() {
        assert_eq!(scrub("write to ana.m@gmail.com please"), (Cow::Borrowed("write to [email] please"), true));
        assert_eq!(scrub("+1 (305) 555-0100").0, "[phone]");
        assert_eq!(scrub("0721 123 456").0, "[phone]");
    }

    #[test]
    fn a_phone_inside_a_longer_text_is_not_looked_for() {
        // The rule as it is (CodeRabbit #321): the contract keeps contact details out of props; the net takes a
        // text that is a number, and an email anywhere. A number in a sentence is not told from a reference.
        let text = "call me at +1 305 555 0100";
        assert_eq!(scrub(text), (Cow::Borrowed(text), false));
    }

    #[test]
    fn a_number_written_as_a_phone_is_told_from_a_run_of_digits() {
        assert!(is_written_phone("+1 305 555 0100") && is_written_phone("0721 123 456"));
        assert!(is_written_phone("(305) 555-0100"));
        assert!(!is_written_phone("21345678901") && !is_written_phone("usa to europe"));
    }

    #[test]
    fn what_is_no_personal_data_stays() {
        for text in ["Q-2026-120345", "0d7c2f9e-4b1a-4c2e-9f00-1a2b3c4d5e6f", "JFK", "2027-05-01", "12345", "business"]
        {
            assert_eq!(scrub(text), (Cow::Borrowed(text), false), "{text}");
        }
    }
}
