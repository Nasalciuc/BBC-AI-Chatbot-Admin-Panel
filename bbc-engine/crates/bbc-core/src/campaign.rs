//! The campaign a session came with (utm_source, utm_medium, utm_campaign), as the engine writes it: trimmed and
//! lower-cased, so "google " and "Google" are the one source PostHog showed apart (0.4 of the tracking list: 1,174
//! sessions a week on a row of their own).

/// A campaign value as bbc.events keeps it: no spaces around it, lower case, one space between words, no
/// quotes, at most 128 characters, and never an email (the value is dropped).
pub fn normalize(raw: Option<&str>) -> String {
    let Some(raw) = raw else { return String::new() };
    let words: Vec<&str> = raw.trim().trim_matches(|c| c == '"' || c == '\'').split_whitespace().collect();
    let value: String = words.join(" ").to_lowercase().chars().filter(|c| !c.is_control()).take(128).collect();
    if value.contains('@') {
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
}
