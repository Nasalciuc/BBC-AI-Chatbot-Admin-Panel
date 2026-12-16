//! The campaign a session came with (utm_source, utm_medium, utm_campaign), as the engine writes it: trimmed and
//! lower-cased, so "google " and "Google" are the one source PostHog showed apart (0.4 of the tracking list: 1,174
//! sessions a week on a row of their own).

/// A campaign value as bbc.events keeps it: no spaces around it, lower case, one space between words, no
/// quotes, at most 128 characters, and never an email or a phone number as people write one (the value is
/// dropped; CodeRabbit #321). An email percent-encoded, as a link's query carries it ("alice%40example.com"), is one
/// too: the scrubber's rule finds it. A run of digits stays: in a campaign it is the campaign's id.
pub fn normalize(raw: Option<&str>) -> String {
    let Some(raw) = raw else { return String::new() };
    let words: Vec<&str> = raw.trim().trim_matches(|c| c == '"' || c == '\'').split_whitespace().collect();
    let value: String = words.join(" ").to_lowercase().chars().filter(|c| !c.is_control()).take(128).collect();
    if value.contains('@') || crate::scrub::scrub_email(&value).1 || crate::scrub::is_written_phone(&value) {
        return String::new();
    }
    value
}

#[cfg(test)]
mod tests {
    use super::normalize;

    #[test]
    fn the_same_source_is_one_value() {
        assert_eq!(normalize(Some("google ")), "google");
        assert_eq!(normalize(Some(" Google")), "google");
        assert_eq!(normalize(Some("\"cpc\"")), "cpc");
        assert_eq!(normalize(Some("USA  to   Europe")), "usa to europe");
    }

    #[test]
    fn nothing_and_an_email_are_empty() {
        assert_eq!(normalize(None), "");
        assert_eq!(normalize(Some("   ")), "");
        assert_eq!(normalize(Some("someone@gmail.com")), "");
        assert_eq!(normalize(Some(&"x".repeat(300))).len(), 128);
    }

    #[test]
    fn an_email_percent_encoded_is_empty_too() {
        // CodeRabbit #321: a link's query carries the address encoded, its "@" as "%40".
        assert_eq!(normalize(Some("alice%40example.com")), "");
        assert_eq!(normalize(Some(" Alice%2Bpromo%40Example.CO.UK ")), "");
        // Rule 5: a "%40" that is no address stays.
        assert_eq!(normalize(Some("summer%40sale")), "summer%40sale");
        assert_eq!(normalize(Some("40%25 off")), "40%25 off");
    }

    #[test]
    fn a_phone_number_is_empty_and_a_campaign_s_id_stays() {
        assert_eq!(normalize(Some("+1 305 555 0100")), "");
        assert_eq!(normalize(Some("(305) 555-0100")), "");
        // Rule 5: what is no phone number stays.
        assert_eq!(normalize(Some("21345678901")), "21345678901");
        assert_eq!(normalize(Some("winter 2026")), "winter 2026");
    }
}
