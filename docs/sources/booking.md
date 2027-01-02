# Booking.com facts

## Sources and attribution

Session and HTML mapping ideas come from Suzzzzik's MIT fare-scraper `stays.py`
(https://github.com/Suzzzzik/fare-scraper/blob/main/stays.py), supplemented by
two supplied research notes. Copyright (c) 2026 Suzzzzik.
The adapter header and NOTICE retain this attribution. No login or official
partner API is required for this scraping path.

## Session and request

A Playwright Chromium visit obtains the `aws-waf-token` cookie, which is reused
with the same address and user agent via curl_cffi impersonating Chrome.
The browser and HTTP calls share the persistent source budget. The search page
is `https://www.booking.com/searchresults.html`; parameters are `ss` (place),
`checkin`, `checkout` (ISO), `group_adults`, `no_rooms`, `group_children`,
`selected_currency: EUR`, and `order: price`. Send English Accept-Language.
Children go as `group_children` plus one `age` parameter per child. Booking prices a
child by age, so a query with children but without every age is not configured.

Booking ignores `offset` over HTTP (verified again 2026-10-08: offsets 25 and 50 returned the same 25
properties; and 2026-11-01, signed in: offset 25 gave the first page's 25 again, though the page's own state holds a
`pagination` of 25 rows that its scripts page through). A search therefore walks up the price: with `order=price` and `nflt=price=EUR-<low>-<high>-1`
(nightly, EUR), each page asks for the cheapest at or above a little under the last card's night of the page
before (98%: the filter may round; a property seen twice is merged). The last card, not the dearest: Booking's
order is not strictly by the price it shows (a card at 439 EUR stood among ones up to 403 under a 45-a-night
filter, 2026-10-10); a step that would reach the ceiling while Booking still counts more closes in by halves
instead. Stepping from the page's middle night read fewer in more pages (61 in seven against 67 in four). It
stops when Booking counts no more for the
filters, or after ten pages: a page is full when it shows fewer than Booking counts, whatever its size. `<high>`
is 10000 when no ceiling is asked.

**Under a ceiling.** With `max_total` the walk goes on to its end, at most eleven pages: with the session that is
one window of Booking's budget (12 in 10 minutes), so a walk never waits for the next window, and one that met a
window other searches had spent stops there and keeps what it read, rather than lose it all to the run's deadline.
When it stops short, `coverage.why` says why: `pages` (as many as one search may send), `budget`, `ceiling` (closed
in on it while Booking still counted more), `end` (read to the end, but some counted show a price above the
ceiling), `fault` or `stray`; the note suggests a narrower search where one would read it all. The result's `coverage`
sets the properties read whose price passes the ceiling against Booking's count for the filters. The filter goes
by another price than the card shows: of 61 properties a walk under 45 a night saw, 43 showed a price under
405 EUR for the nine nights. Only those count as read, so Booking is called complete late, never early, and the
note gives both numbers.
Ljubljana, 13–22 October, two adults, rating 8+, under 400 EUR (2026-10-10): 67 read of 75 counted, four pages;
not complete, and said so. A proof of completeness was tried and did not hold: the price cut into bands, each
read whole against its own count, met pages of 25, 20 or 15 cards for the same search, cards outside the band
(112 different properties where Booking counted 75), and an order loose enough that a first page started at 27
EUR a night with 21 to be found later. Twenty pages in fourteen minutes still fell short. Booking gives no
complete list under a ceiling at our pace; the gap is stated instead.

Each page says how many properties pass its filters ("604 properties found"); the first page's count is the
total for the search, so the result says how many of them were seen and that the rest are dearer. A
`min_rating` becomes `review_score=90|80|70|60`, rounded down (8.4 asks for 8+). Shanghai, 1–30 December, one
adult, 2026-10-08: rating 8+ hotels, 604; rating 8+ under EUR 60 a night, 293. A `distance=` filter was answered
with HTTP 502 twice and is not used: the view filters by distance.

## HTML fields

`data-testid=property-card` marks result cards. Within a card, `title` is the
property name and `price-and-discounted-price` is the quoted total for the query's
entire stay and party. `review-score` contains an English Scored N value on the
0–10 scale and a review-count label when supplied. `recommended-units` contains
the room heading. A `https://www.booking.com/hotel/...` href identifies the
property. Retain that path and add checkin, checkout, group_adults, no_rooms,
and group_children to the returned property URL. Do not make checkout URLs.

The first result-card image src is the preview photo. Return that URL; do not
request galleries or download photos. Coordinates are absent from the documented
card mapping; retain null when unavailable rather than inventing a location.
Cancellation and meals are reported only when explicit card text establishes
them (for example Breakfast included). Free cancellation without a cutoff does
not establish a date: keep `free_cancel_until` null. Do not invent amenities.
Absent rating, review count, or photo is unknown and must be visible as such.
Missing a price on a nonempty card is a parse error, never a fabricated zero.

## Blocks, empties, and budget

202 or `x-amzn-waf-action: challenge` means a WAF refusal. A short Challenge body
is also a block. Real HTML may include WAF scripts, so the word challenge in a
large otherwise-valid page is insufficient by itself. 405 CAPTCHA, 403, 429, and
451 are blocks. No CAPTCHA solving, account creation, proxy fallback, or retry
after the first refusal during implementation. A genuine 200 search page with
no property cards is empty; an unrelated HTML shell is unparsed.

Use at least 10 seconds plus up to 3 seconds positive jitter per physical
request, at most 12 in 600 seconds (one search can use eleven of them), and quarantine 24 hours after a WAF refusal.
Browser readiness is bounded; a browser that cannot obtain a session is blocked.

## Browser and request identity

The WAF token is minted in the installed Google Chrome (Playwright `channel="chrome"`,
headless, context locale en-GB) on the search URL itself; the bundled Chromium never received
it. The token arrives in under a second. The browser's own page loses the query and shows no
results, so it serves only to mint the cookie. The search pages are then fetched over HTTP with
those cookies, Chrome impersonation and `accept-language: en-GB`. Do not send the headless
browser's user-agent: with it Booking answered 200 with a page that had no results. The token
is short-lived: a saved session is reused for at most four minutes. Its age is checked when a request's turn has come,
not when it joins the line: our own spacing and budget can hold a request for minutes, and a token that grew old in the
line is answered with a challenge, which rests Booking for a day.

## Recorded response check

One Ljubljana search for two adults, 2026-11-14 to 2026-11-16, returned 25 cards on the
unfiltered page and 61 distinct properties over the four price bands. The fixture keeps the
first six cards of the unfiltered page, without tracking query strings. The first is
Rooms for rent "SARA": EUR 45 for the stay, scored 9.0 from 252 reviews, Twin Room.

## One property by name

Typing a hotel's name as `ss` does not find it: the page shows the whole city by price
(Okura Garden Hotel Shanghai was not among 28 cards, 2026-10-08). The search box's own
suggestions do: `POST https://accommodations.booking.com/autocomplete.json` with
`{"query": <name, city>, "language": "en-gb", "size": 5}` and the session's cookies answers
`results[]` with `dest_id`, `dest_type` (`hotel` for a property), `label`, `label1`,
`latitude` and `longitude`. The search page with `dest_id` and `dest_type=hotel` then shows
that property's card first, followed by others nearby; its card is read as any other. The
suggestion waits in its own line (`booking/lookup`), the page in Booking's. `compare_stays`
uses it. Verified 2026-10-08: Okura Garden Hotel Shanghai, 1–30 December, one adult —
EUR 4,829 plus EUR 802 taxes, Executive Room with breakfast.

## Amenity filters

A `must_have` word Booking can filter by goes into `nflt` beside the price: washer `roomfacility=34`, kitchen
`roomfacility=45`, balcony `roomfacility=17`, parking `hotelfacility=2`, wifi `hotelfacility=107`, pool
`hotelfacility=433`, pets `stay_type=1`. The ids and names are Booking's own: its page states each filter option as
`"urlId":"roomfacility=34"` with its name ("Washing machine"), and the filters it applied with `"selected":true`.
Only a filter the page shows applied vouches for its cards: they carry Booking's name for it as an amenity, and the
view's `must_have` passes them without a property page. One city, rating 8+, under a nightly ceiling, 2026-11-01:
235 properties, 149 with a washing machine. A word without a known filter is not sent; the note
says so, and its stays pass the view only once `stay_details` read their pages.

## The user's own sign-in

`travelops login booking` opens a plain Google Chrome (not one Playwright drives: Google refuses its own sign-in in
a browser under automation, "This browser or app may not be secure", 2026-11-01) on a profile of travel-ops' own,
`data/profiles/booking`, at `https://account.booking.com/sign-in`. The user signs in there; nothing is typed by
travel-ops. Chrome is started with a mock keychain and a basic password store, as Playwright starts it, so the
searches' headless Chrome reads the same cookies. A marker file in the profile says the sign-in was made, and from
then on every Booking session is earned in that profile and kept apart from anonymous ones (`booking+signed-in@…`).

A signed-in page carries the member's menu (`data-testid="header-profile"`); a page with cards and without it means
the sign-in ended, and the run is `signed_out` with no offers rather than anonymous prices. A member's card shows its
price before the discount beside the price ("Original price € 159. Current price € 144.") and, where the discount is
Genius, the badge `data-testid="genius-badge"` ("Genius discounts available at this property"); a named deal such as
"Late Escape Deal" is `property-card-deal`. The rate keeps `signed_in`, the struck price as the site's claim, and
`deals` ("Genius", and the deal named). A badge without a struck price is no deal on that rate. One signed-in
search, 2026-11-01: 15 of the first 25 cards had a struck price, 9 % to 35 % off.
