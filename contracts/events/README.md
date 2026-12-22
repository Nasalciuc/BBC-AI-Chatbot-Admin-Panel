# The event contract v1: what the site, the widget and the engine send

0.6 of the tracking list (8 Dec 2026). In the 30 days to 8 Dec 2026 PostHog received 56 event names from the
site and the widget (55 of ours and `$pageview`), named three ways (`proactive_shown`, `quote_field_focus`,
`proactive_quiet`), none with the A/B side or the place on the page it came from. One file now says every
event: its name, what it carries, who sends it and what PostHog called it. The widget, the API and the engine
read it through generated types; CI checks it.

The registry has 60 events: those 56, `contact_form_submitted` (the widget's own form, not sent that month),
`session_started`, new: a session's context, once, `gen3_scored` (10 Dec): the gen-3 contact model's score, logged
by the site in shadow mode (`gen3/README.md`), and `gen3_score_failed` (11 Dec): a request for that score that
failed, so an outage of the scoring service shows apart from visits it finds not eligible.

21 Dec 2026, three more from the site, for the chat's moments ("Plan: chat proactiv și formular, regândite de la A la
Z"): `visit_hidden` and `visit_returned` (the page out of view and back: on a phone the only sign of leaving a page
gets), and `search_failed` (a route the site could not serve, never what was typed). `search_submitted`,
`quote_form_opened` and `quote_form_submitted` may carry `route_market` (`domestic_us`, `north_america`,
`intercontinental`), and the card's three events `situation`: what the visit was doing when the moment came
(bbc-widget `triggers.ts` `situationOf`). The registry has 64 events today.

| File | What it is |
|---|---|
| `registry.json` | the contract: the envelope and the events |
| `generate.py` | checks the registry and writes the three generated files; `--check` is CI's |
| `bbc-widget/src/contract/events.gen.ts` | generated: the names, each event's props, the envelope, PostHog's names |
| `bbc-chatbot-api/app/contract/events_gen.py` | generated: the same for the API, with a `TypedDict` per event |
| `bbc-engine/crates/bbc-core/src/registry_gen.rs` | generated: the table the engine validates each event against (`bbc_core::contract`) |

## A name

`<object>_<what happened>`: lower case, words joined by `_`, the last word a past participle (`shown`,
`sent`, `opened`, `given`), at most 40 characters. `generate.py` refuses any other.

Fifteen PostHog names did not follow it and have new ones. PostHog keeps the old name (`was`) while it runs
beside the engine (1.4 of the list), so no dashboard breaks:

| PostHog | The contract |
|---|---|
| `$pageview` | `page_viewed` |
| `home_section_viewed` | `section_viewed` |
| `quote_form_step` | `quote_form_step_reached` |
| `quote_field_focus` | `quote_field_focused` |
| `quote_form_invalid` | `quote_form_blocked` |
| `quote_form_submitting` | `quote_form_sent` |
| `quote_card_to_results` | `quote_results_opened` |
| `proactive_eligible` | `proactive_qualified` |
| `proactive_quiet` | `proactive_suppressed` |
| `proactive_row_step` | `proactive_row_step_reached` |
| `proactive_card_aside`, `proactive_card_back` | `proactive_card_hidden`, `proactive_card_restored` |
| `chat_message_send_failed` | `chat_message_failed` |
| `chat_before_you_go` | `chat_goodbye_shown` |
| `widget_large_view` | `widget_view_resized` |

Two props were renamed for the same reason: a prop never takes an envelope field's name (`page`, `source`).
`link_destination_matched.page` is `link_page`, `trip_prefilled.source` is `filled_from` and
`quote_window_closed.source` is `opened_by`.

## The envelope

The fields every event has, the columns of `bbc-engine/clickhouse/schema/001_events.sql`:

- **sent by the SDK:** `event_id` (UUIDv7, the key against duplicates), `ts`, `site` (`bbc` | `bct`),
  `event`, `session_id`, `page` (the path, never the query string), `pos`, `ab`, `consent`, `build`, and the
  trip fields `route_from`, `route_to`, `cabin`, `passengers` on the events marked `trip`;
- **set by the engine:** `visitor_id` (its first-party cookie, with consent and on a page of the engine's own site;
  otherwise the session's id), `source`, `medium`, `campaign`, `device`, `country`.

Two fields are new and PostHog never had them:

- **`ab`**, the test sides active when the event happened, `test:side` (`form_left:fl_a`,
  `contact_test:field`). Today they ride as props on every widget event (`experiment`, `form_left`,
  `agent_test`, `contact_test`, `yes_step`); in the contract they are the envelope's, so every event reads on
  its side.
- **`pos`**, where on the page: `data-bbc-pos` of what was pressed or shown, `page.section.component`.

A session's context (landing URL, referrer, user agent, screen, language, time zone, the click ids) goes
once, on `session_started`, never on every event: the click ids PostHog keeps today (`gclid`, `gbraid`,
`twclid`, 18 of them) are on every event, almost always empty.

## Category and lane

`category` is `money` for the events that are a lead or the way to one (`quote_form_submitted`,
`chat_channel_given`, `contact_clicked`, `call_initiated`, …), `tech` for the ones that say something broke,
`product` for the rest. The engine writes a `money` event at once, alone, and the others in a batch every 30 s
(the rules of part 2 in `bbc-engine/clickhouse/README.md`).

## Props

Each event lists what it carries: `string`, `id` (an identifier: a lead's, a request's, a quote's), `int`,
`number`, `bool`, `string[]`, `date` (`YYYY-MM-DD`), `iata`, a trailing `?` when null is allowed, or a list of
values (an enum). Every prop may be left out. No prop carries a name, an email or a phone. The engine is the net
under this rule, not the rule: it replaces an email anywhere in a text (also percent-encoded, `alice%40example.com`,
as a query string carries it), and a text that is a phone number, and counts each. A phone number inside a longer
text is not looked for, since a reference like `Q-2026-120345` reads like one. An `id` loses its emails alone: a
request id of ten digits is the request's, not a phone number.

The engine refuses an event whose envelope is wrong and counts it in `/health`; a prop it does not know, or
of the wrong type, is dropped from that event and counted, and the event is kept. A lead is never lost to a
prop.

## Adding or changing an event

1. Edit `registry.json`.
2. `python3 contracts/events/generate.py` writes the three files. It does not look at the widget's calls yet:
   `--check` does, once the call is in.
3. Use the event. In the widget, `posthog.capture` takes the event's PostHog name, its `was`
   (`WidgetPostHogName`): `proactive_qualified` goes as `proactive_eligible`. Another name does not compile, and an
   event whose `was` is `null` has no PostHog name, so it cannot go through this wrapper.
4. Commit the registry and the three generated files together.

## What CI checks

`python3 contracts/events/generate.py --check`, in the `contract` job:

- the registry is sound (names, categories, emitters, types, no name read two ways);
- the generated files are what the registry gives;
- every name the widget sends is an event of the registry sent by the widget, and every widget event of the
  registry is sent somewhere in `bbc-widget/src`. A call is read in code only, never in a comment or a string, and
  its name may be on the next line.

The widget's job also runs `tsc --noEmit`, which refuses a name the contract does not know. The site's events
live in the site's repository: until its PR uses the contract, the registry lists them from PostHog (every
event of 9 Nov - 8 Dec 2026, with the props each carried).
