//! bbc-core: the event contract's checks (contracts/events/registry.json), as pure functions.
//!
//! One event in, one row of bbc.events or a refusal out (`check`), plus what the engine reads from a request: the
//! device and the robots from the user agent, the campaign normalized, personal data scrubbed. Nothing here reads
//! a clock, a file or the network, so the same code runs in the engine and, built for WASM, in the browser (2.1 of
//! the tracking list).

pub mod campaign;
pub mod check;
pub mod contract;
pub mod device;
pub mod scrub;

#[rustfmt::skip]
mod registry_gen;

pub use check::{Checked, Context, Notes, Refusal, Row, check, consent_of, parse_time};
