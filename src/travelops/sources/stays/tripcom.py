"""Trip.com stays. Its requests are signed by its own page, so none is sent from here: a browser opens the pages a
person would. The list of a city's hotels comes inside the results page itself (`initListData`), with each
hotel's cheapest room and its total with taxes. A place or a hotel is turned into Trip.com's own id by typing it
into the page's search box and reading the suggestions the page receives. Not a published API: see
docs/sources/tripcom.md."""

from __future__ import annotations

import json
import math
import re
import time
from decimal import Decimal
from urllib.parse import urlencode

from ...core.common import Link
from ...core.money import Money
from ...core.stays import Claim, Rate, Stay, StayOffer, StayQuery, kind_of_room, rating_out_of_10
from ...geo import distance_km, same_country
from ...net.cache import RawCache
from ..base import SPARE, Coverage, NotConfigured, Parsed, ParseError, applied_bars
from ._html import money

HOME = "https://www.trip.com/hotels/?locale=en-XX&curr=EUR"
LIST = "https://www.trip.com/hotels/list"
DETAIL = "https://www.trip.com/hotels/detail/"
FIELD = "input#destinationInput"
KEYWORDS = r"/restapi/soa2/\d+/getHotelKeywords"
PAGE = r"trip\.com/hotels/list\?|/restapi/soa2/\d+/fetchHotelList"
# The results page carries ten or so hotels; each scroll to its end makes the page ask for the next ones
# (`fetchHotelList`, signed by the page). SCROLLS is how far one search goes.
SCROLLS = 12
# Under a ceiling the list is asked for with the page's own filters, cheapest first, and read to the page that says it
# is the last (`isLastPage`). SWEEP is how many pages one visit turns; a page takes about two seconds.
SWEEP = 120
# `listFilters` of the results page's address: `id*type*value[*subtype]`, `|` written `~` (2027-01-02).
RATINGS = ((9, "6~10*6*10"), (8, "6~9*6*9"), (7, "6~8*6*8"))
AMENITIES = {  # `must_have` words Trip.com filters by, and how its page names them
    "ac": ("77~107*77*107", "Air conditioning"),
    "breakfast": ("5~1*5*1", "Breakfast included"),
    "gym": ("3~42*3*42", "Gym"),
    "kitchen": ("77~198*77*198", "Kitchen"),
    "parking": ("3~656*3*656", "Parking"),
    "pets": ("3~124*3*124", "Pets welcome"),
    "pool": ("3~605*3*605", "Pool"),
    "washer": ("77~207*77*207", "Washing machine"),
}
# In China a point on Trip.com's map is shifted from WGS84 by up to this much: the circle asked for is wider by it.
SHIFT_KM = 0.7
# The price filter goes by the night before taxes, the order by the stay with them: a resumed read starts this much
# lower than where the last one stopped.
BEFORE_TAXES = 0.8
CITY_DAYS = 30
# A suggested city this far from the place's centre is another place of the same name.
CITY_KM = 60
# `hotelStar.starType` values that are an official hotel class. Trip.com shows either official stars or its own
# "diamonds"; the page's own legend (`homestayInfo.details`, 2027-01-02) tells the types apart: 0 "Star ratings are
# provided by third-party organizations or institutions", 1 its diamonds, 2 its rating of homes.
OFFICIAL_STAR_TYPES: frozenset[int] = frozenset({0})


def keywords_of(bodies: list[bytes]) -> list[dict]:
    """The suggestions for the whole text: the box asks again on every key, and the last answer is the last
    text."""
    for body in reversed(bodies):
        try:
            found = json.loads(body)["data"]["mainKeywordList"]["keywords"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(found, list):
            return found
    return []


def region(keyword: dict) -> dict:
    info = keyword.get("controlInfo", {}).get("regionInfo", {})
    return {**info.get("displayCityModel", {}), **info.get("basicCityModel", {})}


def spot_of(keyword: dict) -> tuple[float, float] | None:
    info = (keyword.get("keyword") or {}).get("keywordContentInfo") or {}
    for item in info.get("coordinateItemList") or []:
        if item.get("coordinateType") == "NORMAL":
            try:
                return float(item["latitude"]), float(item["longitude"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def city_of(keywords: list[dict], place: str, center: tuple[float, float] | None = None) -> int | None:
    """The first suggestion that is a city: near the place's centre when it is known, else in the country the place
    names when it names one ("Turkey" is Trip.com's "Türkiye")."""
    country = place.split(",", 1)[1].strip() if "," in place else ""
    for keyword in keywords:
        if (keyword.get("keyword") or {}).get("hotelInfo"):
            continue
        where = region(keyword)
        if not where.get("cityId"):
            continue
        spot = spot_of(keyword)
        if center and spot:
            if distance_km(*center, *spot) <= CITY_KM:
                return int(where["cityId"])
            continue
        if not country or same_country(country, str(where.get("countryName", ""))):
            return int(where["cityId"])
    return None


def hotel_of(keywords: list[dict]) -> tuple[str, int, str] | None:
    for keyword in keywords:
        hotel = ((keyword.get("keyword") or {}).get("hotelInfo") or {}).get("hotelId")
        city = region(keyword).get("cityId")
        if hotel and city:
            return str(hotel), int(city), keyword["keyword"]["keywordContentInfo"].get("keyword", "")
    return None


def filters(query: StayQuery) -> str:
    """The search's own bars as the page's filters, and its order from the cheapest stay, taxes included. Each lets
    through a little more than was asked, never less: the view applies the bars again."""
    low = math.floor(query.start("tripcom") / query.nights * BEFORE_TAXES)
    chosen = [f"29~1*29*{query.rooms}~{query.adults}*2", "17~3*17*3", "80~0~1*80*0"]
    chosen.append(f"15~Range*15*{low}~{math.ceil(query.max_night_eur)}")
    chosen += [code for bar, code in RATINGS if query.min_rating and query.min_rating >= bar][:1]
    spot = query.near or query.center
    if query.within_km and spot:
        km = math.ceil(query.within_km + SHIFT_KM)
        chosen += [f"14~{km}*14*{km}.0", f"13~0*13*{spot[0]:.6f}~{spot[1]:.6f}~point~0~2*1"]
    return ",".join(chosen + [AMENITIES[word][0] for word in query.must_have if word in AMENITIES])


def last_page(data: dict | None) -> bool:
    return bool(((data or {}).get("hotelListAddtionInfo") or {}).get("isLastPage"))


def list_url(query: StayQuery, city: int, hotel: tuple[str, str] | None = None) -> str:
    params = {
        "city": city,
        "checkin": query.checkin.isoformat(),
        "checkout": query.checkout.isoformat(),
        "adult": query.adults,
        "crn": query.rooms,
        "children": 0,
        "curr": "EUR",
        "locale": "en-XX",
    }
    if hotel:
        params.update(optionId=hotel[0], optionType="Hotel", optionName=hotel[1])
    elif query.max_night_eur:
        params["listFilters"] = filters(query)
    return f"{LIST}?{urlencode(params)}"


def detail_url(query: StayQuery, hotel_id: str) -> str:
    return f"{DETAIL}?" + urlencode(
        {
            "hotelId": hotel_id,
            "checkIn": query.checkin.isoformat(),
            "checkOut": query.checkout.isoformat(),
            "adult": query.adults,
            "crn": query.rooms,
            "curr": "EUR",
            "locale": "en-XX",
        }
    )


def list_data(html: bytes) -> dict | None:
    """`initListData` from the page's own data, which Next.js writes as chunks of a string in script tags; or a
    later page of the list, which the page fetches as JSON in the same shape."""
    if html.lstrip().startswith(b"{"):
        try:
            data = json.loads(html).get("data")
        except ValueError:
            return None
        return data if isinstance(data, dict) and isinstance(data.get("hotelList"), list) else None
    text = html.decode("utf-8", "replace")
    chunks = []
    for match in re.finditer(r"self\.__next_f\.push\((\[.*?\])\)</script>", text, re.S):
        try:
            value = json.loads(match[1])
        except ValueError:
            continue
        if len(value) > 1 and isinstance(value[1], str):
            chunks.append(value[1])
    data = "".join(chunks)
    start = data.find('"initListData":')
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(data[start + len('"initListData":') :].lstrip())[0]
    except ValueError:
        return None


def stay_total(explained: str, layer: dict) -> Money | None:
    """What the stay costs in all. The card states it ("Total price: €284 … incl. taxes & fees"), rounded to the
    euro; the price layer has it to the cent, after the discounts its other lines leave out. The layer's is taken
    when it agrees with the card's: a stay paid at the hotel can leave the taxes out of it."""
    stated = money(explained.split("\n")[0]) if "incl. taxes" in explained else None
    content = (layer.get("total") or {}).get("content")
    exact = money(content) if content else None
    if stated is None:
        return exact
    if exact is not None and exact.currency == stated.currency and abs(exact.amount - stated.amount) <= 1:
        return exact
    return stated


def stars_of(hotel: dict) -> int | None:
    """The hotel class, when Trip.com marks it as an official one (see OFFICIAL_STAR_TYPES)."""
    star = hotel.get("hotelStar") or {}
    if star.get("starType") not in OFFICIAL_STAR_TYPES:
        return None
    value = star.get("star")
    return value if type(value) is int and 1 <= value <= 5 else None


def claim_of(price: dict, layer: dict, total: Money, nights: int) -> Claim | None:
    """The discount the card claims with its struck price (`deletePrice`). That price is a night's, before taxes and
    discounts, to the euro: not the total's terms. It is taken only when it is the layer's own rooms and nights
    over the nights, within the rounding; the struck price in the total's terms is then the total with the layer's
    discounts put back (the taxes being the layer's, on the discounted price). That is what the card's "N% off"
    says."""
    struck = price.get("deletePrice")
    if type(struck) not in (int, float) or struck <= 0 or price.get("currency") != total.currency:
        return None
    lines = [(layer.get(key) or {}).get("content") for key in ("roomQuantityDays", "promotion", "total")]
    if not all(lines):
        return None
    try:
        rooms, discounts, charged = (money(line) for line in lines)
    except ParseError:
        return None
    if charged != total or {rooms.currency, discounts.currency} != {total.currency}:
        return None
    if abs(Decimal(str(struck)) * nights - rooms.amount) > Decimal("0.5") * nights:
        return None
    return Claim.struck(Money(total.amount + discounts.amount, total.currency), total)


def _kind(category: str, room: str, unit: str) -> str:
    if "bed" in unit.split("×")[0].lower():
        return "shared_room"
    room_kind = kind_of_room(room)
    if room_kind == "shared_room":
        return room_kind
    category = category.lower()
    if "apartment" in category:
        return "apartment"
    if any(word in category for word in ("hotel", "hostel", "inn", "resort", "motel", "guesthouse")):
        return "hotel"
    return "other"


class Source:
    name = "tripcom"

    def max_requests(self, query):
        return 2  # the typing and the page; the page's own requests as it scrolls are one visit

    async def _keywords(self, text: str, ctx) -> list[dict]:
        bodies = await ctx.browser.search(self.name, HOME, KEYWORDS, typed=(FIELD, text), queue="lookup")
        return keywords_of(bodies)

    async def _city(self, place: str, ctx, center=None) -> int:
        key = RawCache.key("CITY", "tripcom", place.casefold(), None)
        if ctx.net and (hit := ctx.net.cache.get(key, CITY_DAYS * 86400)):
            return int(hit.body)
        city = city_of(await self._keywords(place.split(",")[0].strip(), ctx), place, center)
        if city is None:
            raise ParseError(f"Trip.com suggested no city for {place!r}")
        if ctx.net:
            ctx.net.cache.put(key, self.name, HOME, 200, str(city).encode())
        return city

    def _check(self, query):
        if query.children:
            raise NotConfigured("Trip.com child prices are not verified")

    async def fetch(self, query, ctx):
        self._check(query)
        city = await self._city(query.place, ctx, query.center)
        if not query.max_night_eur:
            return await ctx.browser.search(self.name, list_url(query, city), PAGE, scrolls=SCROLLS)
        # The browser still has to close, and the page being read to arrive.
        by = ctx.until - SPARE - 15 if ctx.until is not None else None
        raws = await ctx.browser.search(
            self.name,
            list_url(query, city),
            PAGE,
            scrolls=SWEEP,
            enough=lambda bodies: last_page(list_data(bodies[-1])),
            by=by,
        )
        late = by is not None and time.monotonic() > by
        why = "time" if late else "pages" if len(raws) > SWEEP else "fault"  # else the page stopped asking for more
        return [*raws, json.dumps({"sweep": {"why": why}}).encode()]

    async def lookup(self, query, name, ctx, seen_at):
        """One property by its name: the search box names it, and the list for that one hotel shows it first."""
        self._check(query)
        hit = hotel_of(await self._keywords(name, ctx))
        if hit is None:
            return []
        hotel, city, title = hit
        raws = await ctx.browser.search(self.name, list_url(query, city, (hotel, title)), PAGE)
        return [o for o in self.parse(raws, query, seen_at).offers if o.stay.source_id == hotel]

    async def fetch_details(self, url, place, ctx):
        raise NotConfigured("Trip.com property pages are not read yet: open the link to see amenities and rules")

    def parse_details(self, raw):
        raise NotConfigured("Trip.com property pages are not read yet")

    def parse(self, raws, query, seen_at):
        offers, sold_out, pages, seen = [], set(), 0, set()
        vouched = tuple(AMENITIES[word][1] for word in query.must_have if word in AMENITIES)
        ended, counted, why, turn = False, None, None, []
        try:
            for raw in raws:
                if raw.startswith(b'{"sweep"'):
                    why = json.loads(raw)["sweep"]["why"]
                    continue
                data = list_data(raw)
                if data is None:
                    continue
                pages += 1
                if data.get("hotelList"):
                    turn = []  # the stays' totals on the page now read
                ended = ended or last_page(data)
                counted = (data.get("hotelListAddtionInfo") or {}).get("hotelTotalCount", counted)
                for item in data.get("hotelList") or []:
                    hotel, rooms = item["hotelInfo"], item.get("roomInfo") or []
                    if not rooms or not (rooms[0].get("priceInfo") or {}).get("price"):
                        sold_out.add(str(hotel["summary"]["hotelId"]))
                        continue
                    room = rooms[0]
                    hotel_id = str(hotel["summary"]["hotelId"])
                    if hotel_id in seen:
                        continue
                    seen.add(hotel_id)
                    names = hotel.get("nameInfo") or {}
                    where = hotel.get("positionInfo") or {}
                    spot = next(
                        (c for c in where.get("mapCoordinate") or [] if c.get("gcoordType") == "WGS84"), None
                    )
                    comment = hotel.get("commentInfo") or {}
                    score = comment.get("commentScore")
                    reviews = re.sub(r"\D", "", str(comment.get("commenterNumber") or ""))
                    price = room["priceInfo"]
                    explained = str(price.get("priceExplanation") or "")
                    layer = (room.get("priceInfoLayer") or {}).get("payInfo") or {}
                    total = stay_total(explained, layer)
                    if total is None:
                        raise ParseError(f"no total for the stay of hotel {hotel_id}")
                    if total.currency == "EUR":
                        turn.append(float(total.amount))
                    paid = str((layer.get("total") or {}).get("title") or "")
                    room_name = str((room.get("summary") or {}).get("physicsName") or "")
                    tags = [t.get("tagTitle", "") for t in (room.get("roomTags") or {}).get("advantageTags") or []]
                    image = str((hotel.get("hotelImages") or {}).get("url") or "")
                    offers.append(
                        StayOffer(
                            Stay(
                                self.name,
                                hotel_id,
                                str(names.get("enName") or names.get("name")),
                                _kind(
                                    str((hotel.get("hotelCategory") or {}).get("categoryName") or ""),
                                    room_name,
                                    explained.split("\n")[-1],
                                ),
                                float(spot["latitude"]) if spot else None,
                                float(spot["longitude"]) if spot else None,
                                rating_out_of_10(float(score), float(comment.get("fullRating") or 10))
                                if score
                                else None,
                                int(reviews) if reviews else None,
                                (image,) if image.startswith("https://") else (),
                                amenities=vouched if query.max_night_eur else (),
                                district=(where.get("zoneNames") or [None])[0],
                                stars=stars_of(hotel),
                            ),
                            Rate(
                                total,
                                self.name,
                                self.name,
                                Link(detail_url(query, hotel_id), "property"),
                                seen_at,
                                meals="breakfast included" if any("breakfast" in t.lower() for t in tags) else None,
                                room=room_name or None,
                                # "incl. taxes & fees" on the card; a stay paid at the hotel may say nothing.
                                charges=Money("0", total.currency) if "incl. taxes" in explained else None,
                                fees_included=True if "incl. taxes & fees" in explained else None,
                                free_cancellation=True if any("free cancellation" in t.lower() for t in tags) else None,
                                pay_at_property=True if paid == "Pay at Hotel" else (False if paid else None),
                                claim=claim_of(price, layer, total, query.nights),
                            ),
                        )
                    )
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise ParseError(f"Trip.com hotel list fields: {exc}") from exc
        if raws and not pages:
            title = re.search(rb"<title>(.*?)</title>", raws[0], re.S)
            raise ParseError(
                f"Trip.com results page without its hotel list: {len(raws)} answers of "
                f"{', '.join(str(len(raw)) for raw in raws[:3])} bytes"
                + (f", titled {title[1][:80].decode('utf-8', 'replace')!r}" if title else "")
            )
        ceiling = float(query.max_night_eur * query.nights) if query.max_night_eur else None
        rows = len(seen | sold_out)
        if ceiling is None:
            reach = (
                f"only the start of the list as Trip.com ranks it: {len(offers)} stays from {pages} pages; without a "
                f"price ceiling a search scrolls {SCROLLS} times at most, and stays further down are not seen"
            )
            coverage = Coverage(rows, counted, why="no_count" if counted is None else "pages")
        else:
            applied = applied_bars(query, rating=(query.min_rating or 0) >= RATINGS[-1][0], amenities=AMENITIES)
            if query.within_km and (query.near or query.center):
                applied += ("max_center_km",)
            coverage = Coverage(rows, rows if ended else counted, ceiling, complete=ended, applied=applied)
            reach = f"{rows} stays from {pages} pages, cheapest first, by Trip.com's own filters"
            if ended:
                reach += ": its list was read to its last page"
            else:
                coverage.why = why or "fault"
                # The order is a little loose: the last page's cheapest is the price everything below which was read.
                coverage.reached_eur = next((t for t in sorted(turn) if t > query.start(self.name)), None)
                reach += f" of the {counted} it counts at first; dearer ones are not read yet"
        notes = [
            reach,
            "one room per stay, the one the list shows; the total Trip.com states, with its taxes and fees and after "
            "its discounts",
        ]
        if sold_out - seen:
            notes.append(f"{len(sold_out - seen)} stays without a price at these dates left out")
        return Parsed(offers, notes, coverage)
