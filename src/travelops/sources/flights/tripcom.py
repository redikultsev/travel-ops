"""Trip.com flights. Its search requests are signed by its own page, so they are not sent from here: a browser
opens the results page as a person would, and the list the page receives (`FlightListSearchSSE`, or
`FlightListSearch` inside mainland China) is read. No key, no captcha, nothing forged; about half a minute per
route. Not a published API: see docs/sources/tripcom.md.

On a round trip the list shows the outbound flights at the price of a round trip, and lists the returns only once
one is chosen. Each fare's `shortPolicyId` names the return flights it is priced with and when the first leaves
(prior art: daghlny/flight-price-skill), but not where a connection changes planes or when the way back lands: such
an itinerary is a chain that another source's itinerary of the same flights completes (`search.completed`)."""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import product
from urllib.parse import urlencode

from ...core.common import Link
from ...core.flights import Baggage, Fare, FlightOffer, FlightQuery, Itinerary, Segment, at_airport, flight_number
from ...core.money import Money
from ..base import Context, NotConfigured, Parsed, ParseError

PAGE = "https://www.trip.com/flights/showfarefirst"
# A flight inside mainland China opens another page (`/chinaflights/`), whose list comes whole from `FlightListSearch`.
LIST = r"/restapi/soa2/\d+/FlightListSearch(?:SSE)?(?:[?#]|$)"
CLASSES = {"economy": "y", "premium_economy": "s", "business": "c", "first": "f"}
GRADES = {1: "economy", 2: "premium_economy", 3: "business", 4: "first"}


def page_url(query: FlightQuery, origin: str, destination: str) -> str:
    return f"{PAGE}?" + urlencode(
        {
            "dcity": origin.lower(),
            "acity": destination.lower(),
            "ddate": query.depart.isoformat(),
            **({"rdate": query.return_.isoformat()} if query.return_ else {}),
            "triptype": "rt" if query.return_ else "ow",
            "class": CLASSES[query.cabin],
            "quantity": query.adults,
            "locale": "en-XX",
            "curr": "EUR",
        }
    )


def lists_of(body: bytes) -> list[dict]:
    """The flight lists in one answer of the page: a stream of `data:` frames, or one JSON object."""
    text = body.decode("utf-8", "replace").strip()
    frames = [line[5:] for line in text.splitlines() if line.startswith("data:")] or [text]
    found = []
    for frame in frames:
        try:
            value = json.loads(frame)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("itineraryList"), list):
            found.append(value)
    return found


# One flight in the tail of a fare's `shortPolicyId`: leg, segment, days after the first departure, a code, from, to,
# the days to its landing, a code, the flight number's length and the number: `0201040SI ISTLJU 040RD 5 JP423`.
# Days are written in base 36: `0C` is twelve (HEL–MIL out on 2 June, AY797 back on the 14th: `0C0MX MXPHEL
# 0C0VT 5 AY797`), so a stay of ten days or more has letters there.
PACKED = re.compile(r"(0[12])(\d\d)([0-9A-Z]{2})\d(\w\w)([A-Z]{3})([A-Z]{3})[0-9A-Z]{2}\d(\w\w)(\d)")


def way_back(policy_id: str) -> list[tuple[str, str, str, int]]:
    """The return flights a round-trip fare is priced with: number, from, to and days after the first departure
    (checked against LJU–IST fares, 2026-10-08: JP426 out on the 14th, JP423 back on the 18th)."""
    tail = policy_id.rsplit("^", 1)[-1]
    found, at = [], 0
    while match := PACKED.search(tail, at):
        size = int(match[8])
        number = tail[match.end() : match.end() + size]
        if len(number) != size or not re.fullmatch(r"[A-Z0-9]{2}\d{1,4}[A-Z]?", number):
            at = match.start() + 1
            continue
        if match[1] == "02":
            found.append((number, match[5], match[6], int(match[3], 36)))
        at = match.end() + size
    return found


def baggage(tags: list[dict]) -> Baggage:
    """What a fare includes, from its tags: a checked bag's weight is in the tag's own text ("Checked baggage:
    23 kg")."""
    keys = {tag.get("key") for tag in tags}
    weight = None
    for tag in tags:
        if tag.get("key") != "FREE_CHECKED_BAGGAGE":
            continue
        for extra in tag.get("extendInfo") or []:
            if found := re.fullmatch(r"Checked baggage: (\d+) ?kg", str(extra.get("extendValue") or "")):
                weight = int(found[1])
    return Baggage(
        checked=1 if "FREE_CHECKED_BAGGAGE" in keys else None,
        checked_kg=weight,
        carry_on=True if "FREE_CARRY_ON_BAGGAGE" in keys else None,
    )


SPLIT = {"Multi-booking", "Self-Transfer Package"}


def tickets(tags: list[dict]) -> int | None:
    """2 when Trip.com says it sells the fare as separate bookings: most round trips inside China, and connections
    the traveller makes at their own risk. It does not say that a fare is one ticket."""
    return 2 if any(t.get("key") == "PACKAGE_FLAG" and t.get("content") in SPLIT for t in tags) else None


def back_leg(flights: list[tuple[str, str, str, int]], first: date) -> tuple[Segment, ...]:
    """A return chain: its flights, airports and days; the times are not known, so each stands at noon of its day
    and the itinerary is partial, to be completed by another source's same flights."""
    chain = []
    for number, origin, destination, days in flights:
        carrier = number[:2]
        noon = at_airport(datetime.combine(first + timedelta(days=days), time(12)), origin)
        chain.append(Segment(carrier, flight_number(carrier, number[2:]), origin, destination, noon, noon))
    return tuple(chain)


class Source:
    name = "tripcom"

    def max_requests(self, query: FlightQuery) -> int:
        return len(query.origins) * len(query.destinations)

    async def fetch(self, query: FlightQuery, ctx: Context) -> list[bytes]:
        if query.children or query.infants:
            raise NotConfigured("Trip.com children's fares are not verified")
        if query.cabin not in CLASSES:
            raise ValueError(f"unsupported cabin: {query.cabin}")
        raws = []
        for origin, destination in product(query.origins, query.destinations):
            url = page_url(query, origin, destination)
            lists = [found for body in await ctx.browser.search(self.name, url, LIST) for found in lists_of(body)]
            if not lists:
                raise ParseError("the Trip.com page received no flight list")
            # Only what is read is kept: the rest names the visitor's session and the server's own logs.
            latest = lists[-1]
            raws.append(
                json.dumps(
                    {
                        "route": [origin, destination],
                        "link": url,
                        "currency": latest["basicInfo"]["currency"],
                        "count": latest["basicInfo"].get("recordCount"),
                        "itineraries": [
                            {"journeyList": i["journeyList"], "policies": i["policies"]}
                            for i in latest["itineraryList"]
                        ],
                    }
                ).encode()
            )
        return raws

    def parse(self, raws: list[bytes], query: FlightQuery, seen_at: datetime) -> Parsed:
        offers, notes, skipped, skipped_back = [], [], 0, 0
        for raw in raws:
            try:
                answer = json.loads(raw)
                currency = answer["currency"]
                for item in answer["itineraries"]:
                    (journey,) = item["journeyList"]  # one way: one journey
                    sections = journey["transSectionList"]
                    if any(s.get("transportType") != "FLIGHT" for s in sections):
                        skipped += 1  # a train or bus part: not a flight
                        continue
                    segments = tuple(
                        Segment(
                            s["flightInfo"]["airlineCode"],
                            flight_number(s["flightInfo"]["airlineCode"], s["flightInfo"]["flightNo"]),
                            s["departPoint"]["airportCode"],
                            s["arrivePoint"]["airportCode"],
                            at_airport(s["departDateTime"], s["departPoint"]["airportCode"]),
                            at_airport(s["arriveDateTime"], s["arrivePoint"]["airportCode"]),
                        )
                        for s in sections
                    )
                    for policy in item["policies"]:
                        itinerary = Itinerary(segments)
                        if query.return_:
                            back = way_back(str(policy.get("shortPolicyId") or ""))
                            if not back:
                                skipped_back += 1
                                continue
                            itinerary = Itinerary(segments, back_leg(back, query.depart), partial=True)
                        price = policy["price"]
                        # One adult's ticket with taxes, times the adults: `totalPrice` is the same sum, rounded.
                        each = Decimal(str(price["adult"]["totalPrice"]))
                        grades = {GRADES.get(g.get("grade")) for g in policy.get("gradeInfoList") or []}
                        offers.append(
                            FlightOffer(
                                itinerary,
                                Fare(
                                    Money(each * query.adults, currency),
                                    self.name,
                                    self.name,
                                    grades.pop() if len(grades) == 1 else None,
                                    baggage(policy.get("tagList") or []),
                                    Link(answer["link"], "results"),
                                    seen_at,
                                    tickets=tickets(policy.get("tagList") or []),
                                ),
                            )
                        )
            except (ValueError, KeyError, TypeError) as exc:
                raise ParseError(f"Trip.com itinerary fields: {exc}") from exc
        if skipped:
            notes.append(f"{skipped} journeys with a train or bus part left out")
        if skipped_back and not offers:
            # Fares were there: what is missing is our reading of their way back, not Trip.com's flights.
            raise ParseError(
                f"{skipped_back} round-trip fares found, but the return flights they are priced with were not read: "
                "their prices are unknown, not absent; the results link shows them"
            )
        if skipped_back:
            notes.append(f"{skipped_back} round-trip fares without their return flights left out")
        if offers:
            notes.append("a checked bag is stated only when included, otherwise unknown")
        if offers and query.return_:
            notes.append(
                "a round trip comes with the return flights it is priced with; Trip.com lists other returns only "
                "once an outbound is chosen"
            )
        return Parsed(offers, notes)
