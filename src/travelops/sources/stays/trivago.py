"""trivago through its public MCP server (https://mcp.trivago.com/mcp): no key. A metasearch: each stay comes with
the price of one advertiser (Expedia, Booking.com, the hotel itself), so the seller is that advertiser and the
link leads to trivago's page of the deal. The server also sends text addressed to a model; it is not passed on."""

from __future__ import annotations

import json
import math
import re
from statistics import median

from ...core.common import Link
from ...core.stays import Rate, Stay, StayOffer
from .._mcp import Server
from ...net.client import Blocked
from ..base import Coverage, NotConfigured, Parsed, ParseError, applied_bars, budget_spent
from ._html import money

URL = "https://mcp.trivago.com/mcp"
# One answer holds 25 stays and the tool has no pages. Asking once as is and once per star class reaches more of
# them: each star class has its own first 25. Stays without stars (flats) come only in the first answer.
STARS = ("1star", "2star", "3star", "4star", "5star")
# Both searches take a price range for the whole stay. A list shorter than LIST holds everything in its range, so a range
# whose list is full is cut in two at its middle price until every list is short: then all trivago has for the place
# was read, although it gives no total. The search around a point, which trivago recommends for a town, sees only some
# 2.5 km of it (19 stays under a ceiling where the town by its name had over 137, up to 59 km out; 2027-01-02), so the
# town is asked for by its name.
SEARCH = "trivago-accommodation-search"
LIST = 25
SWEEP = 40  # lists of one search: with the handshake, under one window of the budget
TYPICAL = 20
AMENITIES = {  # `must_have` words trivago filters by, and how its cards name them
    "ac": ("airConditioning", "Air conditioning"),
    "breakfast": ("breakfastIncluded", "Breakfast"),
    "kitchen": ("kitchen", "Kitchen"),
    "parking": ("parking", "Parking"),
    "pets": ("petFriendly", "Pets allowed"),
    "pool": ("pool", "Pool"),
    "wifi": ("freeWiFi", "WiFi"),
}
WHY = {
    "pages": f"one search reads at most {SWEEP} lists",
    "budget": "our own request budget for trivago (45 in 10 minutes) ran out",
    "time": "partial results: the time for one answer ran out",
    "refused": "trivago refused a list after these",
    "fault": "trivago did not answer for a price range",
    "crowded": "one price range of a euro holds more stays than a list shows",
}
RATINGS = ((8.5, "rating85"), (8.0, "rating80"), (7.5, "rating75"), (7.0, "rating70"))


class Source:
    name = "trivago"

    def __init__(self) -> None:
        self.server = Server(self.name, URL)

    def max_requests(self, query):
        return 2 + (SWEEP if query.max_night_eur else len(STARS) + 1)

    def typical_requests(self, query):
        return 2 + (TYPICAL if query.max_night_eur else len(STARS) + 1)

    async def fetch(self, query, ctx, every_star: bool = True):
        if query.max_night_eur and every_star:
            return await self._sweep(query, ctx)
        arguments = self._arguments(query, query=query.place)
        raws = []
        for star in (None, *(STARS if every_star else ())):
            asked = dict(arguments, hotel_rating={star: True}) if star else arguments
            try:
                raws.append(json.dumps({"accommodations": await self._list(ctx, SEARCH, asked)}).encode())
            except ParseError:
                if star is None:
                    raise
                continue  # a star class it will not answer for costs that class only
        return raws

    async def _list(self, ctx, tool: str, arguments: dict) -> list:
        payload = await self.server.call(ctx, tool, arguments)
        if not isinstance(payload, dict):
            raise ParseError("trivago answered without a search result")
        # Only the list of stays is kept: `system_message` is the server talking to a model.
        found = payload.get("accommodations")
        if found is not None and not isinstance(found, list):
            raise ParseError("trivago's accommodations are not a list")
        return found or []

    async def _sweep(self, query, ctx) -> list[bytes]:
        """Every stay of the place under the ceiling, price range by price range from the cheapest. Each raw answer says which
        range it is; the last raw says how the sweep ended."""
        start = int(query.start(self.name))
        top = math.ceil(query.max_night_eur * query.nights)
        arguments = self._arguments(query, query=query.place)
        raws, ranges, why, reached = [], [(start, top)], None, None
        while ranges:
            low, high = ranges.pop(0)
            if raws and (len(raws) >= SWEEP or budget_spent(ctx, self.name)):
                why, reached = "pages" if len(raws) >= SWEEP else "budget", low
                break
            bounds = {"budgetType": "PRICE_PER_STAY", "minPrice": low or None, "maxPrice": high}
            asked = dict(arguments, price_range={k: v for k, v in bounds.items() if v is not None})
            try:
                found = await ctx.in_time(self._list(ctx, SEARCH, asked))
            except (TimeoutError, Blocked, ParseError) as exc:
                if not raws:
                    raise
                why = "time" if isinstance(exc, TimeoutError) else "refused" if isinstance(exc, Blocked) else "fault"
                reached = low
                break
            raws.append(json.dumps({"accommodations": found, "range": [low, high]}).encode())
            if len(found) < LIST:
                continue
            middle = self._middle(found, low, high)
            if middle is None:
                why = "crowded"  # said, and the sweep goes on: one euro's stays are short, not the rest
                continue
            ranges[:0] = [(low, middle), (middle, high)]
        raws.append(json.dumps({"accommodations": [], "sweep": {"why": why, "reached": reached}}).encode())
        return raws

    @staticmethod
    def _middle(found: list, low: int, high: int) -> int | None:
        """Where a full list is cut: its middle price, or the middle of the range when that is on its edge."""
        prices = []
        for item in found:
            deals = item.get("deals") or [{"price_per_stay": item.get("price_per_stay")}]
            try:
                prices.append(float(money(str(deals[0]["price_per_stay"])).amount))
            except (ParseError, KeyError, TypeError, IndexError):
                continue
        middle = int(median(prices)) if prices else low
        if low < middle < high:
            return middle
        return (low + high) // 2 if high - low > 1 else None

    def _arguments(self, query, /, **where) -> dict:
        if query.children and len(query.children_ages) != query.children:
            raise NotConfigured("trivago prices a child by age: pass children_ages")
        arguments = {
            **where,
            "arrival": query.checkin.isoformat(),
            "departure": query.checkout.isoformat(),
            "adults": query.adults,
            "rooms": query.rooms,
            "currency": "EUR",
            "language": "EN_GB",  # the server takes only its own locale names
        }
        if query.children_ages:
            arguments["children"] = query.children
            arguments["children_ages"] = "-".join(map(str, query.children_ages))
        rating = next((name for bar, name in RATINGS if query.min_rating and query.min_rating >= bar), None)
        if rating:
            arguments["review_rating"] = {rating: True}
        if wanted := {AMENITIES[word][0]: True for word in query.must_have if word in AMENITIES}:
            arguments["filters"] = wanted
        return arguments

    async def lookup(self, query, name, ctx, seen_at):
        """One property by its name, at the dates of `query`: trivago's search takes a hotel's name as well as a
        place's, and answers with that hotel alone (Okura Garden Hotel Shanghai, 2026-10-08)."""
        from dataclasses import replace

        raws = await self.fetch(replace(query, place=name, min_rating=None), ctx, every_star=False)
        return self.parse(raws, query, seen_at).offers

    def parse(self, raws, query, seen_at):
        offers, seen, sweep, lists = [], set(), None, 0
        vouched = tuple(AMENITIES[word][1] for word in query.must_have if word in AMENITIES)
        try:
            for raw in raws:
                answer = json.loads(raw)
                if answer.get("sweep"):
                    sweep = answer["sweep"]
                    continue
                lists += 1
                found = answer["accommodations"]
                if found is None:
                    found = []
                if not isinstance(found, list):
                    raise ValueError("accommodations must be a list")
                for item in found:
                    if str(item.get("accommodation_id")) in seen:
                        continue  # the same stay in the plain list and in its star class's
                    seen.add(str(item.get("accommodation_id")))
                    if (item.get("arrival"), item.get("departure")) != (
                        query.checkin.isoformat(),
                        query.checkout.isoformat(),
                    ):
                        raise ValueError("answer is for other dates than were asked")
                    stars = item.get("hotel_rating") or 0
                    # The hotel class as trivago states it; 0 is a stay without one (a flat), anything else is not one.
                    hotel_class = int(stars) if str(stars).strip().isdigit() and 1 <= int(stars) <= 5 else None
                    rating = float(item["review_rating"]) if item.get("review_rating") not in (None, "") else None
                    if rating is not None and not 0 <= rating <= 10:
                        raise ValueError("rating is outside 0-10")
                    count = re.sub(r"\D", "", str(item.get("review_count") or ""))
                    place = str(item.get("distance") or "")
                    # "3.0 miles to City centre" in British English, "City center" in American.
                    reach = re.search(r"([\d.]+)\s*(miles?|km|ft|m)\b\s+to\s+City cent(?:er|re)", place, re.I)
                    scale = {"mile": 1.609, "km": 1.0, "ft": 0.0003048, "m": 0.001}
                    center_km = None
                    if reach:
                        center_km = round(
                            float(reach[1]) * scale[reach[2].lower().rstrip("s") if reach[2].lower() != "m" else "m"], 2
                        )
                    link = str(item.get("accommodation_url") or "")
                    deals = item.get("deals")
                    if deals is None:
                        # The answer before October 2026: one advertiser's price and the stay's own trivago page.
                        if not link.startswith("https://www.trivago."):
                            raise ValueError("stay link is not a trivago page")
                        advertiser = str(item.get("advertisers") or "").split(",")[0].strip()
                        deals = [{"advertiser": advertiser, "price_per_stay": item["price_per_stay"], "deal_url": link}]
                    if not isinstance(deals, list):
                        raise ValueError("deals must be a list")
                    image = str(item.get("main_image") or "")
                    stay = Stay(
                        self.name,
                        str(item["accommodation_id"]),
                        str(item["accommodation_name"]),
                        # The page name in the link tells an entire flat from a hotel when stars do not.
                        "apartment"
                        if "entire-house-apartment" in link or "apartment" in link.split("?")[0]
                        else ("hotel" if stars else "other"),
                        item.get("latitude"),
                        item.get("longitude"),
                        rating,
                        int(count) if count else None,
                        (image,) if image.startswith("https://") else (),
                        # Its top amenities, and those its own filter was asked for.
                        tuple(
                            dict.fromkeys(
                                [a.strip() for a in str(item.get("top_amenities") or "").split(",") if a.strip()]
                                + list(vouched)
                            )
                        ),
                        district=place.split(",")[0].strip() or None,
                        center_km=center_km,
                        stars=hotel_class,
                    )
                    for deal in deals:
                        url = str(deal.get("deal_url") or "")
                        if not url.startswith("https://www.trivago."):
                            raise ValueError("deal link is not a trivago page")
                        advertiser = str(deal.get("advertiser") or "").strip()
                        said = {str(a.get("id")) for a in deal.get("price_attributes") or [] if isinstance(a, dict)}
                        offers.append(
                            StayOffer(
                                stay,
                                Rate(
                                    money(str(deal["price_per_stay"])),
                                    f"{self.name}:{advertiser}" if advertiser else self.name,
                                    self.name,
                                    # trivago's own page of the deal, which leads on to the advertiser.
                                    Link(url, "property"),
                                    seen_at,
                                    meals="breakfast included"
                                    if "breakfastIncluded" in said
                                    else ("room only" if "roomOnly" in said else None),
                                    free_cancellation=True
                                    if "freeCancellation" in said
                                    else (False if "nonRefundable" in said else None),
                                    pay_at_property=True if "payAtProperty" in said else None,
                                ),
                            )
                        )
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ParseError(f"invalid trivago result: {exc}") from exc
        coverage = Coverage(
            len(seen),
            None,
            float(query.max_night_eur * query.nights) if query.max_night_eur else None,
            applied=applied_bars(query, amenities=AMENITIES),
        )
        if sweep is None:
            coverage.why = "no_count"
            reach = (
                f"{len(seen)} stays from {lists} lists of up to {LIST} (as ranked, then one per star class); "
                "trivago gives no total and no further pages"
            )
        else:
            coverage.why, coverage.reached_eur = sweep["why"], sweep["reached"]
            coverage.complete = sweep["why"] is None
            reach = f"{len(seen)} stays from {lists} lists by price range; " + (
                "every list was shorter than trivago's limit, so this is everything it has for the place under the ceiling"
                if coverage.complete
                else f"not all of it: {WHY.get(sweep['why'], sweep['why'])}"
                + (f"; everything under {sweep['reached']} EUR for the stay was read" if sweep["reached"] else "")
            )
        if not offers:
            return Parsed([], [reach] if sweep is not None else [], coverage)
        return Parsed(
            offers,
            [
                reach,
                "up to three advertisers' prices per stay, as trivago ranks them; other advertisers may differ",
                "amenities are the stay's top ones, not the whole list",
                "taxes and fees inside or on top of the total are not stated",
            ],
            coverage,
        )

    async def fetch_details(self, url, place, ctx):
        raise NotConfigured("trivago has no property page of its own to read; its card already lists the top amenities")

    def parse_details(self, raw):
        raise NotConfigured("trivago has no property page of its own to read")
