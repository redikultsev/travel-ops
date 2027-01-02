# travel-ops

Search live flight, stay, train and bus prices from one command or from an MCP-compatible agent. travel-ops asks nine
flight sources, five stay sources and three for trains and buses, merges the same itinerary or property across them,
and returns each price in its original currency with its seller, link and the time it was seen. Every result also says
which sources answered, which did not and why, so a missing price is never mistaken for an absent one.

It only reads. It does not book, open a checkout, create accounts, or handle passenger or payment details. The one
sign-in is optional: Booking.com can run under your own account, in a window where you sign in yourself
([details](#your-own-booking-sign-in)).

## Quick start

You need [uv](https://docs.astral.sh/uv/) and Google Chrome (only Booking.com needs Chrome: it hands its anti-bot token
to nothing else). uv brings Python 3.12.

```bash
git clone <repository-url>
cd travel-ops
./install.sh
```

The installer downloads the browsers, creates `profile.yml` and runs `travelops doctor`, which starts both browsers
and names the fix for anything missing. On a bare Linux server the browsers also need system libraries and Chrome comes
as a package, both as root:

```bash
uv run playwright install-deps firefox
uv run playwright install --with-deps chrome
```

Replace the placeholder airports in `profile.yml` with your own, then search:

```bash
uv run travelops flights AMS LIS 2027-03-13 --return 2027-03-15
```

A search first says how long it will take: sources are asked slowly on purpose, so expect minutes. The result looks
like this (the flight, prices and link here are invented):

```text
Expected wait: about 3 minutes of request spacing, done by about 14:32; server response time is additional.

1. AMS → LIS | 190 min door to door
Return: 195 min door to door
outbound: XX123 AMS 2027-03-13T07:10 → LIS 2027-03-13T09:20
inbound: XX124 LIS 2027-03-15T18:05 → AMS 2027-03-15T22:20
Best: 96.4 EUR | kiwi | economy
Checked bags: none (no_checked_bag); carry-on: True; tickets: one
Seen: 2026-11-05T14:30:12+00:00; refundable: unknown
ticket: https://example.com/offer/1

Shown the 15 cheapest of 212 cards; --limit N or --limit all for more.

Conversion rates: 2026-11-05
kiwi: ok — 64 offers; 1 requests
kupibilet: blocked — refused the request; resting until 15:00; 1 requests
```

## Use with an agent

The repository is ready for agents: `.mcp.json` registers the server for Claude Code and other clients that read that
file, `.codex/config.toml` does the same for Codex once you trust the repository, and `AGENTS.md` with `modes/` tells
the agent how to search and how to report. Start your agent in this folder and ask:

- "Lisbon, 13 to 15 March, two adults, from Amsterdam. What is there?"
- "Only evening flights, with a checked bag."
- "Stays in the very centre under 300 EUR, no hostels."
- "Tell me if the flight gets 10% cheaper."

To use it from any folder, register the server with an absolute path. For Claude Code:

```bash
claude mcp add --scope user travel-ops -- uv --directory /path/to/travel-ops run travelops mcp
```

Other clients take the same command in their own configuration. Outside this folder the agent gets the server's short
instructions but not `AGENTS.md` and `modes/`: point it at them if your client allows it.

Over HTTP, `travelops mcp --http` answers at `/mcp` on `127.0.0.1:8765`: one POST per tool call, JSON in and out, no
session. It has no authentication, so keep it where only the intended client can reach it. One search takes at most 500
seconds there (`--answer-within SECONDS`, 0 for no limit), because clients give a call ten minutes: Airbnb and Booking then
hand over the pages they have read, and a source with nothing yet is a `timeout` that `resume_search` asks again.

### Tools

| Purpose | Tools |
| --- | --- |
| Search | `search_trip`, `search_flights`, `search_stays`, `search_ground` |
| Look again, with no request to any site | `refine_flights`, `refine_stays`, `refine_ground`, `flight_schedule` |
| Ask the sources that did not answer | `resume_search` |
| Look closer at stays | `stay_details`, `compare_stays`, `compare_stay_searches`, `stay_photos` |
| Places and sources | `airports_near`, `sources` |
| Price watches | `watch_price`, `watches`, `watch_alerts`, `stop_watch` |
| What was chosen and paid; maintenance | `record_outcome`, `journal_review`, `reparse_run` |

`search_trip` answers a request such as "Lisbon, 13 to 15 March" in one call: it finds the place, picks the airports
that serve it, and searches flights there and back and stays for the same dates.

To see exactly what an agent receives:

```bash
uv run python scripts/call_tool.py --list
uv run python scripts/call_tool.py airports_near '{"place": "Porto", "country": "Portugal"}'
```

## Your profile

`profile.yml` holds what a search would otherwise have to ask: home airports, currency, party, cabin, and the bars every
view starts from. `profile.example.yml` lists every field with a comment. Without a profile the defaults are one adult,
economy, EUR, at most one stop, and stays rated 8 or more.

`profile.yml` and `data/` are ignored by Git. travel-ops finds them from any folder it starts in:
`TRAVELOPS_HOME` when set, else the checkout the package runs from, else `~/.travelops`. `travelops doctor` prints which
home, profile and data directory are in use.

## Use from the command line

```bash
uv run travelops trip AMS Lisbon 2027-03-13 2027-03-15 --country Portugal   # flights and stays together
uv run travelops flights AMS LIS 2027-03-13 --flex 1 --sources aviasales,kiwi
uv run travelops stays Lisbon 2027-03-13 2027-03-15 --max-total 300 --must-have washer,kitchen
uv run travelops ground Porto Lisbon 2027-03-14 --modes train,bus --adults 2
uv run travelops airports Porto --country Portugal
uv run travelops sources                                                    # request spacing, and who is resting
```

`travelops <command> --help` lists every option. Output is the 15 cheapest cards with a count of the rest; `--limit N`
changes that. `--json` prints the 30 cheapest in full and every other card as one short line, `--limit all` gives every
card in full. A long search asks for confirmation first; `--yes` skips that.

### Working with a search you already made

Every search is kept for 7 days under a `search_id`, and the same search within 30 minutes is answered from memory
when an agent asks (the command line always asks the sites for new prices).

```bash
uv run travelops refine f1a2b3c4 --max-stops 0 --checked-bag --sort duration   # or --filters '{"max_stops": 0}'
uv run travelops resume f1a2b3c4
```

`refine` is another view of a kept search, answered at once with no request to any site. Each filter reports how many
offers it hid, and separately how many it hid only because the source does not say. `resume` asks again only the
sources that did not answer, after their `retry_after` when they have one, and merges them into the same search.

### Long runs and many searches

```bash
uv run travelops flights AMS LIS 2027-03-13 --return 2027-03-15 --out ams-lis.json
uv run travelops batch searches.yml
```

`--out FILE` (flights, stays, ground, trip, refine, resume) replaces the file only when the JSON is complete and prints
one summary line. Stopped by Ctrl-C or SIGTERM, a search writes what arrived, marked `PARTIAL`, with the missing sources
as `unfinished`. Killed outright, it still has every answer under its `search_id`.

`batch` runs a YAML or JSON list one search at a time under one request limiter, and checks every entry before the
first search. `arguments` are what the search tool of that kind takes:

```yaml
- kind: flights          # flights, stays, ground or trip
  arguments: {origin: AMS, destination: LIS, depart: 2027-03-13, return_date: 2027-03-15}
  out: out/ams-lis.json  # relative to this file
  limit: 30              # cards in full; optional
- kind: stays
  arguments: {place: Lisbon, checkin: 2027-03-13, checkout: 2027-03-15}
  out: out/lisbon.json
```

Processes that share a data directory share the request budgets too: the command says so on stderr and the result
carries `shared_budgets`.

## Watching prices

A watch is a saved search that runs again on its own and alerts when the cheapest offer passing its filters falls. An
agent saves one with `watch_price`; the command line does the same:

```bash
uv run travelops watch add flights '{"origin": "AMS", "destination": "LIS", "depart": "2027-03-13", "return_date": "2027-03-15"}' --filters '{"max_stops": 0}' --drop 5 --every 6
uv run travelops watch list
uv run travelops watch run
```

Nothing runs unless you schedule it: `watch run` checks what is due and exits, so call it from cron or a systemd timer,
or keep it running with `--every-minutes 30`.

- **Limits.** Checks are at least three hours apart, at most twenty watches are active, and a watch ends on its departure
  or check-in day.
- **Alerts.** A watch alerts when the price is `--drop` percent below the price it last told you, or first reaches
  `--below`.
- **Collecting.** Alerts wait until `watch_alerts` or `travelops watch alerts` collects them, and each is given out once.
  A collector that must not lose one across a restart looks with `take=false`, stores them, then marks them with `upto`,
  the last `alert_id` it stored.
- **Pushing.** Set `TRAVELOPS_NOTIFY_URL` to POST each alert as plain text (an [ntfy](https://ntfy.sh) topic URL works as
  is), or `TRAVELOPS_NOTIFY_COMMAND` to pipe each, as JSON, into a command.

## Your own Booking sign-in

```bash
uv run travelops login booking
```

A Chrome window opens on Booking's sign-in page, in a profile of travel-ops' own (`data/profiles/booking`, readable by
you only). Sign in there yourself, then quit that Chrome. travel-ops never sees or keeps your password. Its Booking
searches on this machine then run in that profile, so the prices are your member prices: each rate is marked
`signed_in`, with its `deals` (such as Genius) and the struck price in `site_claims`.

When the sign-in ends, Booking's status is `signed_out` and you sign in again: it does not fall back to anonymous
prices. Delete the profile directory to search anonymously.

## Sources

| Source | `--sources` | Covers | How it is read |
| --- | --- | --- | --- |
| [Aviasales](docs/sources/aviasales.md) | `aviasales` | Flights; prices of every selling agency | Browser session and HTTP |
| [Tutu](docs/sources/tutu.md) | `tutu` | Flights | Tutu's read-only MCP server |
| [OneTwoTrip](docs/sources/onetwotrip.md) | `onetwotrip` | Flights | HTTP |
| [Kupibilet](docs/sources/kupibilet.md) | `kupibilet` | Flights | HTTP |
| [Wildberries Travel](docs/sources/wildberries.md) | `wildberries` | Flights | Browser session and HTTP |
| [Kiwi.com](docs/sources/kiwi.md) | `kiwi` | Flights; prices in EUR, sold outside Russia | Kiwi's public MCP server |
| [Skiplagged](docs/sources/skiplagged.md) | `skiplagged` | Flights; up to 200 itineraries a route, hidden-city fares left out | Its public MCP server |
| [Google Flights](docs/sources/google.md) | `google` | Flights worldwide | Its public search page, no API (see its terms) |
| [Trip.com](docs/sources/tripcom.md) | `tripcom` | Flights in Asia and worldwide; round trips with the return each fare is priced with | A browser opens its results page |
| [Booking.com](docs/sources/booking.md) | `booking` | Stays | Browser session and HTTP |
| [Airbnb](docs/sources/airbnb.md) | `airbnb` | Stays; prices before taxes | HTTP |
| [trivago](docs/sources/trivago.md) | `trivago` | Stays; one advertiser's price per stay | trivago's public MCP server |
| [Trip.com](docs/sources/tripcom.md) | `tripcom` | Stays in Asia and worldwide, one room per hotel; under a price ceiling everything its own filters let through | A browser opens its results page; from some addresses a human passes its check once |
| [Google Hotels](docs/sources/googlehotels.md) | `googlehotels` | Stays; about 70 hotels a search, every seller's price in `compare_stays` | The call its own page makes |
| [Tutu](docs/sources/tutu-ground.md) | `tutu` | Trains and buses; Russia and the CIS, some international buses | Tutu's read-only MCP server |
| [12Go](docs/sources/12go.md) | `12go` | Trains, buses, ferries; Turkey, China, south-east Asia, parts of the Balkans | 12Go's public MCP server |
| [FlixBus](docs/sources/flixbus.md) | `flixbus` | Buses and trains; Europe and North America, partner carriers included | FlixBus's shop JSON |

Sites may limit or block automated requests. Each source has its own request spacing, from 3 to 20 seconds, and a refusal
rests it for between 30 minutes and a day, with no automatic retry. Keep to personal volume and respect each site's
terms. Do not get around blocks with proxies.

## When a source does not answer

Only `empty` means there is nothing for these dates. A price missing from one seller says nothing about another.

| Status | Meaning | What to do |
| --- | --- | --- |
| `blocked` | The site refused, or the source is resting after a refusal | Wait for `retry_after`, then `resume`; when the reason names `human_check`, pass the site's check yourself through your agent |
| `throttled` | travel-ops' own request budget ran out; the site did not refuse | `resume` later |
| `timeout` | No answer in time | `resume` |
| `unreachable` | No connection was made | Check the network, VPN or proxy |
| `unparsed` | The site answered in a shape the engine does not know: its prices are unknown, not absent | `travelops repair scan` |
| `failed` | An engine error, rejected arguments, or the site's own server error | Read the reason; `travelops repair scan` |
| `not_configured` | The query is outside what the source is verified for, such as a place it does not know | Use another source |
| `unfinished` | The search was cut short before this source answered | `resume` |
| `signed_out` | Your Booking sign-in ended | `travelops login booking` |

For the browsers and the setup, run `uv run travelops doctor`. `--live` adds one real search per source, which spends
request budget.

## Run in a container

The `Dockerfile` builds both browsers into one image (about 5 GB, most of it Camoufox) and runs the MCP server over HTTP
as a user without root. The profile is mounted, the data lives on a volume:

```bash
docker build -t travel-ops .
docker run -d --name travel-ops -v travel-data:/data -v "$PWD/profile.yml:/app/profile.yml:ro" --shm-size 1g travel-ops
docker run -d --name travel-watch -v travel-data:/data -v "$PWD/profile.yml:/app/profile.yml:ro" --shm-size 1g \
  travel-ops travelops watch run --every-minutes 30
```

For an agent in another container, `compose.yml` runs the server on that container's network: set `TRAVEL_NETWORK` and
`TRAVEL_PROFILE` in `.env`, then `docker compose up -d --build`.

The server has no authentication: publish the port nowhere, and put the container on a network whose only other member
is the client that may call it. Set `TRAVELOPS_CHROME_SANDBOX=1` where the container allows Chrome's sandbox.

Both browsers are pinned in the `Dockerfile`: Google Chrome by version and SHA256 (`CHROME_VERSION`, `CHROME_SHA256`),
Camoufox by release (`CAMOUFOX_VERSION`). Rebuild monthly: take `Version` and `SHA256` from
`https://dl.google.com/linux/chrome/deb/dists/stable/main/binary-amd64/Packages` and the current release from
`python -m camoufox list`, move the pins, and build with `--no-cache`. Google keeps only recent Chrome packages, so an old
pin stops building.

Camoufox looks up the exit address in a GeoIP base in the user's cache folder (`~/.cache/camoufox/geoip`) and downloads a
new one, about 55 MB, when its data is over a week old. Keep that folder writable and GitHub reachable; when the download
fails, the old base serves another day.

## Environment variables

| Variable | Effect |
| --- | --- |
| `TRAVELOPS_HOME` | Where `profile.yml` and `data/` live |
| `TRAVELOPS_DATA` | Moves the data alone |
| `TRAVELOPS_NOTIFY_URL` | POST each price alert to this URL |
| `TRAVELOPS_NOTIFY_COMMAND` | Pipe each price alert, as JSON, into this command |
| `TRAVELOPS_CHROME_SANDBOX` | `1` turns on Chrome's sandbox |
| `TRAVELOPS_CLAUDE` | The `claude` executable for `travelops repair` |
| `TRAVELOPS_REPLAY`, `TRAVELOPS_REPLAY_MINUTES`, `TRAVELOPS_TRACE` | Offline agent checks: see [evals/README.md](evals/README.md) |

## Checking how it works

Every search, source run, view and tool call is kept in `data/journal.sqlite`, with each source's answer as its parser
read it (answers for 30 days, the rest for 400). Nothing leaves the machine.

```bash
uv run travelops review             # the last 7 days against the 28 before: alerts, sources, quality, prices, use
uv run travelops reparse --failed   # every unparsed or failed run of the week through today's parsers, no network
uv run travelops replay --failed    # the same runs played again from their recorded answers, fetch included
uv run travelops repair scan        # one ticket per break; `repair run` gives one to an agent, gated
uv run travelops outcome booked "TP1234 13 Mar" --search-id f1abcd --seller kupibilet \
  --quoted 214.50 --quoted-currency EUR --paid 214.50 --paid-currency EUR
```

- [docs/observability.md](docs/observability.md): what is recorded and measured, and which alerts it raises.
- [docs/repair.md](docs/repair.md): tickets, the gates on an agent's patch, and what cannot be repaired this way.
- [evals/README.md](evals/README.md): recorded conversations replayed offline. `travelops eval` checks an agent's answers
  mechanically: every price and link must come from a tool result, a follow-up must not spend a search, every source must
  be reported.

## Development

```bash
uv run pytest -q
```

Tests are offline by default and send nothing to travel sites. Live checks are marked `live` and spend the same persistent
request budgets as real searches: run one by hand when you mean to, never in a loop or concurrently.

Recordings in `tests/fixtures/`, `evals/scenarios/` and the examples in `docs/sources/` use stand-in places and airports,
replaced after recording: a route they name is not necessarily the route that was asked. Nothing personal goes into this
repository: see the last paragraph of [AGENTS.md](AGENTS.md).

| Where | What |
| --- | --- |
| [CONTEXT.md](CONTEXT.md) | The words the code is written in: kind, search, view, card, offer, watch |
| [AGENTS.md](AGENTS.md), `modes/` | How an agent uses the tools and reports results |
| `src/travelops/cli.py`, `mcp.py` | The two ways in |
| `src/travelops/kinds.py` | Everything that differs between flights, stays and ground |
| `src/travelops/sources/` | One module per source: `fetch` goes to the network, `parse` never does |
| `src/travelops/net/` | Browsers, the HTTP client, the cache and the request limiter |
| [docs/sources/](docs/sources/) | What is known about each site: requests, fields, limits |
| [docs/geo.md](docs/geo.md) | How a place name becomes airports and a centre |
| `scripts/record.py` | Record one source's answer as a test fixture |
| `scripts/update_airports.py` | Refresh the list of airports with scheduled flights |

## License

MIT, see [LICENSE](LICENSE). [NOTICE](NOTICE) lists the projects this one adapts code from and the data it credits.
