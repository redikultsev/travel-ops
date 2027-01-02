# Trip.com

## Access

No published API, and the search requests are signed by the page itself (`token`, `w-payload-source`,
`x-ctx-fvpc`, `x-ctx-wclient-req`, made per request by its JavaScript). They are not forged here. Instead a
browser (Camoufox) opens the results page as a person would, and the flight list the page receives from
`/restapi/soa2/27015/FlightListSearchSSE` is read. No key and no captcha on 2026-10-07 from a residential connection.
One page is one request of the source: twenty seconds apart, an hour's rest after a refusal.

**A flight inside mainland China** is sent on to another page (`/chinaflights/ShowFareFirst`), whose list comes from
`/restapi/soa2/27015/FlightListSearch`: one JSON object instead of a stream, whole rather than 25 at a time (78 of 78 on
one route), with the same itineraries, policies and `shortPolicyId`. Until 2027-01-02 only the stream was waited for, so
every such route was called `blocked` and rested Trip.com for an hour, its stays too, though nobody had refused.

**The human check.** From a server's address `https://www.trip.com/hotels/` was sent to
`verify.trip.com/static/tripVerify.html` ("Select icons in the correct order", 2027-01-02) while the flight pages
answered. It is not solved and not worked around: the run is `blocked` and the source rests for an hour. The human can
pass it: `human_check` opens the page again and returns its picture, `human_check_answer` repeats their taps on it, and
once the site lets them through that browser's cookies and identity are kept in `data/visitors/tripcom@…` and used by
the later searches, and the rest ends. A page that makes
no search and shows no check is `unparsed`: the site changed, and there is no reason to rest it.

## Request

`https://www.trip.com/flights/showfarefirst?dcity=beg&acity=ist&ddate=2026-11-14&triptype=ow&class=y&quantity=1&locale=en-XX&curr=EUR`
— lower-case IATA codes, class `y`/`s`/`c`/`f`, `quantity` the adults.

## Answer

A stream of `data:` frames; the one with `itineraryList` holds up to 25 itineraries. Each has `journeyList`
(sections with `flightInfo.flightNo`, airports and local times without a zone) and `policies`: the price
(`price.adult.totalPrice`, taxes included, and `totalPrice`, the party's sum rounded) and tags
(`FREE_CARRY_ON_BAGGAGE`, `FREE_CHECKED_BAGGAGE`). Only these and the currency are kept; the rest of the answer
names the visitor's session and the server's logs.

## Prices and limits

- Round trips: the page (`triptype=rt&rdate=…`) lists the outbound flights at a round-trip price, and the returns
  appear only once one is chosen. Each fare's `shortPolicyId` names the flights it is priced with in its tail
  after the last `^`: per flight `{leg:2}{segment:2}{days:2}{digit}{code:2}{from}{to}{3 digits}{code:2}{length}
  {number}`, e.g. `0201040SI ISTLJU 040RD 5 JP423` — leg 2 (back), four days after the first departure, IST to
  LJU, JP423. Times are not in it, so the itinerary is partial: it is completed from another source's same
  flights on the same days, and left out and counted otherwise. LJU–IST 14 to 18 November (2026-10-08): 18 of
  25 fares completed; JP1106 JP1424 out and JP423 back 152.33 EUR, where Kupibilet's cheapest was 202.14.
- The price is one adult's ticket with taxes times the adults: two adults cost 311.84 EUR where one ticket is
  155.92 (round trip page, 2026-10-07). Children's fares are not verified: a party with children is not
  configured.
- A checked bag is stated only when the fare includes one; otherwise it is unknown, not none. Its weight is in
  the tag's text (`extendInfo`: "Checked baggage: 23 kg").
- A fare tagged `PACKAGE_FLAG` "Multi-booking" (most round trips inside China) or "Self-Transfer Package" is sold as
  separate bookings: `tickets` is 2. Trip.com does not say that a fare is one ticket, so the others stay unknown.
- Journeys with a train or bus section are left out and counted.
- A browser per route: about half a minute, and heavier than an HTTP source.

## Verified, 2026-10-07

Ljubljana to Istanbul, 14 November, one adult: 25 itineraries from 82.64 EUR (Air Slovenia), one page.

## Checked against the page, 2026-10-09

Round trip 14–18 November: the page listed 22 outbound flights at 195, 198, 245, 245, 325, 373, 373 and 393 EUR
for the first eight; the source read the same flights at 194.74, 197.98, 244.75, 244.75, 324.64, 372.55, 372.55
and 392.13 (the page rounds up). The cheapest outbound's return on the page, AJet SAW 12:30, is the VF113 its
fare names. Some fares are real but strange: LH1411 LH1304 out with RO262 RO9213 back at 2,888.69 EUR. Stays: five
hotels of the Istanbul list matched the page in total, room, breakfast, free cancellation, score, reviews and
district.

## Stays

The same rule: nothing signed is sent from here.

- **Where.** A place or a hotel becomes Trip.com's id through the page's own search box: the browser types the
  text into `input#destinationInput` on `https://www.trip.com/hotels/`, and the page asks
  `/restapi/soa2/34951/getHotelKeywords` (signed by the page). Each suggestion has `keyword.hotelInfo.hotelId` for
  a hotel and `controlInfo.regionInfo.basicCityModel.cityId` for its city. The city taken is the first suggestion
  within 60 km of the place's centre (`keywordContentInfo.coordinateItemList`, type `NORMAL`); without a centre,
  the first in the country named, by any of its names (Trip.com writes "Türkiye"). A city's id is kept for a
  month; the typing waits in its own line (`tripcom/lookup`).
- **Request.** `https://www.trip.com/hotels/list?city=2&checkin=2026-12-01&checkout=2026-12-30&adult=1&crn=1&children=0&curr=EUR&locale=en-XX`
  — `adult` the adults and `crn` the rooms; the page reports them back as filter `29` (`rooms|adults`). Adding
  `optionId=<hotelId>&optionType=Hotel&optionName=<name>` shows that one hotel. `searchWord=`, `keyword=` and
  `cityName=` were ignored on 2026-10-08 (the page showed Shanghai), so a place needs its id.
- **Answer.** The results page carries its list itself: Next.js writes it as string chunks
  (`self.__next_f.push([1, "..."])`), and `initListData.hotelList` holds about ten hotels. Each has `nameInfo`,
  `hotelCategory`, `commentInfo` (score out of `fullRating`, review count as text), `positionInfo.mapCoordinate`
  (BD09, GCJ-02 and WGS84 — only WGS84 is kept: in China the others are shifted by hundreds of metres) and one
  room, `roomInfo[0]`, with `priceInfoLayer.payInfo`: the rooms and nights before taxes and discounts, `payTax`,
  often `promotion` (the discounts, two thirds of Istanbul's hotels on 2026-10-08) and `total`. The total kept is
  `total`, to the cent, when it agrees within a euro with the card's `priceExplanation` ("Total price: €284 …
  incl. taxes & fees"), else the card's: a stay paid at the hotel showed €816 in `total` with `payTax` empty and
  €906 with taxes on the card. A room priced per bed says `1 bed ×` and is a dormitory.
- **Pages.** Scrolling to the end of the list makes the page ask `/restapi/soa2/34951/fetchHotelList` for the
  next twelve or so, signed by the page, in the same shape as `initListData`. Only a scroll to the very end
  asks (a wheel alone did not): nine scrolls gave 124 hotels for Shanghai. The browser scrolls up to twelve
  times, stopping when the list stops growing.
- **Count and end** (2027-01-02). `hotelListAddtionInfo` has `hotelTotalCount` and `isLastPage`. The count is
  not the list's length until the end: one that began with 102 ended with `isLastPage` and 55, the 55 that were read.
  Only `isLastPage` is taken as proof that everything was read.
- **Filters** (2027-01-02). The page writes them into its address as `listFilters`, comma-separated
  `id*type*value[*subtype]` with `|` written `~`, and takes them from there:
  `17~3*17*3` cheapest first, taxes included (see the order below); `15~Range*15*0~40` the price of a night before taxes;
  `6~10*6*10`, `6~9*6*9`, `6~8*6*8` a rating of 9+, 8+, 7+ ; `14~5*14*5.0` within 5 km (any whole number is taken)
  of `13~0*13*LAT~LON~point~0~2*1`, any point, or of the town's centre without it. Amenities are
  `must_have` words (`AMENITIES` in the adapter); two of them narrow the list as both, not as either
  (washer 121, kitchen 57, both 49). Under a ceiling a search asks with all of these and turns pages to the last one,
  two or three seconds each.
- **Order, count and slices** (2027-01-02). "Lowest price" holds only within a page of ten: pages of one list ran
  47–93, 96–177, 111–226, and on its 38th page the list started over at 86. So how far a read came cannot be told from
  the prices. The first count holds every hotel whose price the site has not checked yet: 899 at first, 601 at the
  end. The price filter takes a hotel when any of its rooms falls in the range, so slices of the price overlap, and
  reading by them took longer than the whole. The list is therefore read in one visit, to its last page; one too long
  for that says so, names no price it came to, and is made shorter by a smaller circle, a lower ceiling or a higher
  rating.
- **Silence.** The page asks for more only when its end comes into view: one scrolled down before the last page was
  drawn asks for nothing more. The browser then steps back and comes to the end again, four times at most.
- **Map points in China** are shifted by some hundreds of metres against WGS84, so the circle asked for is wider by
  0.7 km and the view measures again.
- **Stars.** The page's own legend (`homestayInfo.details`) tells `starType` apart: 0 stars by a third party, 1 its own
  diamonds, 2 its rating of homes. Only 0 is kept.
- **Limits.** Without a ceiling the list is ranked Trip.com's way and only its start is read; one room per hotel, the
  one the list shows. Children are not verified.
- **Verified, 2027-01-02.** A town in China, six nights, one adult, a ceiling, 8+ and a circle: 598 stays from 61
  pages in 165 seconds, read to the last page.
- **Verified, 2026-10-08.** Shanghai, 1–30 December, one adult: Orange Hotel (Shanghai Bund South Zhongshan
  Road) €1,777.14 + €106.61 taxes = €1,883.75. Okura Garden Hotel Shanghai by its id: €3,053 with taxes.
  Istanbul, 14–18 November, two adults: 124 hotels from 10 pages; the cheapest €136.38 in all.

## Not possible: Skyscanner

Probed the same way on 2026-10-07: the first answer held two itineraries at 699 EUR, and the next request of the
same search was refused by PerimeterX (`{"reason":"blocked"}`) with a "person or robot" captcha. Captchas are not
solved here, so Skyscanner is not a source.
