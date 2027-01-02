"""Views of a search result: filters, order and the shortlist. A view never goes to the network. Every filter
says how many cards it hid, and separately how many it hid only because the value is unknown."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from statistics import median

from .core.flights import COUNTRY_GROUPS, airport_city, airport_country, places, window
from .core.report import brief
from .core.stays import bedrooms_of, has_amenity
from .geo import distance_km
from .cards import BASES, amount, cheapest, order
from .cards import price_basis as basis_of
from .serialize import leg_options, shortlist
from .sources.base import goes_on_from

FLIGHT_SORTS = ("price", "duration", "departure", "comfort")
STAY_SORTS = ("price", "rating", "reviews", "center", "value")
STAY_KINDS = ("hotel", "apartment", "room", "house", "shared_room", "other")
# A private room is `room` where a source names the room (Booking) and `hotel` where it names the house (trivago,
# Trip.com, Google): asking for either asks for both, or a filter would keep one site's hotels and drop another's.
SAME_KIND = {"hotel": {"room"}, "room": {"hotel"}}
OTHER_CENTER_KM = 2.0


class Hidden:
    """Counts what each filter hides. A filter that hides nothing is still listed: it was applied."""

    def __init__(self, sources=None) -> None:
        """`sources(card)` names the sources a card came from: what each filter hid is then counted for each."""
        self.by: list[dict] = []
        self.sources = sources
        self.per_source: dict[str, dict[str, dict[str, int]]] = {}

    def apply(self, cards: list[dict], name: str, value, verdict) -> list[dict]:
        """`verdict(card)` is True to keep, False to hide, None when the card does not say."""
        kept, hidden, unknown = [], 0, 0
        for card in cards:
            listed = self.sources(card) if self.sources and card else ()  # before the verdict drops its rates
            answer = verdict(card)
            if not answer:
                for source in listed:
                    tally = self.per_source.setdefault(source, {}).setdefault(name, {"hidden": 0, "unknown": 0})
                    tally["unknown" if answer is None else "hidden"] += 1
            if answer:
                kept.append(card)
            elif answer is None:
                unknown += 1
            else:
                hidden += 1
        entry = {"filter": name, "value": value, "hidden": hidden}
        if unknown:
            entry["hidden_unknown"] = unknown
        self.by.append(entry)
        return kept

    def report(self) -> dict:
        total = sum(e["hidden"] + e.get("hidden_unknown", 0) for e in self.by)
        return {"hidden_cards": total, "by": self.by}


def _clock(value: str, name: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError(f"{name} must be a local time as HH:MM")
    return value


def _codes(value, name: str) -> set[str]:
    items = value.split(",") if isinstance(value, str) else list(value)
    codes = {str(item).strip().upper() for item in items if str(item).strip()}
    if not codes:
        raise ValueError(f"{name} cannot be empty")
    return codes


NIGHT_ENDS = "06:00"  # `no_night`: nothing leaves or lands from midnight until this


def _flag(value, name: str) -> bool:
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false")
    return bool(value)


def _legs(card: dict) -> list[list[dict]]:
    return [leg for leg in (card["outbound"], card["inbound"]) if leg]


def _landing(leg: list[dict]) -> tuple[int, str]:
    """When a leg lands: days after the day it left, and the local time. Landing the next morning is later than any
    hour of the first evening, so a bar on the clock alone would pass it."""
    left, landed = leg[0]["departs"], leg[-1]["arrives"]
    # Westwards over the date line a flight lands on the day before it left (AKL→HNL): that is still the same day.
    return max(0, (date.fromisoformat(landed[:10]) - date.fromisoformat(left[:10])).days), landed[11:16]


def _workday(day: date) -> bool:
    return day.weekday() < 5  # Monday to Friday; holidays are not known


def _late_before_work(leg: list[dict], bar: str) -> bool:
    """Whether a leg lands on the eve of a working day after `bar`. Landing after midnight counts as late on the
    evening before it."""
    landed = leg[-1]["arrives"]
    day, at = date.fromisoformat(landed[:10]), landed[11:16]
    evening = day - timedelta(days=1) if at < NIGHT_ENDS else day
    return _workday(evening + timedelta(days=1)) and (at < NIGHT_ENDS or at > bar)


def _in_air(segment: dict, windows: list[tuple[datetime, datetime]]) -> bool:
    """A window without an offset is wall-clock time where the flight leaves and where it lands: either counts."""
    departs, arrives = datetime.fromisoformat(segment["departs"]), datetime.fromisoformat(segment["arrives"])
    for start, end in windows:
        zones = [start.tzinfo] if start.tzinfo else [departs.tzinfo, arrives.tzinfo]
        if any(departs < end.replace(tzinfo=z) and arrives > start.replace(tzinfo=z) for z in zones):
            return True
    return False


def _connections(leg: list[dict]) -> list[str]:
    """The airports a leg changes planes at, both of an airport change, in the order they are reached."""
    found = []
    for before, after in zip(leg, leg[1:]):
        found += [before["destination"]] + ([after["origin"]] if after["origin"] != before["destination"] else [])
    return found


def _entry(leg: list[dict]) -> dict | None:
    """Where a leg first enters the country it ends in, when that is a connection and not the last airport: a
    ATH→BRI→LIN ticket enters Italy at Bari, with border control there."""
    country = airport_country(leg[-1]["destination"])
    if not country or airport_country(leg[0]["origin"]) == country:
        return None  # a flight inside one country crosses no border
    for code in _connections(leg):
        if country and airport_country(code) == country:
            return {"airport": code, "city": airport_city(code), "country": country}
    return None


def _bags(group: dict) -> str:
    """What a fare group says of bags, in a word: `checked` included, `carry_on_only` (no checked bag, a cabin bag
    stated), `no_checked_bag` (nothing said of the cabin bag) or `not_stated`."""
    if group["checked_bag"] is None:
        return "not_stated"
    if group["checked_bag"]:
        return "checked"
    carry = [(fare.get("baggage") or {}).get("carry_on") for fare in group["fares"]]
    return "carry_on_only" if carry and all(c is True for c in carry) else "no_checked_bag"


def _tickets(card: dict, fare: dict) -> int | None:
    """How many tickets a fare is: as its source states, or one for a single flight one way, whoever sells it."""
    if fare.get("tickets") is not None:
        return fare["tickets"]
    return 1 if not card["inbound"] and len(card["outbound"]) == 1 else None


def flights_view(
    result: dict,
    *,
    limit: int = 10,
    max_stops: int | None = None,
    max_leg_hours: float | None = None,
    max_connection_hours: float | None = None,
    depart_after: str | None = None,
    depart_before: str | None = None,
    return_after: str | None = None,
    return_before: str | None = None,
    arrive_after: str | None = None,
    arrive_before: str | None = None,
    return_arrive_after: str | None = None,
    return_arrive_before: str | None = None,
    no_night: bool | None = None,
    workday_depart_after: str | None = None,
    arrive_before_workday: str | None = None,
    not_in_air=None,
    same_airport: bool | None = None,
    one_ticket: bool | None = None,
    avoid_transit=None,
    airlines=None,
    avoid_airlines=None,
    destination=None,
    checked_bag: bool | None = None,
    max_price: float | None = None,
    sort: str = "price",
) -> dict:
    """The boolean bars and the profile's empty lists are off when false or empty: a caller loosens a profile's bar
    by passing false or []."""
    if sort not in FLIGHT_SORTS:
        raise ValueError(f"sort must be one of: {', '.join(FLIGHT_SORTS)}")
    cards, hidden = result["cards"], Hidden()
    round_trip = any(card["inbound"] for card in cards)
    if (return_after or return_before or return_arrive_after or return_arrive_before) and cards and not round_trip:
        raise ValueError("this search has no return flights to filter")

    # A source can add other cabins to an answer: a business fare is not a cheaper or dearer economy one.
    asked = (result.get("query") or {}).get("cabin")
    if asked:

        def in_cabin(card):
            groups = [g for g in card["groups"] if g["cabin"] in (asked, None)]
            if groups:
                card["groups"] = groups
                return True
            return False

        cards = hidden.apply(cards, "cabin", asked, in_cabin)
    for card in cards:
        for group in card["groups"]:
            group["bags"] = _bags(group)
        # Said before a bag or price filter drops the fares without one: then it is a fact of the flight.
        if card["groups"] and all(group["bags"] == "checked" for group in card["groups"]):
            card["bags_note"] = "no fare without a checked bag here"
        for name, leg in (("entry_point", card["outbound"]), ("return_entry_point", card["inbound"])):
            entry = _entry(leg) if leg else None
            if entry:
                card[name] = entry
    if max_stops is not None:
        if type(max_stops) is not int or max_stops < 0:
            raise ValueError("max_stops must be an integer >= 0")
        cards = hidden.apply(cards, "max_stops", max_stops, lambda c: c["stops"] <= max_stops)
    if max_leg_hours is not None:
        if not isinstance(max_leg_hours, (int, float)) or isinstance(max_leg_hours, bool) or max_leg_hours <= 0:
            raise ValueError("max_leg_hours must be a positive number")
        cards = hidden.apply(
            cards,
            "max_leg_hours",
            max_leg_hours,
            lambda c: max(c["duration_min"], c["return_duration_min"] or 0) <= max_leg_hours * 60,
        )
    if max_connection_hours is not None:
        if (
            not isinstance(max_connection_hours, (int, float))
            or isinstance(max_connection_hours, bool)
            or max_connection_hours <= 0
        ):
            raise ValueError("max_connection_hours must be a positive number")

        def short_waits(card):
            for leg in (card["outbound"], card["inbound"]):
                for before, after in zip(leg, leg[1:]):
                    wait = datetime.fromisoformat(after["departs"]) - datetime.fromisoformat(before["arrives"])
                    if wait.total_seconds() > max_connection_hours * 3600:
                        return False
            return True

        cards = hidden.apply(cards, "max_connection_hours", max_connection_hours, short_waits)
    # Times are local to the airport of departure, as printed on a ticket.
    for name, value, leg, keep in (
        ("depart_after", depart_after, "outbound", lambda at, bar: at >= bar),
        ("depart_before", depart_before, "outbound", lambda at, bar: at <= bar),
        ("return_after", return_after, "inbound", lambda at, bar: at >= bar),
        ("return_before", return_before, "inbound", lambda at, bar: at <= bar),
    ):
        if value is not None:
            bar = _clock(value, name)
            cards = hidden.apply(
                cards, name, bar, lambda c, leg=leg, keep=keep, bar=bar: keep(c[leg][0]["departs"][11:16], bar)
            )
    # Arrivals are local to the airport of arrival; one the next day is later than any hour of the day it left.
    for name, value, leg, keep in (
        ("arrive_after", arrive_after, "outbound", lambda at, bar: at >= (0, bar)),
        ("arrive_before", arrive_before, "outbound", lambda at, bar: at <= (0, bar)),
        ("return_arrive_after", return_arrive_after, "inbound", lambda at, bar: at >= (0, bar)),
        ("return_arrive_before", return_arrive_before, "inbound", lambda at, bar: at <= (0, bar)),
    ):
        if value is not None:
            bar = _clock(value, name)
            cards = hidden.apply(cards, name, bar, lambda c, leg=leg, keep=keep, bar=bar: keep(_landing(c[leg]), bar))
    if _flag(no_night, "no_night"):
        cards = hidden.apply(
            cards,
            "no_night",
            True,
            lambda c: all(
                s[at][11:16] >= NIGHT_ENDS for s in c["outbound"] + c["inbound"] for at in ("departs", "arrives")
            ),
        )
    if workday_depart_after:
        bar = _clock(workday_depart_after, "workday_depart_after")
        cards = hidden.apply(
            cards,
            "workday_depart_after",
            bar,
            lambda c: not any(
                _workday(date.fromisoformat(leg[0]["departs"][:10])) and leg[0]["departs"][11:16] < bar
                for leg in _legs(c)
            ),
        )
    if arrive_before_workday:
        bar = _clock(arrive_before_workday, "arrive_before_workday")
        cards = hidden.apply(
            cards, "arrive_before_workday", bar, lambda c: not any(_late_before_work(leg, bar) for leg in _legs(c))
        )
    if not_in_air:
        written = [not_in_air] if isinstance(not_in_air, str) else list(not_in_air)
        windows = [window(value) for value in written]
        cards = hidden.apply(
            cards,
            "not_in_air",
            written,
            lambda c: not any(_in_air(s, windows) for s in c["outbound"] + c["inbound"]),
        )
    if _flag(same_airport, "same_airport"):
        cards = hidden.apply(cards, "same_airport", True, lambda c: not c.get("airport_changes"))
    if avoid_transit:
        bars = places(avoid_transit)
        where: dict[str, set[str]] = {}

        def no_transit(card):
            unknown = False
            for code in (code for leg in _legs(card) for code in _connections(leg)):
                country = airport_country(code)
                hits = [
                    bar
                    for bar in bars
                    if bar == code or bar == country or (country and country in COUNTRY_GROUPS.get(bar, ()))
                ]
                if hits:
                    for bar in hits:
                        where.setdefault(bar, set()).add(code)
                    return False
                unknown = unknown or (country is None and any(len(bar) != 3 for bar in bars))
            return None if unknown else True

        cards = hidden.apply(cards, "avoid_transit", list(bars), no_transit)
        # Which bar hid what: the airports where the hidden itineraries changed planes.
        if where:
            hidden.by[-1]["where"] = {bar: sorted(codes) for bar, codes in where.items()}
    if airlines is not None:
        only = _codes(airlines, "airlines")
        cards = hidden.apply(
            cards, "airlines", sorted(only), lambda c: all(s["carrier"] in only for s in c["outbound"] + c["inbound"])
        )
    if avoid_airlines:
        avoid = _codes(avoid_airlines, "avoid_airlines")
        cards = hidden.apply(
            cards,
            "avoid_airlines",
            sorted(avoid),
            lambda c: not any({s["carrier"], s["operating"]} & avoid for s in c["outbound"] + c["inbound"]),
        )
    if destination is not None:
        where = _codes(destination, "destination")
        cards = hidden.apply(cards, "destination", sorted(where), lambda c: c["outbound"][-1]["destination"] in where)

    # The next three look inside a card: it survives with the fares that pass.
    if _flag(one_ticket, "one_ticket"):

        def on_one_ticket(card):
            groups, unknown = [], False
            for group in card["groups"]:
                counts = [(fare, _tickets(card, fare)) for fare in group["fares"]]
                unknown = unknown or any(count is None for _, count in counts)
                fares = [fare for fare, count in counts if count == 1]
                if fares:
                    groups.append(dict(group, fares=fares))
            if groups:
                card["groups"] = groups
                return True
            return None if unknown else False

        cards = hidden.apply(cards, "one_ticket", True, on_one_ticket)
    if checked_bag is not None:
        if checked_bag is not True:
            raise ValueError("checked_bag can only be true: fares that include a checked bag")

        def with_bag(card):
            groups = [g for g in card["groups"] if g["checked_bag"] is True]
            if groups:
                card["groups"] = groups
                return True
            return None if any(g["checked_bag"] is None for g in card["groups"]) else False

        cards = hidden.apply(cards, "checked_bag", True, with_bag)
    if max_price is not None:
        if not isinstance(max_price, (int, float)) or isinstance(max_price, bool) or max_price <= 0:
            raise ValueError("max_price must be a positive number in the currency of the result")
        currency = result["currency"]

        def affordable(card):
            groups, unknown = [], False
            for group in card["groups"]:
                amounts = [(fare, amount(fare, currency)) for fare in group["fares"]]
                unknown = unknown or any(amount is None for _, amount in amounts)
                fares = [fare for fare, amount in amounts if amount is not None and amount <= max_price]
                if fares:
                    groups.append(dict(group, fares=fares))
            if groups:
                card["groups"] = groups
                return True
            return None if unknown else False

        cards = hidden.apply(cards, "max_price", max_price, affordable)

    currency = result["currency"]
    for card in cards:
        card["groups"].sort(key=lambda g: order(g["fares"][0], currency))
    cards.sort(key=lambda c: order(c["groups"][0]["fares"][0], currency))
    result["cards"] = cards
    if hidden.by:
        result["filtered"] = hidden.report()
    leg_options(result)
    if sort == "duration":
        cards.sort(key=lambda c: c["duration_min"] + (c["return_duration_min"] or 0))
    elif sort == "departure":
        cards.sort(key=lambda c: c["outbound"][0]["departs"])
    elif sort == "comfort":
        # Direct first, then no airport change, then not known to be several tickets, then the shorter journey;
        # the price decides the rest, as the cards are already cheapest first.
        cards.sort(
            key=lambda c: (
                c["stops"] > 0,
                bool(c.get("airport_changes")),
                (_tickets(c, c["groups"][0]["fares"][0]) or 1) > 1,
                c["duration_min"] + (c["return_duration_min"] or 0),
            )
        )
    shortlist(result, limit, varied=sort == "price")
    result["shown"]["sorted_by"] = sort
    result["report"] = brief(result.get("sources", []), result.get("source_selection"))
    return result


def stays_view(
    result: dict,
    *,
    limit: int = 10,
    min_rating: float | None = None,
    min_reviews: int | None = None,
    max_total: float | None = None,
    kinds=None,
    exclude_kinds=None,
    no_hostels: bool = False,
    min_bedrooms: int | None = None,
    sources=None,
    max_center_km: float | None = None,
    must_have=None,
    free_cancellation: bool | None = None,
    room_contains=None,
    price_basis=None,
    details=None,
    near: dict | None = None,
    sort: str = "price",
) -> dict:
    """`details(source, source_id)` returns what a property page said, if it was read: a card is shown with it.
    `near` is a point found by `geo.find` (a landmark, a district): distances are measured from it instead of the
    centre of the place, and the view's `center` is that point, with the town's in `town_center`."""
    if sort not in STAY_SORTS:
        raise ValueError(f"sort must be one of: {', '.join(STAY_SORTS)}")
    cards, hidden = result["cards"], Hidden(listed_by)
    every_card = list(cards)
    center = result.get("center")
    measured_from = [near["lat"], near["lon"]] if near else None
    if near:
        town = result["town_center"] = center
        center = result["center"] = dict(near)
        if town:
            center["km_from_town"] = round(distance_km(town["lat"], town["lon"], near["lat"], near["lon"]), 1)
    for card in cards:
        stay = card["stay"]
        known = details(stay["source"], stay["source_id"]) if details else None
        stay["details_read"] = bool(known)
        # A hostel also lets private rooms, so this is apart from `kind`: it is the house, not the bed.
        link = card["rates"][0]["link"]["url"].split("?")[0] if card["rates"] and card["rates"][0].get("link") else ""
        stay["bedrooms"] = bedrooms_of(card["rates"][0].get("room") if card["rates"] else None)
        stay["hostel"] = any(
            word in text.lower() for text in (stay["name"], stay["source_id"], link) for word in ("hostel", "homestel")
        )
        if known:
            stay["amenities"] = known["amenities"]
            for name in ("address", "not_available", "check_in", "check_out", "rules", "scores"):
                if known.get(name):
                    stay[name] = known[name]
            if stay.get("lat") is None and known.get("lat") is not None:
                stay["lat"], stay["lon"] = known["lat"], known["lon"]
            if known.get("kind") and known["kind"] != "other":
                stay["kind"] = known["kind"]
            stay["photos"] = list(dict.fromkeys(stay["photos"] + known.get("photos", [])))
        # Where the source gives no distance but gives coordinates, measure from the centre of the place. A source's
        # own distance can be to another town's centre (trivago lists Vrdnik, 14 km from Maribor, as 0.3 km "to
        # City center"): a figure the straight line beats by more than OTHER_CENTER_KM is not the place's.
        if center and stay.get("lat") is not None:
            line = round(distance_km(center["lat"], center["lon"], stay["lat"], stay["lon"]), 2)
            if near or stay.get("center_km") is None or line > stay["center_km"] + OTHER_CENTER_KM:
                stay["center_km"] = line
                stay["center_km_measured"] = (
                    f"straight line from {center['name']}" if near else "straight line from the centre of the place"
                )
        elif near:  # a source's own figure is to the town's centre, not to this point
            stay["center_km"] = None

    if min_rating is not None:
        if not isinstance(min_rating, (int, float)) or isinstance(min_rating, bool) or not 0 <= min_rating <= 10:
            raise ValueError("min_rating must be a number from 0 to 10")

        def rated(card):
            rating = card["stay"]["rating"]
            return None if rating is None else rating >= min_rating

        cards = hidden.apply(cards, "min_rating", min_rating, rated)
    if min_reviews is not None:
        if type(min_reviews) is not int or min_reviews < 1:
            raise ValueError("min_reviews must be an integer >= 1")

        def reviewed(card):
            reviews = card["stay"]["reviews"]
            return None if reviews is None else reviews >= min_reviews

        cards = hidden.apply(cards, "min_reviews", min_reviews, reviewed)
    for name, value, keep in (("kinds", kinds, True), ("exclude_kinds", exclude_kinds, False)):
        if value is not None:
            chosen = {k.lower() for k in _codes(value, name)}
            if chosen - set(STAY_KINDS):
                raise ValueError(f"{name} must be among: {', '.join(STAY_KINDS)}")
            chosen |= {same for kind in chosen for same in SAME_KIND.get(kind, ())}
            cards = hidden.apply(
                cards, name, sorted(chosen), lambda c, chosen=chosen, keep=keep: (c["stay"]["kind"] in chosen) is keep
            )
    if min_bedrooms is not None:
        if type(min_bedrooms) is not int or min_bedrooms < 1:
            raise ValueError("min_bedrooms must be an integer >= 1")

        def roomy(card):
            count = card["stay"].get("bedrooms")
            return None if count is None else count >= min_bedrooms

        cards = hidden.apply(cards, "min_bedrooms", min_bedrooms, roomy)
    if no_hostels:
        cards = hidden.apply(cards, "no_hostels", True, lambda c: not c["stay"].get("hostel"))
    if sources is not None:
        chosen = {s.lower() for s in _codes(sources, "sources")}

        def listed(card):
            # A property several sources list stays, with only the chosen sources' rates.
            rates = [r for r in card["rates"] if r.get("source", card["stay"]["source"]) in chosen]
            if rates:
                card["rates"] = rates
            return bool(rates)

        cards = hidden.apply(cards, "sources", sorted(chosen), listed)
    if max_total is not None:
        if not isinstance(max_total, (int, float)) or isinstance(max_total, bool) or max_total <= 0:
            raise ValueError("max_total must be a positive number in the currency of the result")
        currency = result["currency"]

        def affordable(card):
            amounts = [(rate, amount(rate, currency)) for rate in card["rates"]]
            rates = [rate for rate, amount in amounts if amount is not None and amount <= max_total]
            if rates:
                card["rates"] = rates
                return True
            return None if any(amount is None for _, amount in amounts) else False

        cards = hidden.apply(cards, "max_total", max_total, affordable)
        # A price whose taxes the source does not state may end above the ceiling.
        untaxed = sum(1 for card in cards if not card["rates"][0].get("all_in"))
        if untaxed:
            hidden.by[-1]["kept_without_stated_taxes"] = untaxed

    if max_center_km is not None:
        if not isinstance(max_center_km, (int, float)) or isinstance(max_center_km, bool) or max_center_km <= 0:
            raise ValueError("max_center_km must be a positive number")

        def near(card):
            km = card["stay"].get("center_km")
            return True if km is None else km <= max_center_km

        cards = hidden.apply(cards, "max_center_km", max_center_km, near)
        # A stay whose place no source states is kept: the bar is there to drop the next town, not the unknown.
        unplaced = sum(1 for card in cards if card["stay"].get("center_km") is None)
        if unplaced:
            hidden.by[-1]["kept_without_distance"] = unplaced
    if free_cancellation is not None:
        if free_cancellation is not True:
            raise ValueError("free_cancellation can only be true: stays that state free cancellation")

        def cancellable(card):
            rates = [rate for rate in card["rates"] if rate.get("free_cancellation") is True]
            if rates:
                card["rates"] = rates
                return True
            return None  # a card that does not say so may still allow it

        cards = hidden.apply(cards, "free_cancellation", True, cancellable)
    if room_contains is not None:
        asked = [room_contains] if isinstance(room_contains, str) else room_contains
        words = [str(w).strip().casefold() for w in asked]
        if not words or not all(words):
            raise ValueError("room_contains cannot be empty or hold an empty word")

        def room_named(card):
            # A card keeps the rates whose room name holds any of the words. A rate without a room name (trivago,
            # a Google search card) does not say; a source shows one room per stay, so other rooms are not seen.
            rates = [r for r in card["rates"] if r.get("room") and any(w in r["room"].casefold() for w in words)]
            if rates:
                card["rates"] = rates
                return True
            return None if any(not r.get("room") for r in card["rates"]) else False

        cards = hidden.apply(cards, "room_contains", words, room_named)
    if price_basis is not None:
        chosen = {str(b).strip().lower() for b in ([price_basis] if isinstance(price_basis, str) else price_basis)}
        if not chosen or chosen - set(BASES):
            raise ValueError(f"price_basis must be among: {', '.join(BASES)}")

        def on_basis(card):
            rates = [r for r in card["rates"] if basis_of(r) in chosen]
            if rates:
                card["rates"] = rates
                return True
            return False

        cards = hidden.apply(cards, "price_basis", sorted(chosen), on_basis)
    if room_contains is not None or price_basis is not None:
        cards.sort(key=lambda c: order(c["rates"][0], result["currency"]))
    if must_have:
        wanted = sorted(
            {str(item).strip().lower() for item in ([must_have] if isinstance(must_have, str) else must_have)}
        )
        if not all(wanted):
            raise ValueError("must_have cannot hold an empty name")

        def equipped(card):
            stay = card["stay"]
            found = all(has_amenity(stay["amenities"], item) for item in wanted)
            # What a card lists is there. What it does not list is unknown until `stay_details` reads the page:
            # a search card carries a few amenities at most.
            return True if found else (False if stay.get("details_read") else None)

        cards = hidden.apply(cards, "must_have", wanted, equipped)
    if sort == "rating":
        cards.sort(key=lambda c: (c["stay"]["rating"] is None, -(c["stay"]["rating"] or 0)))
    elif sort == "reviews":
        cards.sort(key=lambda c: -(c["stay"]["reviews"] or 0))
    elif sort == "center":
        cards.sort(key=lambda c: (c["stay"].get("center_km") is None, c["stay"].get("center_km") or 0))
    elif sort == "value":
        cards = against_peers(cards, result["currency"])
        result["value_rule"] = VALUE_RULE
    result["cards"] = cards
    if hidden.by:
        result["filtered"] = hidden.report()
    bases = _bases(cards)
    if bases:
        result["price_basis"] = bases
    elsewhere = _elsewhere(every_card)
    asked = result.get("query", {})
    moved = asked.get("within_km") is not None and measured_from != (list(asked["near"]) if asked.get("near") else None)
    looser = [
        f"{'max_center_km' if name == 'within_km' else name} {asked[name]}"
        for name, now, looser_than in (
            ("min_rating", min_rating, lambda a, b: b is None or b < a),
            ("max_total", max_total, lambda a, b: b is None or b > a),
            ("within_km", max_center_km, lambda a, b: moved or b is None or b > a),
        )
        if asked.get(name) is not None and looser_than(asked[name], now)
    ]
    if looser:
        result["searched_with"] = (
            f"the sources were asked only for stays within {', '.join(looser)}: this view cannot show what they "
            "left out; search again with the looser bar"
        )
    result["coverage"] = funnel(result.get("sources", []), every_card, cards, hidden)
    shortlist(result, limit)
    result["shown"]["sorted_by"] = sort
    result["report"] = brief(result.get("sources", []), result.get("source_selection"))
    result["report"]["limits"] += elsewhere + _place_notes(result.get("center"), every_card, bool(near))
    return result


def listed_by(card: dict) -> list[str]:
    return list(dict.fromkeys(entry["source"] for entry in card.get("listed_on") or [card["stay"]]))


# Why a source's read is not known to be whole, for a person. The source's own notes have the detail.
WHY_NOT_ALL = {
    "no_count": "the site gives no total and no way to prove that everything was read",
    "pages": "one search may read no more pages",
    "budget": "our own request budget for the site ran out",
    "time": "the time for one answer ran out",
    "refused": "the site refused a page",
    "fault": "the site failed on a page",
    "ceiling": "the site's price filter goes by another price than it shows",
    "end": "its list was read to the end, yet it counts more: its filter goes by another price than it shows",
    "stray": "the site answered a page with something else",
    "crowded": "one price holds more stays than a list shows",
}


def funnel(reports: list[dict], every: list[dict], kept: list[dict], hidden: Hidden) -> list[dict]:
    """Source by source: how much of the site was read, what its own filters were asked for, what each of ours then
    hid, and how many stays are left. The answer to "did you look at everything?"."""
    table = []
    for report in reports:
        source, cover = report["source"], report.get("coverage") or {}
        mine = [card for card in every if source in listed_by(card)]
        line = {
            "source": source,
            "status": report["status"],
            "read": cover.get("read", len(mine)),
            "site_counts": cover.get("counted"),
            "everything_read": bool(cover.get("complete")),
            "site_filtered_by": list(cover.get("applied") or ()),
            "with_price": len(mine),
            "hidden_by": hidden.per_source.get(source, {}),
            "left": sum(1 for card in kept if source in listed_by(card)),
            "pages_opened": sum(1 for card in mine if card["stay"].get("details_read")),
        }
        if report["status"] not in ("ok", "empty"):
            line["why"] = report.get("reason")
        elif not cover.get("complete"):
            line["why"] = WHY_NOT_ALL.get(cover.get("why") or "", "no price ceiling was asked, so not everything was read")
            if goes_on_from(report) is not None:
                line["everything_under_eur"] = round(cover["reached_eur"])
                line["goes_on"] = "resume_search reads on from there"
        table.append(line)
    return table


PEERS = 5
VALUE_RULE = (
    f"each stay's cheapest price set against the median of the stays of this search alike to it: the same star "
    f"class (or kind, for stays other than hotels), the same whole rating point, the same price basis; only in a "
    f"group of at least {PEERS}. A hotel without a star class is set against nothing: a budget chain and a palace "
    f"would be peers. Measured by travel-ops on this search alone, not a discount any site gives"
)


def against_peers(cards: list[dict], currency: str) -> list[dict]:
    """Stays set against the stays alike to them in the same search, cheapest against their peers first; a stay
    with fewer than `PEERS` alike (itself included), or a hotel without a star class, is not set against anything
    and follows, cheapest first. Each
    one set gets `value`: how far below its peers' median it is (negative when above), the median, how many."""
    priced, alike = {}, {}
    for index, card in enumerate(cards):
        found = cheapest(card, currency)
        if found is None:
            continue
        price, rate = found
        stay = card["stay"]
        rating = stay.get("rating")
        priced[index] = price
        if stay.get("stars"):
            group = {"stars": stay["stars"]}
        elif stay["kind"] != "hotel":
            group = {"kind": stay["kind"]}
        else:
            continue
        group |= {"rating_band": int(rating) if rating is not None else None, "price_basis": basis_of(rate)}
        alike.setdefault(tuple(group.items()), []).append(index)
    ratio = {}
    for group, members in alike.items():
        if len(members) < PEERS:
            continue
        middle = median(priced[i] for i in members)
        cents = Decimal(str(middle)).quantize(Decimal("0.01"), ROUND_HALF_UP).normalize()
        for i in members:
            ratio[i] = priced[i] / middle
            cards[i]["value"] = {
                "percent_below_peers": round((1 - ratio[i]) * 100),
                "peer_median": {"amount": format(cents, "f"), "currency": currency},
                "peers": len(members),
                "alike": dict(group),
            }
    ranked = sorted(
        range(len(cards)),
        key=lambda i: (i not in ratio, ratio.get(i, 0.0), i not in priced, priced.get(i, 0.0)),
    )
    return [cards[i] for i in ranked]


def _place_notes(center: dict | None, cards: list[dict], near: bool) -> list[str]:
    """What the point measured from leaves open: a name that several places far apart share, a namesake (the
    mountain of a city of the same name) that the stays may cluster around, a `near` far from the town."""
    if not center:
        return []
    notes = [center["ambiguous"]] if center.get("ambiguous") else []
    if near and center.get("km_from_town", 0) > FAR_KM / 2:
        notes.append(
            f"the point measured from, {center['name']}, is {round(center['km_from_town'])} km from the centre of the "
            "place searched: check that `near` names a point in that town"
        )
    placed = [(c["stay"]["lat"], c["stay"]["lon"]) for c in cards if c["stay"].get("lat") is not None]
    for other in [] if center.get("ambiguous") else center.get("other_candidates", []):
        nearer = sum(
            1
            for spot in placed
            if distance_km(*spot, other["lat"], other["lon"]) < distance_km(*spot, center["lat"], center["lon"])
        )
        notes.append(
            f"{center.get('asked', center['name'])} also names {other['name']} ({other['kind']}, {other['within']}), "
            f"{other['km']} km from the point measured from"
            + (f"; {nearer} of {len(placed)} placed stays are nearer to it" if nearer else "")
            + f'; pass near="{other["name"]}, {other["within"].split(",")[0]}" to measure from it'
        )
    return notes


def _bases(cards: list[dict]) -> dict | None:
    """How many cards are priced on each basis, by the rate that ranks them; said only when the bases differ, since
    a price before taxes or with taxes not stated is then ranked against totals with taxes."""
    counts = {basis: 0 for basis in BASES}
    for card in cards:
        if card["rates"]:
            counts[basis_of(card["rates"][0])] += 1
    if sum(1 for n in counts.values() if n) < 2:
        return None
    return {
        **{basis: n for basis, n in counts.items() if n},
        "note": "prices on different bases are ranked together: a price before taxes or with taxes not stated may "
        "end higher at payment; `price_basis` in refine_stays keeps one basis",
    }


FAR_KM = 100


def _elsewhere(cards: list[dict]) -> list[str]:
    """A source whose every placed stay is far from the place answered for another one (Airbnb sent Vancouver for
    "Shanghai, China", 2026-10-08). The distance filter hides them; this says why that source has nothing."""
    by_source: dict[str, list[float]] = {}
    for card in cards:
        km = card["stay"].get("center_km")
        if km is not None:
            by_source.setdefault(card["stay"]["source"], []).append(km)
    return [
        f"{source}: all {len(kms)} of its stays are {round(min(kms))} km or more from the place: it answered for "
        "another place, so it has nothing here"
        for source, kms in by_source.items()
        if len(kms) >= 3 and min(kms) > FAR_KM
    ]


GROUND_SORTS = ("price", "duration", "departure")


def ground_view(
    result: dict,
    *,
    limit: int = 10,
    modes: list[str] | None = None,
    depart_after: str | None = None,
    depart_before: str | None = None,
    max_changes: int | None = None,
    max_price: float | None = None,
    sources: list[str] | None = None,
    sort: str = "price",
) -> dict:
    """Trains and buses. Times are local to the station, as the source printed them."""
    if sort not in GROUND_SORTS:
        raise ValueError(f"sort must be one of {', '.join(GROUND_SORTS)}")
    result = dict(result, cards=[dict(c) for c in result["cards"]])
    cards, hidden = result["cards"], Hidden()
    if modes is not None:
        wanted = {m.strip().lower() for m in (modes.split(",") if isinstance(modes, str) else modes)}
        cards = hidden.apply(cards, "modes", sorted(wanted), lambda c: set(c["modes"]) <= wanted)
    for name, value, keep in (
        ("depart_after", depart_after, lambda at, bar: at >= bar),
        ("depart_before", depart_before, lambda at, bar: at <= bar),
    ):
        if value is not None:
            bar = _clock(value, name)
            cards = hidden.apply(
                cards, name, bar, lambda c, keep=keep, bar=bar: keep(c["rides"][0]["departs"][11:16], bar)
            )
    if max_changes is not None:
        if type(max_changes) is not int or max_changes < 0:
            raise ValueError("max_changes must be a whole number from 0")
        cards = hidden.apply(cards, "max_changes", max_changes, lambda c: c["changes"] <= max_changes)
    if sources is not None:
        chosen = {s.strip().lower() for s in (sources.split(",") if isinstance(sources, str) else sources)}
        cards = hidden.apply(cards, "sources", sorted(chosen), lambda c: c["fares"][0]["source"] in chosen)
    if max_price is not None:
        if not isinstance(max_price, (int, float)) or isinstance(max_price, bool) or max_price <= 0:
            raise ValueError("max_price must be a positive number in the currency of the result")

        def affordable(card):
            value = amount(card["fares"][0], result["currency"])
            return None if value is None else value <= max_price

        cards = hidden.apply(cards, "max_price", max_price, affordable)
    cards.sort(key=lambda c: order(c["fares"][0], result["currency"]))
    if sort == "duration":
        cards.sort(key=lambda c: (c["duration_min"] is None, c["duration_min"] or 0))
    elif sort == "departure":
        cards.sort(key=lambda c: c["rides"][0]["departs"][:16])
    result["cards"] = cards
    if hidden.by:
        result["filtered"] = hidden.report()
    shortlist(result, limit, varied=False)
    result["shown"]["sorted_by"] = sort
    result["report"] = brief(result.get("sources", []), result.get("source_selection"))
    return result
