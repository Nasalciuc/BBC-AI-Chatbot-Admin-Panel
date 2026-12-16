# Event codes in `sequence_from_start`

Decoded from the HogQL of the PostHog endpoint `bbc_gen3_full_visits` (project 348558): the `multiIf` that builds `tok`.
`gen3_features.encode_event` and `gen3_tracker.js` `encodeEvent` implement it rule for rule.
`tests/test_encode_event.py` checks 54 cases, and the PostHog parity tests check it on real events.

A token is `code:seconds`. The seconds count from the visit's start, its first event on a `businessclass` host, of any
kind, a code or none (in the browser-clock export, the first of the UUIDv7 events, the site's own `gen3_*` left out):
that event is at 0, and an earlier event on another host does not move it, so a businessclass event five seconds after
one elsewhere is at 0, not 5 (CodeRabbit #321). They are rounded to tenths, with ties to even as ClickHouse does.
The server-time export (PostHog endpoint versions 1 and 2) takes the time from PostHog `timestamp`. The browser-clock export takes it from the event's UUIDv7 id. An event with an empty code is not a token.

## Codes from properties

| Code | Event | Rule |
|---|---|---|
| `Fe` `Fp` `Fn` `Fo` `Fd` `Ft` `Fx` | `quote_field_focus` | `F` + the letter of `field`: email `e`, phone `p`, name `n`, origin `o`, destination `d`, dates `t`, anything else (or missing) `x` |
| `Cf` | `$autocapture`, `$event_type` = change | `elements_chain` contains `form.qf` (a field of the quote form) |
| `Co` | `$autocapture`, `$event_type` = change | any other change |
| `B` | `$autocapture`, `$event_type` = submit | a form submit |
| `W` | `$autocapture`, any other type | `elements_chain` contains `bbc-widget` (chat widget); checked first |
| `K` | `$autocapture`, any other type | `elements_chain` contains `form.qf` (a click in the quote form) |
| `Y` | `$autocapture`, any other type | any other click |
| `I…` | `quote_form_invalid` | `I`, then `0` if `empty_press` is `true`, then `e`/`p`/`n` if `fields` mentions email/phone/name, then `t` if it mentions origin, destination or date. Examples: `Iepn`, `I0epnt`, `It` |
| `P` + letter | `proactive_shown` | `P` + the first character of `trigger`, e.g. `Pk` (kayak), `Pa`, `Pf`, `Pq`, `Pr`, `Ps`. An empty `trigger` (`""`) → `P` alone, a token kept with the event, and so does one whose first character is no letter or digit of ASCII (a space, a dash, `é`): the service's token pattern takes letters and digits alone, and refused the whole sequence for a `P ` (CodeRabbit #321, round 46; none of the 29,548 `proactive_shown` events of 1 Sep - 14 Dec 2026 has such a trigger). No `trigger`, absent or `null` → no token (the export's explicit null check, `if(properties.trigger IS NULL, '', …)`; `concat` alone reads a missing value as `''` and would give `P`) |

## One code per event

| Code | Event | Code | Event |
|---|---|---|---|
| `V` | `$pageview` | `q` | `quote_form_opened` |
| `L` | `$pageleave` | `w` | `quote_window_opened` |
| `X` | `$rageclick` | `G` | `quote_window_closed` |
| `T` | `trip_prefilled` | `S` | `quote_form_submitting` |
| `s` | `search_submitted` | `D` | `quote_form_submitted` |
| `N` | `quote_price_seen`, `quote_trip_price_shown` | `Z` | `quote_form_failed` |
| `J` | `offer_popup_shown` | `U` | `quote_unfinished_sent` |
| `Q` | `proactive_dismissed` | `h` | `chat_channel_opened` |
| `A` | `proactive_card_aside` | `H` | `chat_channel_given` |
| `E` | `proactive_engaged` | `M` | `chat_message_sent` |
| `R` | `proactive_row_step` | `O` | `contact_clicked` |

## Not tokens

These events still count in the visit. They can be the visit's first event (start, device, entry URL). Both exports also count them in `t_exit_s`.
They get no code. Examples are `$web_vitals`, `$identify`, `$exception`, `proactive_eligible`, `proactive_quiet`,
`proactive_pill_shown`, `proactive_card_back`, `chat_channel_typed`, `chat_closed`, `offer_popup_closed`,
`home_section_viewed` and `link_destination_matched`. The browser-clock export also leaves out every `gen3_*` event (the site's scoring log).

## How the model uses them

- `D`, `U`, `H` and `O` are the outcomes: a sent form, a partial email, a chat contact and a contact click. They define the label and eligibility; they are never features.
- The features count the 40 most frequent other codes (`frozen_vocab.json` → `dyn_codes`). They also use `n_tok`, `n_distinct`, `t_since_last`, `n_last10`, `reached_cs` (any `Fe`/`Fp`/`Fn`), `any_F` and `any_card` (any `P…`).
- `Cf` comes in bursts of about 8 within 30 ms at page load (programmatic changes), and its meaning shifted on 26 Nov and 8 Dec. So `live_safe` leaves `n_Cf` and `n_Co` out.
