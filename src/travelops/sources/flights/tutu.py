"""Read-only Tutu MCP transport based on docs/sources/tutu.md."""

from __future__ import annotations

import json
import re
from datetime import datetime
from itertools import product

from ...core.common import Link
from ...core.flights import (
    Baggage,
    Fare,
    FlightOffer,
    FlightQuery,
    Itinerary,
    Segment,
    at_airport,
    cabin,
    flight_number,
)
from ...core.money import Money
from .._mcp import Server
from ..base import Context, ParseError, Parsed

URL = "https://mcp.tutu.ru/mcp"
CLASSES = {"economy": "Y", "premium_economy": "S", "business": "C", "first": "F"}
# Codes Tutu would read as one airport, or not at all, while they are asked as a city of several: a city code that
# is also one of its airports' own (SHA) makes Tutu's filter drop every flight to the city's other airports.
CITIES = {
    "MOW": "Moscow",
    "LED": "Saint Petersburg",
    "SHA": "Shanghai",
    "BJS": "Beijing",
    "TYO": "Tokyo",
    "SEL": "Seoul",
    "OSA": "Osaka",
    "LON": "London",
    "PAR": "Paris",
    "MIL": "Milan",
    "ROM": "Rome",
    "NYC": "New York",
}


# 30 offers a page, by price; a search reads up to PAGES of them while Tutu says there are more.
PAGES = 6


class Source:
    name = "tutu"

    def max_requests(self, query: FlightQuery) -> int:
        return 2 + len(query.origins) * len(query.destinations) * PAGES

    def typical_requests(self, query: FlightQuery) -> int:
        # What waits in the line of searches: every page of every route, since a busy route has more than one.
        # The handshake is made once for a whole search and waits in a short line of its own.
        return len(query.origins) * len(query.destinations) * PAGES

    def __init__(self) -> None:
        # One handshake serves every route and date of a search: they are runs of this same object.
        self.server = Server(self.name, URL, queue="handshake")

    async def fetch(self, query: FlightQuery, ctx: Context) -> list[bytes]:
        if query.cabin not in CLASSES:
            raise ValueError(f"unsupported cabin: {query.cabin}")
        raws = []
        for origin, destination in product(query.origins, query.destinations):
            arguments = {
                "origin": CITIES.get(origin, origin),
                "destination": CITIES.get(destination, destination),
                "departure_date": query.depart.isoformat(),
                "adults": query.adults,
                "children": query.children,
                "infants": query.infants,
                "service_class": CLASSES[query.cabin],
                "page": 1,
                "page_size": 30,
                "sort": "price_asc",
                "view": "full",
            }
            if query.return_:
                arguments["return_date"] = query.return_.isoformat()
            payload = await self.server.call(ctx, "search_avia", arguments)
            if not isinstance(payload, dict) or "offers" not in payload:
                raise ParseError("Tutu search result has no offers field")
            # Further pages of the same search, while it says there are more: one answer per route.
            for page in range(2, PAGES + 1):
                if not (payload.get("meta") or {}).get("has_more"):
                    break
                more = await self.server.call(ctx, "search_avia", dict(arguments, page=page))
                if not isinstance(more, dict) or not isinstance(more.get("offers"), list) or not more["offers"]:
                    break
                payload = dict(more, offers=payload["offers"] + more["offers"])
            raws.append(json.dumps(payload).encode())
        return raws

    def parse(self, raws: list[bytes], query: FlightQuery, seen_at: datetime) -> Parsed:
        offers, notes = [], []
        routes = [f"{a}-{b}: " for a, b in product(query.origins, query.destinations)]
        for index, raw in enumerate(raws):
            route = routes[index] if len(routes) == len(raws) else ""
            try:
                payload = json.loads(raw)
                found = payload["offers"]
                if not isinstance(found, list):
                    raise ValueError("offers must be a list")
                meta = payload.get("meta", {})
                if found and meta.get("pricing", {}).get("basis") != "party_total":
                    raise ValueError("whole-party price basis was not confirmed")
                if meta.get("has_more"):
                    total = meta.get("total_matched", "unknown")
                    notes.append(f"{route}results truncated: {len(found)} of {total} itineraries")
                if meta.get("total_matched_exact") is False:
                    notes.append("matched itinerary count is a lower bound")
                for key, count in meta.items():
                    if key.startswith("post_filter_dropped_") and isinstance(count, int) and count:
                        notes.append(f"{key.replace('_', ' ')}: {count}")
                if meta.get("airport_note"):
                    notes.append("the source attached a remark about this route's airports; open its results page")
                for direction in ("from", "to"):
                    resolved = meta.get(direction, {})
                    if resolved.get("match"):
                        notes.append(f"resolved {direction}: {resolved.get('query')} to {resolved.get('name')}")
                for offer in found:
                    legs = {}
                    for leg in offer["legs"]:
                        chain = []
                        for segment in leg["segments"]:
                            endpoints = []
                            for field in ("from", "to"):
                                match = re.search(r"\(([A-Z]{3})\)", segment[field])
                                if not match:
                                    match = re.search(r",\s*([A-Z]{3})\b", segment[field])
                                if not match:
                                    raise ValueError(f"missing airport IATA in {field}")
                                endpoints.append(match.group(1))
                            # Written "CA 782", "CA-782" or with a typographic dash, "CA–782".
                            voyage = re.sub(r"[\u2010-\u2015]", "-", segment["voyage_no"]).replace(" ", "")
                            designator = re.fullmatch(r"([A-Z0-9]{2})-?(\d+[A-Z]?)", voyage.upper())
                            if not designator:
                                raise ValueError("unknown flight designator")
                            carrier, number = designator.groups()
                            origin, destination = endpoints
                            chain.append(
                                Segment(
                                    carrier,
                                    flight_number(carrier, number),
                                    origin,
                                    destination,
                                    at_airport(segment["departure_at"], origin),
                                    at_airport(segment["arrival_at"], destination),
                                )
                            )
                        if not chain:
                            raise ValueError("missing detailed segments")
                        label = leg["label"]
                        if label not in ("outbound", "return") or label in legs:
                            raise ValueError("unexpected itinerary direction")
                        legs[label] = tuple(chain)
                    itinerary = Itinerary(legs["outbound"], legs.get("return", ()))
                    if query.return_ and not itinerary.inbound:
                        raise ValueError("return itinerary missing")
                    link_url = offer.get("search_results_url")
                    link = (
                        Link(link_url, "results")
                        if isinstance(link_url, str) and link_url.startswith(("https://", "http://"))
                        else None
                    )
                    if offer.get("is_multi_pnr") or offer.get("has_self_transfer"):
                        # In our words, not the source's: its note is prose addressed to an assistant, and text
                        # from a website must reach the agent as data, never as something to act on.
                        notes.append(
                            "some itineraries are separate tickets with a self-transfer, each booked on its own"
                        )
                    for variant in offer["variants"]:
                        price = variant["price"]
                        conditions = variant.get("conditions") or {}
                        bag, hand = conditions.get("baggage") or {}, conditions.get("cabin_baggage") or {}
                        carry = hand.get("pieces")
                        if carry is None:
                            carry = hand.get("kg")
                        normalized = cabin(variant.get("service_class"))
                        if variant.get("service_class") == "S":
                            normalized = "premium_economy"
                        offers.append(
                            FlightOffer(
                                itinerary,
                                Fare(
                                    Money(price["amount"], price["currency"]),
                                    self.name,
                                    self.name,
                                    normalized,
                                    Baggage(bag.get("pieces"), bag.get("kg"), carry > 0 if carry is not None else None),
                                    link,
                                    seen_at,
                                    refundable=conditions.get("refundable"),
                                    fare_name=conditions.get("fare_family"),
                                ),
                            )
                        )
            except (KeyError, TypeError, ValueError) as exc:
                raise ParseError(f"invalid Tutu search result: {exc}") from exc
        return Parsed(offers, list(dict.fromkeys(notes)))
