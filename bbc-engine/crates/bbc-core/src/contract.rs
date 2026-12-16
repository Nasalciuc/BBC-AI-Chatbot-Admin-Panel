//! The event contract's types (contracts/events/registry.json), and lookups in the table generated from it
//! (registry_gen.rs, written by contracts/events/generate.py: never edited by hand).

pub use crate::registry_gen::{
    CABINS, CONSENTS, CONTRACT_VERSION, DEVICES, EVENTS, FROM_POSTHOG, PASSENGERS_MAX, SITES,
};

/// What an event is for, which decides its lane in the engine: a `Money` event is written at once and alone,
/// the others in a batch every 30 s (the rules of part 2, bbc-engine/clickhouse/README.md).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Category {
    Product,
    Money,
    Tech,
}

impl Category {
    /// The value of the `category` column (Enum8 in bbc.events).
    pub fn as_str(self) -> &'static str {
        match self {
            Category::Product => "product",
            Category::Money => "money",
            Category::Tech => "tech",
        }
    }
}

/// Who sends an event.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Emitter {
    Site,
    Widget,
    Api,
    Sdk,
    Engine,
}

/// A prop's type: what the registry calls string, int, number, bool, string[], date, iata, or a list of values.
#[derive(Clone, Copy, Debug)]
pub enum PropKind {
    Str,
    /// An identifier (a lead's, a request's, a quote's): text kept as sent but for an email in it. The phone rule is
    /// not run on it, since a request id of 10 digits reads as a phone number (CodeRabbit #321).
    Id,
    Int,
    Num,
    Bool,
    StrList,
    Date,
    Iata,
    Enum(&'static [&'static str]),
}

#[derive(Debug)]
pub struct PropSpec {
    pub name: &'static str,
    pub kind: PropKind,
    /// null is a value of the prop ("int?" in the registry); otherwise a null is left out.
    pub nullable: bool,
}

#[derive(Debug)]
pub struct EventSpec {
    pub name: &'static str,
    /// What PostHog called it; None for an event PostHog never had.
    pub posthog_name: Option<&'static str>,
    pub category: Category,
    pub from: &'static [Emitter],
    /// Its route, cabin and travellers go in the envelope's trip fields.
    pub trip: bool,
    /// Sorted by name.
    pub props: &'static [PropSpec],
}

impl EventSpec {
    pub fn prop(&self, name: &str) -> Option<&'static PropSpec> {
        let props: &'static [PropSpec] = self.props;
        props.binary_search_by(|p| p.name.cmp(name)).ok().map(|i| &props[i])
    }
}

/// The event of this name.
pub fn find(name: &str) -> Option<&'static EventSpec> {
    EVENTS.binary_search_by(|e| e.name.cmp(name)).ok().map(|i| &EVENTS[i])
}

/// The event PostHog knew by this name.
pub fn from_posthog(name: &str) -> Option<&'static EventSpec> {
    FROM_POSTHOG.binary_search_by(|(old, _)| old.cmp(&name)).ok().and_then(|i| find(FROM_POSTHOG[i].1))
}

/// The contract's event for a name an emitter sent: its own name, or PostHog's while the widget still sends
/// those. The flag says it came by PostHog's name.
pub fn resolve(name: &str) -> Option<(&'static EventSpec, bool)> {
    find(name).map(|e| (e, false)).or_else(|| from_posthog(name).map(|e| (e, true)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_tables_are_sorted_for_their_searches() {
        assert!(EVENTS.windows(2).all(|w| w[0].name < w[1].name));
        assert!(FROM_POSTHOG.windows(2).all(|w| w[0].0 < w[1].0));
        for e in EVENTS {
            assert!(e.props.windows(2).all(|w| w[0].name < w[1].name), "{}", e.name);
        }
    }

    #[test]
    fn an_event_is_found_by_its_name_and_by_posthog_s() {
        assert_eq!(find("quote_form_submitted").unwrap().category, Category::Money);
        assert_eq!(resolve("proactive_eligible").unwrap().0.name, "proactive_qualified");
        assert!(resolve("proactive_eligible").unwrap().1);
        assert_eq!(resolve("$pageview").unwrap().0.name, "page_viewed");
        assert!(!resolve("chat_channel_given").unwrap().1);
        assert!(resolve("no_such_event_happened").is_none());
        assert!(find("session_started").unwrap().posthog_name.is_none());
    }

    #[test]
    fn a_prop_is_found_on_its_event() {
        let e = find("quote_price_seen").unwrap();
        assert!(matches!(e.prop("price").unwrap().kind, PropKind::Int));
        assert!(e.prop("price").unwrap().nullable);
        assert!(e.prop("email").is_none());
        let tunnel = find("chat_closed").unwrap().prop("tunnel").unwrap();
        assert!(matches!(tunnel.kind, PropKind::Enum(v) if v == ["sales", "support"]));
    }

    #[test]
    fn the_envelope_s_lists_are_the_table_s() {
        // bbc-engine/clickhouse/schema/001_events.sql: Enum8 values, and passengers bounded by the contract.
        assert_eq!(SITES, ["bbc", "bct"]);
        assert_eq!(CONSENTS, ["unknown", "granted", "denied", "essential"]);
        assert_eq!(CABINS, ["", "economy", "premium", "business", "first"]);
        assert_eq!(DEVICES, ["other", "mobile", "desktop", "tablet"]);
        assert_eq!(PASSENGERS_MAX, 9);
        assert_eq!(CONTRACT_VERSION, 1);
    }
}
