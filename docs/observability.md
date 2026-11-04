# Observability

travel-ops keeps a journal of what it did (`data/journal.sqlite`, `src/travelops/journal.py`) and reads it back
with `travelops review` or the `journal_review` tool (`src/travelops/review.py`). It is local: nothing is sent
anywhere. This page lists what is recorded, what is measured from it, which alerts it raises, and how an agent
repairs a source from it without asking the site again.

## What is recorded

| Table | One row per | Holds |
|---|---|---|
| `searches` | search sent to the sources | kind, query, sources, currency, caller (`cli:…`, `mcp:…`), code version, duration, cards, offers, cheapest, how it stopped, and a summary: each source's offers and the share of None per field, impossible offers, outliers, cards on several sources and their spread, each card's cheapest price by source |
| `runs` | source × date × route | status, reason, notes, offers, requests, seconds, `retry_after`, its query, what its requests met (answer codes, cache hits, browser pages, seconds waited for our own spacing), and its tape: the keys in `raw.sqlite` of every answer it was served, HTTP and browser pages, in order |
| `answers` | run that fetched something | the answer as the source's parser reads it, with the query: kept 30 days. Not scrubbed: a fixture made from it goes through `scrub.py` first |
| `reuses` | search answered from memory | when, by whom |
| `views` | view of a search (search tools and `refine_*`) | filters asked, cards shown and passing, what each filter hid, `hidden_unknown`, price age, stale |
| `tools` | MCP tool call or CLI command | arguments, milliseconds, outcome (ok, needs_confirmation, the error's type), search id |
| `outcomes` | what the human chose, booked or rejected | seller, source, the price quoted and the price paid at the payment step, the search's age then |

Events are kept 400 days, so the same season a year later is a baseline.

## What is measured

Sources (per source, in the window and in the baseline before it):
- success rate: (ok + empty) / runs where the site was asked; `not_configured` is left out;
- refused rate (blocked + throttled), broken rate (unparsed + failed), timeout and unreachable rates;
- latency p50 and p95; requests, requests per run, offers per request; answer codes; cache hits; browser
  pages; seconds waited for our own spacing;
- offers per ok run (median), against the baseline;
- budget: the most requests in one of the source's own budget windows, against the window's size.

Quality (per source):
- share of None per field (link, baggage, tickets, cabin, refundable, price basis, cancellation, meals, room,
  coordinates, rating, reviews, distance, photos), weighted by offers, against the baseline;
- impossible offers (a price of nothing, a rating off the scale, a flight that lands before it leaves);
- outliers: a source's cheapest for a card, within one fare group or price basis, under a third (`outliers`) or
  over three times (`outliers_high`) the middle of three sources or more there, the first twenty kept with their
  card in the summary's `far_off`; the summary's `prices_alike` holds those cheapest prices by group or basis;
- cards several sources sell, and how far apart their cheapest prices are.

Price accuracy:
- the same search made again: each card's cheapest price by source the second time against the first; risen
  means up by more than 2 % and by more than 4 units of its currency (Skyscanner's tolerance for a booked price);
- what was paid against what was quoted, from outcomes;
- bookings at a source whose runs in that search did not end ok: travel-ops said nothing where the human bought.

Use:
- per tool: calls, errors by type, p50 and p95 milliseconds;
- searches by kind and caller, answered from memory and its share, the same question searched anew within half
  an hour, searches stopped, unfinished, sharing budgets, places that were ambiguous; search duration;
- views per search, views where nothing passed, stale views, price age at a view;
- filters asked, what each hid, what was hidden only because a source does not say;
- searches that asked for confirmation and how many were confirmed;
- requests per booking (the tool's look-to-book).

Watches: active, never checked, overdue (no check for twice the interval), alerts waiting and the oldest.

## Alerts

One person's searches are too few for rates per hour to mean anything (Google SRE workbook, alerting on
low-traffic services), so the rules count runs:

- `parser_broke`: a source unparsed or failed after five runs that were ok or empty;
- `answers_shrank`: two ok runs with under a quarter of the source's usual offers;
- `refused_twice`: two refusals (blocked, throttled) in a row, `throttled_twice` when both were our own
  budget; `refused_more`: a refused rate at least 20 % and
  twice the baseline;
- `impossible_offers`; `field_stopped`: a field's share of None up by 0.3 or more against the baseline (20
  offers at least); `links_missing`: more than 5 % of offers without a link;
- `prices_rose_when_seen_again`: more than 10 % of at least 20 prices seen again rose;
- `paid_above_quote`; `booked_where_travelops_saw_nothing`;
- `budget_nearly_spent`: 80 % of a source's window; `watches_not_running`.

Silent breaks end ok, with prices that look plausible and are wrong. These rules only say where to look, each
with its `evidence` (search ids, run ids, card keys, prices); the check is a person setting the card against the
site.

Prices are set side by side only like for like: a flight's fares within one fare group (one cabin, one answer
about the checked bag), a stay's rates of one price basis (a total is never set against a price before taxes or
not stated), and of each source only its cheapest there, so a dearer room is not a far-off price.

- `prices_far_off`: three prices or more, or prices in two searches, under a third or over three times the middle
  of three sources or more for the same product;
- `source_diverges`: in three searches or more, a source's cheapest prices, set against two other sources or
  more for the same product, sit at their median more than 15 % from the others' middle (a price before a
  discount, for one traveller);
- `answers_dropped`: two runs or more of a source with no offers whose notes say it dropped what it could not read
  or what answers another question (`without their return flights`, `may have changed the page`, `fly elsewhere
  than asked`, `could not be read`, `unreadable`); offers rightly left out (sold out, a train leg, a hidden-city
  fare, a stop short of the destination) do not count;
- `empty_where_others_found`: a source empty in two searches where two other sources or more found offers, on a
  route (airports, place or towns) it found offers for in another search: a source that sells only some routes is
  not empty where it does not sell.

Searches kept before `far_off` and `prices_alike` were recorded, and runs kept before their query was, raise no
`prices_far_off`, `source_diverges` or `empty_where_others_found`.

The thresholds are starting points, not taken from any source.

## Causes

Each failure in `review` carries a `cause`, read from its status and the words of its reason, and a `key`, the
same for one break across its runs (source, cause, and the reason without links, quoted values, routes, ids and
numbers). `site`: an answer code that is not a result (`returned HTTP 503`), Google's cookie consent or
unusual-traffic (`/sorry/`) page, an anti-bot check, a refusal, every `blocked` run. `budget`: `throttled`, our own
request budget. `network`: `unreachable` or `timeout`. `config`: `not_configured`. `ours`: a `failed` run that
says "our bug" or names a Python exception, or any other failure that is not the site's. `shape`: an `unparsed`
answer that is not the site's doing. Only `ours` and `shape` are for a repair; the others are listed and wait for
the site, the budget or the network.

## Repairing from the journal

`travelops review` lists every unparsed or failed run with `travelops reparse <run>` when its answer was kept.
A repair goes:

1. `travelops review --json`: read `alerts` and `failures`; repair the `ours` and `shape` causes, one `key` at a
   time.
2. `travelops reparse <run>`: the answer through today's parser, as it fails.
3. Make a test fixture from that answer (trimmed to what the test needs), fix the parser, run `uv run pytest`.
4. `travelops reparse --failed`: every broken run of the window again; `FIXED` marks those that parse now.
5. Leave the change for the user: no commit, no push, no live search.

`travelops replay <run>` goes further than `reparse`: it plays the run's fetch again against an offline client
that serves the answers on its tape from `data/raw.sqlite` (by key, or by address for a request that carries a
fresh id or the time), with the clock at the run's time, then parses, and names the status a live run would get.
So a run that broke inside its fetch (a consent page, an answer of the wrong shape before parsing) is replayed
too. `raw.sqlite` keeps 30 days from an answer's last use, as the journal keeps answers, gives the space of what
it prunes back to the disk as it prunes (a file from before is rewritten once on opening, a few seconds a
gigabyte), and is readable by its owner only. A run from before
tapes were kept falls back to `reparse`.

A run without a kept answer cannot be replayed by `reparse`: a timeout before any answer, an answer over 20 MB, one older than
30 days, or a failure inside the source's own fetch (Booking's and Airbnb's price walks raise there). It needs a
live search, which only a person starts. Booking and Airbnb also read in `parse` what their `fetch` decided (the
pages walked, the ceiling, the site's count): a replay of theirs gives the offers, but its coverage and notes can
differ from the run's.

The journal file is readable by its owner only; it uses SQLite's WAL mode and waits at most a second for another
process, and a journal that cannot be opened is left out rather than stopping a search.
