# The campaign feed for the marketing team (5 Dec 2026)

What the chat brought, campaign by campaign, for the marketing team's campaign monitoring. There are two parts:

- **What we have:** the results of a window of days, read whenever their system asks.
- **What comes:** every new event, posted to them as it happens. The same events can also be read page by page.

Code: `bbc-chatbot-api/app/api/marketing.py`, `bbc-chatbot-api/app/services/marketing_feed.py`. No migration.

**Never sent:** the chat's name, e-mail and phone fields (the e-mail and phone are used only to tell whether a chat holds one), the visitor's IP address (it is not read), or anything a visitor wrote in the chat. Attribution values come from the visit's link and are filtered as below; the filter's limits are stated there. A landing page travels as its path, without its query. A referrer travels as its host name, read the way a browser reads it (percent-decoded, in lower case). A host that is an IP address in any spelling a browser reads as one (dotted, a single number, hex or octal parts, IPv6) travels as `null`, since it names no site and could be the visitor's own; so does a host with characters no host name has. The click ids (`gclid`, `gbraid`, `wbraid`, `msclkid`, `fbclid`, `kayak_click_id`, `oppref`) travel in the events, each only when the visit's link had it (`gbraid` and `wbraid` are Google's where it sets no `gclid`, on Apple devices and in apps; `oppref` is ChatGPT's ad click; these three since 21 Dec 2026), so a lead can be tied to its ad click in the ad platforms. The counts carry no click ids. A campaign tag, a card name or a landing path that carries an e-mail address or a phone travels as `null` (a phone: a `+` and 7 or more digits, or 7 or more digits in groups such as `(212) 555-0100`; also when percent-encoded, up to five times; a value still changing after five decodings travels as `null` whatever it holds). A bare run of digits passes, since campaign ids are bare numbers. The tags are the ones in the ad links and the paths are pages of our own sites, which carry no visitor data; a name typed into a hand-made link cannot be told from a word and is not caught.

## Settings (Railway, the API service)

| Variable | What it does | Empty |
|---|---|---|
| `MARKETING_API_KEY` | The key their system sends as `X-API-Key` | Both endpoints answer 503 |
| `MARKETING_WEBHOOK_URL` | Where the events are posted. Must be `https` | Nothing is posted |
| `MARKETING_WEBHOOK_SECRET` | The key the posts are signed with (HMAC-SHA256), shared with them | Nothing is posted |
| `MARKETING_WEBHOOK` | Flag (`app_settings.flags` or environment), off at merge | Nothing is posted |

## Auth and limits

Every request needs the header `X-API-Key: <MARKETING_API_KEY>`, which is compared in constant time.

| Case | Answer |
|---|---|
| Key missing or wrong | 401 |
| No key set on our side | 503 |
| More than 120 requests a minute from one address | 429 |
| A bad argument | 400, with what is wrong |
| A read that failed on our side | 503, and the same request can be repeated |

A partial total is never sent.

## `GET /api/integration/marketing/campaigns`

What the chats started in a window of days became. One row per day, site, source, medium and campaign.

| Parameter | Default | |
|---|---|---|
| `from` | 6 days before `to` | `YYYY-MM-DD` |
| `to` | today | `YYYY-MM-DD`, included |
| `tz` | `UTC` | IANA zone the days are counted in (`America/New_York`) |

The window is at most 92 days. An answer is cached for 60 seconds.

```json
{
  "from": "2026-12-01", "to": "2026-12-04", "tz": "America/New_York",
  "generated_at": "2026-12-05T10:00:00Z", "complete": true,
  "rows": [
    {"date": "2026-12-04", "site": "bbc", "source": "kayak", "medium": "cpc", "campaign": "cfmob",
     "chats": 3, "wrote": 1, "contacts": 2, "confirmed": 1, "in_crm": 1}
  ],
  "totals": {"chats": 3, "wrote": 1, "contacts": 2, "confirmed": 1, "in_crm": 1}
}
```

**Grouping:**
- `site` is `bbc` (Buy Business Class) or `bct` (Business Class Tickets).
- `source` and `medium` are the chat's `utm_source` and `utm_medium`, in lower case.
- `campaign` is `utm_campaign` as written.
- `null` means the visit carried none.

**Counts:**

| Field | What it counts |
|---|---|
| `chats` | Chats started that day |
| `wrote` | Chats where the visitor wrote at least once (`null` on a database without the activity clock) |
| `contacts` | Chats that hold an e-mail or a phone |
| `confirmed` | Chats where the client said yes to the summary of their request |
| `in_crm` | Chats whose lead reached the CRM, whenever it got there |

A day counts the chats that started on it up to 2 minutes ago (a chat still being written is counted on a later read), and what came of them up to now. So a day's counts can still grow after the day is over: what a chat became is counted on the day it started, whenever it happened, and `in_crm` can grow even after the chat is over (a lead can reach the CRM later).

`complete` is false while the window's last day is not over.

## The events

| `type` | When | `at` |
|---|---|---|
| `chat.started` | A chat starts | When it started |
| `contact.left` | A chat first holds an e-mail or a phone (only chats with a contact left since 3 Dec 2026) | That moment |
| `lead.in_crm` | The chat's lead reaches the CRM | That moment |

```json
{
  "id": "lead.in_crm:4218",
  "type": "lead.in_crm",
  "at": "2026-12-04T15:20:00Z",
  "chat_number": 4218,
  "chat_started_at": "2026-12-04T15:00:00Z",
  "site": "bbc",
  "device": "Phone",
  "attribution": {"source": "kayak", "medium": "cpc", "campaign": "cfmob", "content": null, "term": null,
                  "landing_path": "/flights/london", "referrer_host": "www.kayak.com", "card": "kayak"},
  "click_ids": {"gclid": "Cj0K…"},
  "trip": {"origin": "JFK", "destination": "LHR", "cabin": "business", "trip_type": "round_trip", "passengers": 2}
}
```

**Fields:**

| Field | |
|---|---|
| `id` | `<type>:<chat_number>`, the same however many times the event is sent. Use it to drop copies. |
| `device` | `Phone`, `Tablet`, `Computer` or `Unknown` |
| `card` | The card the chat opened from, if any |
| `trip` | Only on `lead.in_crm`. `null` on the other events. |

An event is read 2 minutes after its moment. A write commits a little after the moment it carries, and this delay leaves it time to in normal operation; a write that commits later than that is not guaranteed to be seen (see below).

### `GET /api/integration/marketing/events`

| Parameter | Default | |
|---|---|---|
| `cursor` | — | `next_cursor` of the previous page |
| `since` | an hour ago | With no cursor: start here (ISO 8601) |
| `types` | all | Comma-separated, from the three above |
| `limit` | 100 | 1 to 500 |

```json
{"events": [ … oldest first … ], "next_cursor": "eyJ…", "more": false}
```

To read every event:
1. Keep `next_cursor` and send it back on the next request.
2. While `more` is true, there is another page now.
3. Once `more` is false, ask again later with the same cursor.

A cursor never expires. A request that failed can be repeated with the same cursor. A cursor does not go back: an event whose write committed more than 2 minutes after its moment is behind it and is not read. A reader who wants those can read again from a `since` half an hour back from time to time and drop the copies by `id`; one that commits later still is missed, as by the webhook.

### The webhook (`POST` to `MARKETING_WEBHOOK_URL`)

Every minute, while the flag is on and the address and secret are set, the new events are posted as a batch of up to 100:

```
POST <MARKETING_WEBHOOK_URL>
Content-Type: application/json
X-BBC-Timestamp: 1764928800
X-BBC-Signature: sha256=<hex HMAC-SHA256(MARKETING_WEBHOOK_SECRET, "<X-BBC-Timestamp>." + raw body)>

{"events": [ … oldest first … ]}
```

**On the receiver's side:**
- Check the signature against the raw body, and refuse a timestamp more than 5 minutes off.
- Answer 2xx once the batch is stored.

**On ours:**
- A post not answered with 2xx within 10 seconds is posted again, with the same events, on the next run.
- Redirects are not followed.
- Delivery is at least once: two copies can arrive, for example during a deploy. Drop the second copy by `id`.
- Where the posting stands is kept in Redis (`marketing:webhook:cursor`). If that key is lost, the posting starts again an hour back, and the copies are dropped the same way. A new start is written only while the key is still empty (or still holds the unreadable value it replaces), so two processes running at once during a deploy cannot overwrite each other's start; the second goes on from the first one's. A run takes a lock in Redis (`marketing:webhook:lock`, at most 5 minutes), and a run that finds it taken skips that minute. So one run posts at a time, except after a run that takes longer than 5 minutes: its lock expires, the next run can start while it is still posting, and both can post the same events (dropped by `id`). Once its lock is gone, that run never moves the cursor: every write checks the lock is still its own (`webhook_lock_lost` counts it). Every later move of the cursor is also written only while the key still holds what that run read: a run that finds it moved by another stops and leaves it as it is.
- Each run also reads the 30 minutes behind where the posting stands and posts what never went, before the posting moves on (more than 500 such events: the rest go on the next runs, and the posting waits for them). After a restart this can reach up to 30 minutes before the hour-back start. What it catches: an event whose write committed after its moment had already been passed. What was posted is remembered in Redis (`marketing:webhook:sent:<type>`, one per type, by each event's moment, for as long as that type's replay can still reach it, however long the type stays without new events), so the replay does not post it again. If Redis refuses that record while it answers the rest, each refusal is counted (`webhook_redis_failed`) and each run posts again what went unrecorded, for as long as it lies within those 30 minutes (copies, dropped by `id`); while that is more than 500 events, the posting does not move on until the record can be written again. The replay reads up to 5,000 events of each type in those 30 minutes, far beyond the traffic; a run that fills that cap is counted (`webhook_replay_capped`, once per type and run that fills it, not per event missed) and what lies past the cap is not caught. Neither is a write that commits more than 30 minutes after its moment. So the webhook posts at least once every event it selects, but it does not guarantee that every event is selected. A full guarantee needs a design decision (an ordered-by-commit source, which a plain sequence id is not), outside this feed.

## `GET /health/detail` (operations only)

This needs the operations credential or a signed-in owner; the public `/health` says only `ok`. Its `marketing` block counts:
- The reads, the reads that failed, and the requests refused (no key, wrong key, rate limit, bad argument).
- The events skipped (a chat that could no longer be read).
- The webhook's runs, posts, events, failed posts, failed reads and Redis failures.
- The webhook's last success and last error, whether the webhook is on, and whether it is configured.
