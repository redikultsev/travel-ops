"""Flight model. Sources disagree on how they write a cabin, a flight number and a time; everything is normalized
here, at the boundary, because merging identical flights across sellers is impossible otherwise."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import airportsdata

from .common import Link
from .money import Money

CABINS = ("economy", "premium_economy", "business", "first")
_CABIN_ALIASES = {
    "y": "economy",
    "e": "economy",
    "economy": "economy",
    "econom": "economy",
    "economic": "economy",
    "w": "premium_economy",
    "premium": "premium_economy",
    "premium_economy": "premium_economy",
    "comfort": "premium_economy",
    "c": "business",
    "j": "business",
    "business": "business",
    "f": "first",
    "first": "first",
}
_AIRPORTS = airportsdata.load("IATA")


class UnknownAirport(KeyError):
    pass


def cabin(value: str | None) -> str | None:
    if not value:
        return None
    return _CABIN_ALIASES.get(value.strip().lower().replace(" ", "_").replace("-", "_"))


def flight_number(carrier: str, number: str | int) -> str:
    carrier = carrier.strip().upper()
    raw = str(number).strip().upper().replace(" ", "").replace("-", "")
    if raw.startswith(carrier):
        raw = raw[len(carrier) :]
    return f"{carrier}{raw.lstrip('0') or '0'}"


def airport_tz(code: str) -> ZoneInfo:
    try:
        return ZoneInfo(_AIRPORTS[code.upper()]["tz"])
    except KeyError:
        raise UnknownAirport(code) from None


def at_airport(value: str | datetime, airport: str) -> datetime:
    """Naive input is wall-clock time at the airport; aware input is converted to it."""
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    tz = airport_tz(airport)
    return moment.astimezone(tz) if moment.tzinfo else moment.replace(tzinfo=tz)


# Codes that name one building: EuroAirport sells its French and Swiss sides as Mulhouse and Basel.
ONE_AIRPORT = {"MLH": "EAP", "BSL": "EAP", "EAP": "EAP"}


def is_airport(code: str) -> bool:
    """An airport's code, not a city's (MOW, LON): a city code stands for all its airports."""
    return code.upper() in _AIRPORTS


def not_airports(strange: dict[str, int]) -> str:
    """The note for itineraries left out because a stop is not a known airport, such as a railway station."""
    codes = ", ".join(sorted(strange))
    return f"{sum(strange.values())} itineraries through places that are not known airports ({codes}) left out"


def serves(asked: str, airport: str) -> bool:
    """Whether a flight to `airport` answers a question about `asked`: the same airport, or another one of the
    same country within 80 km (Sabiha Gokcen for Istanbul). City names in the data differ by airport, so place
    decides, not name. A code that is not an airport (a city code such as MOW) cannot be checked and passes."""
    asked, airport = asked.upper(), airport.upper()
    if asked == airport or asked not in _AIRPORTS:
        return True
    a, b = _AIRPORTS[asked], _AIRPORTS.get(airport)
    if not b or a["country"] != b["country"]:
        return False
    p = math.pi / 180
    h = (
        0.5
        - math.cos((b["lat"] - a["lat"]) * p) / 2
        + math.cos(a["lat"] * p) * math.cos(b["lat"] * p) * (1 - math.cos((b["lon"] - a["lon"]) * p)) / 2
    )
    return 12742 * math.asin(math.sqrt(h)) <= 80


def airport_country(code: str) -> str | None:
    """The ISO country code of an airport, or None for a code that is not an airport the data knows."""
    found = _AIRPORTS.get(code.upper())
    return found["country"] if found else None


def airport_city(code: str) -> str | None:
    found = _AIRPORTS.get(code.upper())
    return found["city"] if found else None


# The Schengen area as of 2025-01-01, when Bulgaria and Romania joined in full. A traveller without a Schengen visa
# cannot change planes here: even an airside transit needs one for some passports, and an airport change always does.
SCHENGEN = frozenset("AT BE BG CH CZ DE DK EE ES FI FR GR HR HU IS IT LI LT LU LV MT NL NO PL PT RO SE SI SK".split())
# Names a transit bar accepts besides country and airport codes.
COUNTRY_GROUPS = {"schengen": SCHENGEN}


def places(value) -> tuple[str, ...]:
    """A transit bar as written: `schengen`, two-letter country codes and three-letter airport codes."""
    items = value.split(",") if isinstance(value, str) else list(value)
    out = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("avoid_transit holds names: schengen, country codes (DE) or airport codes (IST)")
        name = item.strip()
        if name.lower() in COUNTRY_GROUPS:
            out.append(name.lower())
        elif len(name) in (2, 3) and name.isalpha():
            out.append(name.upper())
        else:
            raise ValueError(f"avoid_transit: {name!r} is not schengen, a country code or an airport code")
    return tuple(dict.fromkeys(out))


def window(value: str) -> tuple[datetime, datetime]:
    """A stretch of time written `start/end` in ISO form, e.g. 2030-12-31T23:00/2031-01-01T01:00. Without an
    offset it is wall-clock time wherever the traveller is."""
    try:
        start, end = (datetime.fromisoformat(part.strip()) for part in value.split("/"))
    except (AttributeError, ValueError):
        raise ValueError(f"not_in_air: {value!r} must be start/end, e.g. 2030-12-31T23:00/2031-01-01T01:00") from None
    if (start.tzinfo is None) != (end.tzinfo is None) or end <= start:
        raise ValueError(f"not_in_air: {value!r} must end after it starts, both with an offset or neither")
    return start, end


def on_route(itinerary: "Itinerary", origins, destinations) -> bool:
    """A source can answer another question than it was asked: a resolver that takes one city for another."""
    out, back = itinerary.outbound, itinerary.inbound
    ok = any(serves(o, out[0].origin) for o in origins) and any(serves(d, out[-1].destination) for d in destinations)
    if back:
        ok = (
            ok
            and any(serves(d, back[0].origin) for d in destinations)
            and any(serves(o, back[-1].destination) for o in origins)
        )
    return ok


@dataclass(frozen=True)
class Segment:
    carrier: str
    flight: str
    origin: str
    destination: str
    departs: datetime
    arrives: datetime
    operating: str | None = None


@dataclass(frozen=True)
class Itinerary:
    outbound: tuple[Segment, ...]
    inbound: tuple[Segment, ...] = ()
    # A source that names a connection's flights but not where and when it changes planes gives a chain only: the
    # search completes it from another source's itinerary of the same flights, or leaves it out (`completed`).
    partial: bool = False

    def segments(self) -> tuple[Segment, ...]:
        return self.outbound + self.inbound

    def chain(self) -> tuple:
        """The flights of each leg and the day each leg leaves: what even a partial itinerary says for sure. A flight
        number flies once a day, so the day is enough."""
        return tuple(
            (tuple(s.flight for s in leg), leg[0].departs.date().isoformat())
            for leg in (self.outbound, self.inbound)
            if leg
        )

    def key(self) -> tuple:
        """The whole chain of flights with dates: one key, one physical trip."""
        return (*((s.flight, s.departs.date().isoformat()) for s in self.segments()), len(self.outbound))

    def stops(self) -> int:
        return max(len(self.outbound) - 1, len(self.inbound) - 1 if self.inbound else 0)

    def airport_changes(self) -> list[tuple[str, str]]:
        changes = []
        for leg in (self.outbound, self.inbound):
            changes += [
                (a.destination, b.origin)
                for a, b in zip(leg, leg[1:])
                if ONE_AIRPORT.get(a.destination, a.destination) != ONE_AIRPORT.get(b.origin, b.origin)
            ]
        return changes

    def open_jaw(self) -> bool:
        """Whether the way back starts or ends at another airport than the way out ended or started."""
        same = lambda a, b: ONE_AIRPORT.get(a, a) == ONE_AIRPORT.get(b, b)  # noqa: E731
        return not (
            same(self.outbound[-1].destination, self.inbound[0].origin)
            and same(self.inbound[-1].destination, self.outbound[0].origin)
        )

    def duration(self, inbound: bool = False) -> timedelta:
        """Door to door, waiting at connections included — not the sum of flying time."""
        leg = self.inbound if inbound else self.outbound
        return leg[-1].arrives - leg[0].departs


@dataclass(frozen=True)
class Baggage:
    """Per traveller. A source that counts for the whole party is divided at its boundary."""

    checked: int | None = None  # pieces included; 0 = none; None = the source did not say
    checked_kg: int | None = None
    carry_on: bool | None = None


@dataclass(frozen=True)
class Fare:
    price: Money  # always for the whole party in the query
    seller: str  # who takes the money, e.g. "aviasales:biletix"
    source: str
    cabin: str | None
    baggage: Baggage
    link: Link | None
    seen_at: datetime
    refundable: bool | None = None
    fare_name: str | None = None
    # How many tickets the itinerary is sold as: 1 one through ticket, 2 several (a self-transfer, or a round trip
    # of two one-ways), None when the source does not say.
    tickets: int | None = None

    def comparable_key(self) -> tuple:
        checked = None if self.baggage.checked is None else self.baggage.checked > 0
        return (self.cabin, checked)


@dataclass(frozen=True)
class FlightOffer:
    itinerary: Itinerary
    fare: Fare


@dataclass(frozen=True)
class FlightQuery:
    origins: tuple[str, ...]
    destinations: tuple[str, ...]
    depart: date
    return_: date | None = None
    flex_days: int = 0
    adults: int = 1
    children: int = 0
    infants: int = 0
    cabin: str = "economy"

    def date_pairs(self) -> list[tuple[date, date | None]]:
        """Every shift moves both dates, so the trip length stays the same."""
        pairs = []
        for shift in range(-self.flex_days, self.flex_days + 1):
            d = timedelta(days=shift)
            pairs.append((self.depart + d, self.return_ + d if self.return_ else None))
        return pairs

    def on(self, depart: date, return_: date | None) -> "FlightQuery":
        return replace(self, depart=depart, return_=return_, flex_days=0)

    def one_ways(self) -> tuple["FlightQuery", "FlightQuery"]:
        """The round trip as two one-way searches, out and back, to price it as two separate tickets."""
        if self.return_ is None:
            raise ValueError("separate tickets need a return date: a one-way trip is one ticket already")
        if self.flex_days:
            raise ValueError("separate tickets with flexible dates are too many searches at once: choose one")
        back = replace(self, origins=self.destinations, destinations=self.origins, depart=self.return_, return_=None)
        return replace(self, return_=None), back
