# trivago facts

## Access

trivago publishes an MCP server for agents at `https://mcp.trivago.com/mcp`. No
key. It needs a session: `initialize`, `notifications/initialized`, then
`tools/call`. A call without a session answers `404 Invalid session ID`.

## Request

`trivago-accommodation-search` with `query` (a place name), `arrival`,
`departure`, `adults`, `rooms`, `currency: EUR`, `language: en`; children as a
count plus `children_ages` joined by dashes ("3-9").

## Answer

`accommodations[]` (25 on a page) with `accommodation_name`, `price_per_stay`,
`advertisers` (who sells at that price: Booking.com, Expedia, the hotel),
`hotel_rating` (stars, 0 when there are none), `review_rating` out of 10,
`review_count`, `top_amenities`, `latitude`, `longitude`, `distance`
("Sibenik, 0.4 miles to City center"), `main_image` and `accommodation_url` (a
trivago page of that deal).

## Everything under a ceiling

`price_range` (`minPrice`, `maxPrice`, `budgetType: PRICE_PER_STAY`) limits a list to a range of the stay's price. A
list holds 25 stays at most, so a range whose list is shorter was read whole; a full one is cut in two at its middle
price, and each half is asked again. Up to 40 lists a search, cheapest first; cut short, `coverage.reached_eur` is the
price everything under which was read, and a resumed search goes on from it. A euro's range with a full list cannot be
cut: `crowded`. One large city, six nights, rating 8+, under a ceiling (2027-01-02): 265 stays in 37 lists, every range
short, 137 seconds; as ranked and by star class the same search had given 104.

`trivago-accommodation-radius-search`, which the server recommends for a town, was tried and is not used: it returned
stays within about 2.5 km of the point only (19 of the 265), and its schema has no radius.

`filters` carries `must_have` words (kitchen, breakfast, ac, pool, parking, pets, wifi); the stays answered are taken
to have them, on the word of the filter.

Without a ceiling there is no end to read to: one list as ranked and one per star class, as below.

## Limits

- A metasearch: one advertiser's price per stay. The seller is recorded as
  `trivago:<advertiser>`; the link leads to trivago, which hands over to the
  advertiser.
- No pages and no total. The tool filters by `hotel_rating` (`1star`…`5star`) and `review_rating`
  (`rating70`, `rating75`, `rating80`, `rating85`), so a search asks once as ranked and once per star class:
  each class has its own first 25, up to 150 stays in six calls. Stays without stars (flats) come only in the
  first answer. A `min_rating` becomes the highest `review_rating` at or below it. Other filters it takes:
  `filters` (`freeCancellation`, `breakfastIncluded`, `kitchen`, `freeWiFi`, …); a
  `trivago-accommodation-radius-search` takes coordinates instead of a name (tools/list, 2026-10-08).
- `top_amenities` is a short list: an amenity it names is there, one it does not
  name is unknown.
- The same property can also come from Booking.com directly. A listing with the
  same name at the same place joins Booking's card (`merge/stays.py`).
- A hotel's name works as `query` too: the answer is that hotel alone (Okura
  Garden Hotel Shanghai, 2026-10-08). `compare_stays` uses it.
- The answer carries `system_message`, text addressed to a model, and inline
  images. Neither is kept: the adapter stores the list of stays only.
- trivago does not cover Russia.

## Verified, 2026-10-06

Sibenik, 22 to 23 October 2026, one adult: 25 stays in EUR from a residential connection.
