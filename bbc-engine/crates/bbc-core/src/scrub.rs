//! What the engine takes out of a text before the row is built, and counts (the README of contracts/events): an
//! email anywhere in it, written plain or percent-encoded as a query string carries it, and the whole text when it
//! is a phone number. A phone number inside a longer text is not looked for, so one can reach bbc.events: a
//! reference like "Q-2026-120345" reads like one. A page's path and an identifier (a prop of kind `id`) lose their
//! emails alone: a run of digits there is a date or an id (CodeRabbit #321). The contract keeps contact details out
//! of every prop; this is the net under that rule, and it catches only what it can tell apart.

use std::borrow::Cow;
use std::sync::OnceLock;

use regex::Regex;

/// An address, its "@" also as "%40", the way a query string carries it (email=alice%40example.com, CodeRabbit #321).
fn email() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[A-Za-z0-9._%+-]+(?:@|%40)[A-Za-z0-9.-]+\.[A-Za-z]{2,}").expect("email pattern"))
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
    scrub_email(text)
}

/// The text with its emails replaced, and whether anything was taken out; no phone rule. For a page's path
/// (/2026/12/08/09) and an identifier (a request id of 10 digits), which a phone number's shape would wipe out.
pub fn scrub_email(text: &str) -> (Cow<'_, str>, bool) {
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
    fn an_email_percent_encoded_in_a_query_goes_too() {
        // CodeRabbit #321: a landing's query string carries the address encoded.
        assert_eq!(scrub("email=alice%40example.com&x=1"), (Cow::Borrowed("email=[email]&x=1"), true));
        assert_eq!(scrub("e=alice%2Bpromo%40example.co.uk").0, "e=[email]");
        // Control: a query with no address stays.
        let query = "utm_source=google&discount=40%25";
        assert_eq!(scrub(query), (Cow::Borrowed(query), false));
    }

    #[test]
    fn the_email_rule_alone_keeps_digits_and_takes_emails() {
        // CodeRabbit #321: a path of digits and a numeric id keep their value; an email in them still goes.
        for text in ["/2026/12/08/09", "/1234567890", "1234567890", "0721 123 456"] {
            assert_eq!(scrub_email(text), (Cow::Borrowed(text), false), "{text}");
        }
        assert_eq!(scrub_email("/thank-you/ana@gmail.com").0, "/thank-you/[email]");
        // Control: the whole rule still takes a text that is a phone number.
        assert_eq!(scrub("1234567890").0, "[phone]");
    }

    #[test]
    fn what_is_no_personal_data_stays() {
        for text in ["Q-2026-120345", "0d7c2f9e-4b1a-4c2e-9f00-1a2b3c4d5e6f", "JFK", "2027-05-01", "12345", "business"]
        {
            assert_eq!(scrub(text), (Cow::Borrowed(text), false), "{text}");
        }
    }
}
