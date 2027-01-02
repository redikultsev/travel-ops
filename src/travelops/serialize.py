"""Plain JSON search results shared by the command line and MCP tools."""

from __future__ import annotations

from dataclasses import asdict

from .cards import order
from .core.common import Link
from .core.flights import Fare, Segment
from .core.money import Money, Rates, UnknownCurrency
from .core.stays import Rate
from .search import FlightSearch, GroundSearch, StaySearch


def money_json(money: Money) -> dict:
    return {"amount": str(money.amount), "currency": money.currency}


def converted_json(money: Money, rates: Rates, currency: str) -> dict | None:
    try:
        return money_json(rates.convert(money, currency))
    except UnknownCurrency:
        return None


def link_json(link: Link | None) -> dict | None:
    return {"url": link.url, "kind": link.kind} if link else None


def segment_json(segment: Segment) -> dict:
    return {
        "carrier": segment.carrier,
        "flight": segment.flight,
        "origin": segment.origin,
        "destination": segment.destination,
        "departs": segment.departs.isoformat(),
        "arrives": segment.arrives.isoformat(),
        "operating": segment.operating,
    }


def fare_json(fare: Fare, rates: Rates, currency: str) -> dict:
    return {
        "price": money_json(fare.price),
        "converted": converted_json(fare.price, rates, currency),
        "seller": fare.seller,
        "source": fare.source,
        "cabin": fare.cabin,
        "baggage": {
            "checked": fare.baggage.checked,
            "checked_kg": fare.baggage.checked_kg,
            "carry_on": fare.baggage.carry_on,
        },
        "link": link_json(fare.link),
        "seen_at": fare.seen_at.isoformat(),
        "refundable": fare.refundable,
        "fare_name": fare.fare_name,
        "tickets": fare.tickets,
    }


def flight_search_json(search: FlightSearch, rates: Rates) -> dict:
    query = search.query
    cards = []
    for card in search.cards:
        itinerary = card.itinerary
        route = []
        for segment in itinerary.segments():
            if not route or route[-1] != segment.origin:
                route.append(segment.origin)
            route.append(segment.destination)
        cards.append(
            {
                "outbound": [segment_json(s) for s in itinerary.outbound],
                "inbound": [segment_json(s) for s in itinerary.inbound],
                "route": route,
                "stops": itinerary.stops(),
                "airport_changes": [list(pair) for pair in itinerary.airport_changes()],
                # A round trip that lands at one airport and leaves from another, or comes home to another.
                "open_jaw": itinerary.open_jaw() if itinerary.inbound else None,
                "duration_min": int(itinerary.duration().total_seconds() / 60),
                "return_duration_min": int(itinerary.duration(inbound=True).total_seconds() / 60)
                if itinerary.inbound
                else None,
                "groups": [
                    {
                        # Fares in one group are the same product: same cabin, same answer to "is a checked bag
                        # included" (true, false, or null when the source did not say).
                        "cabin": group.key[0],
                        "checked_bag": group.key[1],
                        "fares": [fare_json(f, rates, search.currency) for f in group.fares],
                    }
                    for group in card.groups
                ],
            }
        )
    return {
        "query": {
            "origins": list(query.origins),
            "destinations": list(query.destinations),
            "depart": query.depart.isoformat(),
            "return": query.return_.isoformat() if query.return_ else None,
            "flex_days": query.flex_days,
            "adults": query.adults,
            "children": query.children,
            "infants": query.infants,
            "cabin": query.cabin,
        },
        "currency": search.currency,
        "rates_day": rates.day,
        "cards": cards,
        "sources": [report_json(report) for report in search.reports],
        # Flights a source listed without an offer, such as Google's unpriced rows: for `flight_schedule` only.
        "listed": [{"source": source, "flights": [segment_json(s) for s in leg]} for source, leg in search.listed],
    }


def rate_json(rate: Rate, nights: int, rates: Rates, currency: str) -> dict:
    per_night = rate.per_night(nights)
    all_in = rate.all_in()
    return {
        "total": money_json(rate.total),
        "converted": converted_json(rate.total, rates, currency),
        # `total` is the price the source shows first. `extra_charges` are the taxes and fees it lists on top
        # (zero when included, null when it does not say), and `all_in` is their sum when both are known.
        "extra_charges": money_json(rate.charges) if rate.charges else None,
        "all_in": money_json(all_in) if all_in else None,
        "all_in_converted": converted_json(all_in, rates, currency) if all_in else None,
        # What the price that counts holds, as the source states it; the total charged is seen only at payment.
        "price_basis": rate.price_basis(),
        "fees_included": rate.fees_included,
        "per_night": money_json(per_night),
        "per_night_converted": converted_json(per_night, rates, currency),
        "seller": rate.seller,
        "source": rate.source,
        "link": link_json(rate.link),
        "seen_at": rate.seen_at.isoformat(),
        "free_cancel_until": rate.free_cancel_until.isoformat() if rate.free_cancel_until else None,
        "free_cancellation": rate.free_cancellation,
        "pay_at_property": rate.pay_at_property,
        "meals": rate.meals,
        "room": rate.room,
        # What the site says the rate is off, and against what: its word, not a saving travel-ops measured.
        "site_claims": (
            {"percent": c.percent, "against": c.against, "was": money_json(c.was) if c.was else None}
            if (c := rate.claim)
            else None
        ),
        # A price seen under the user's sign-in is theirs (a member price), and the deals the site names on it.
        "signed_in": rate.signed_in,
        "deals": list(rate.deals),
    }


def stay_search_json(search: StaySearch, rates: Rates) -> dict:
    query = search.query
    return {
        "query": {
            "place": query.place,
            "checkin": query.checkin.isoformat(),
            "checkout": query.checkout.isoformat(),
            "adults": query.adults,
            "children": query.children,
            "rooms": query.rooms,
            # What the sources were asked to keep to: a view with looser bars cannot show what they left out.
            "min_rating": query.min_rating,
            "max_total": query.max_total,
            "must_have": list(query.must_have),
            **({"within_km": query.within_km} if query.within_km else {}),
            **({"near": list(query.near)} if query.near else {}),
        },
        "currency": search.currency,
        "rates_day": rates.day,
        "cards": [
            {
                "stay": {
                    "source": card.stay.source,
                    "source_id": card.stay.source_id,
                    "name": card.stay.name,
                    "kind": card.stay.kind,
                    "lat": card.stay.lat,
                    "lon": card.stay.lon,
                    "rating": card.stay.rating,
                    "reviews": card.stay.reviews,
                    "district": card.stay.district,
                    "center_km": card.stay.center_km,
                    # The class one of its sources states: listings of one property seldom disagree on it.
                    "stars": next((s.stars for s in card.listed or [card.stay] if s.stars), None),
                    "photos": list(card.stay.photos),
                    "amenities": list(card.stay.amenities),
                },
                # The same property as each source lists it: its rates below come from all of them.
                "listed_on": [
                    {k: getattr(s, k) for k in ("source", "source_id", "name", "rating", "reviews")}
                    for s in card.listed or [card.stay]
                ],
                "nights": query.nights,
                "rates": [rate_json(rate, query.nights, rates, search.currency) for rate in card.rates],
            }
            for card in search.cards
        ],
        "sources": [report_json(report) for report in search.reports],
    }


def ground_search_json(search: GroundSearch, rates: Rates) -> dict:
    query, currency = search.query, search.currency
    cards = []
    for offer in search.offers:
        cards.append(
            {
                "rides": [
                    {
                        "mode": r.mode,
                        "from": r.origin,
                        "to": r.destination,
                        "departs": r.departs.isoformat(),
                        "arrives": r.arrives.isoformat(),
                        "carrier": r.carrier,
                        "number": r.number,
                    }
                    for r in offer.rides
                ],
                "modes": sorted({mode for r in offer.rides for mode in r.mode.split("+")}),
                "changes": len(offer.rides) - 1 if offer.changes is None else offer.changes,
                "duration_min": offer.duration_min(),
                "rating": offer.rating,
                "reviews": offer.reviews,
                "fares": [
                    {
                        "price": money_json(offer.price),
                        "converted": converted_json(offer.price, rates, currency),
                        "price_from": offer.price_from,
                        "classes_per_seat": {k: money_json(v) for k, v in offer.classes.items()},
                        "seller": offer.seller,
                        "source": offer.source,
                        "link": link_json(offer.link),
                        "seen_at": offer.seen_at.isoformat(),
                    }
                ],
            }
        )
    cards.sort(key=lambda c: order(c["fares"][0], currency))
    return {
        "query": {
            "origin": query.origin,
            "destination": query.destination,
            "depart": query.depart.isoformat(),
            "adults": query.adults,
            "children": query.children,
            "modes": list(query.modes),
        },
        "currency": currency,
        "rates_day": rates.day,
        "cards": cards,
        "sources": [report_json(report) for report in search.reports],
    }


def _leg_key(segments: list[dict]) -> tuple:
    return tuple((s["flight"], s["departs"]) for s in segments)


def _varied(cards: list[dict], count: int, currency: str) -> list[dict]:
    """The cheapest cards, but each must bring a flight not shown yet: five round trips that differ only in one
    leg are one choice, not five. Cards arrive cheapest first; what is left over fills the remaining places."""
    if not cards or "inbound" not in cards[0]:
        return cards[:count]
    picked, rest, seen_out, seen_back = [], [], set(), set()
    # The cheapest way into every airport comes first: an answer that shows one airport only looks as if the
    # other had no flights.
    airports = {}
    for card in cards:
        airports.setdefault(card["outbound"][-1]["destination"], card)
    reserved = list(airports.values())[:count] if len(airports) > 1 else []
    for card in cards:
        out, back = _leg_key(card["outbound"]), _leg_key(card["inbound"])
        mine = any(card is r for r in reserved)
        room = len(picked) + sum(1 for r in reserved if not any(r is p for p in picked)) < count
        if mine or (room and (out not in seen_out or (back and back not in seen_back))):
            picked.append(card)
            seen_out.add(out)
            seen_back.add(back)
        else:
            rest.append(card)
    return sorted(picked + rest[: count - len(picked)], key=lambda c: order(c["groups"][0]["fares"][0], currency))


def leg_options(result: dict, limit: int = 8) -> dict:
    """For a round trip: every outbound and every return on offer, each with the cheapest round trip it is part
    of. The shortlist shows pairs; this shows what the pairs are made of. Call it before `shortlist`."""
    if not any(card["inbound"] for card in result["cards"]):
        return result
    currency = result["currency"]
    for name, legs in (("outbound_options", "outbound"), ("return_options", "inbound")):
        best: dict[tuple, dict] = {}
        for card in result["cards"]:
            fare = card["groups"][0]["fares"][0]
            key = _leg_key(card[legs])
            if key and (key not in best or order(fare, currency) < order(best[key]["cheapest_round_trip"], currency)):
                segments = card[legs]
                best[key] = {
                    "flights": [s["flight"] for s in segments],
                    "origin": segments[0]["origin"],
                    "destination": segments[-1]["destination"],
                    "departs": segments[0]["departs"],
                    "arrives": segments[-1]["arrives"],
                    "stops": len(segments) - 1,
                    "cheapest_round_trip": {k: fare[k] for k in ("price", "converted", "seller", "link", "seen_at")},
                }
        options = sorted(best.values(), key=lambda o: order(o["cheapest_round_trip"], currency))[:limit]
        result[name] = sorted(options, key=lambda o: o["departs"])
        result[f"{name}_total"] = len(best)
    return result


REST_AT_MOST = 300


def _price_row(card: dict, currency: str) -> list | None:
    from .cards import cheapest

    found = cheapest(card, currency)
    if found is None:
        offer = next(iter(offers_of(card)), None)
        money = offer and (offer.get("all_in") or offer.get("price") or offer.get("total"))
        return [money["amount"], money["currency"], offer.get("seller")] if money else None
    value, offer = found
    return [round(value, 2), currency, offer.get("seller")]


def report_json(report) -> dict:
    """A source's report; `coverage` only where the source can say how much of the site it read."""
    out = asdict(report)
    out.pop("listed", None)  # schedule evidence, kept beside the report
    if out.get("coverage") is None:
        out.pop("coverage", None)
    if out.get("retry_after") is None:
        out.pop("retry_after", None)  # said only when a retry has to wait
    return out


def offers_of(card: dict) -> list[dict]:
    from .cards import offers

    return offers(card)


def _by_source(card: dict, currency: str, own: str = "") -> dict:
    """A card several sources sell: each one's cheapest price, with its stated taxes when stated, so the comparison
    is in the line itself."""
    from .cards import amount

    best: dict[str, float] = {}
    for offer in offers_of(card):
        value = amount(offer, currency)
        source = offer.get("source", own)
        if value is not None and (source not in best or value < best[source]):
            best[source] = value
    return {source: round(value, 2) for source, value in best.items()}


def row(card: dict, currency: str) -> dict:
    """A card in one short line, for the cards past the detailed ones: enough to choose which to look at."""
    try:
        price = _price_row(card, currency)
    except (AttributeError, KeyError, TypeError):
        price = None
    if "stay" in card:
        stay = card["stay"]
        line = {
            "name": stay["name"],
            "sources": [entry["source"] for entry in card.get("listed_on") or [stay]],
            "price": price,
            "rating": stay.get("rating"),
            "reviews": stay.get("reviews"),
            "km": stay.get("center_km"),
            "kind": stay.get("kind"),
        }
        if len(line["sources"]) > 1:
            line["by_source"] = _by_source(card, currency, stay["source"])
        return line
    if "outbound" in card:
        legs = [card["outbound"], card.get("inbound") or []]
        line = {
            "flights": [" ".join(s["flight"] for s in leg) for leg in legs if leg],
            "departs": [leg[0]["departs"][:16] for leg in legs if leg],
            "stops": card.get("stops"),
            "hours": round(card["duration_min"] / 60, 1) if card.get("duration_min") is not None else None,
            "price": price,
        }
        sellers = _by_source(card, currency)
        if len(sellers) > 1:
            line["by_source"] = sellers
        return line
    rides = card.get("rides") or []
    return {
        "modes": card.get("modes"),
        "departs": rides[0]["departs"][:16] if rides else None,
        "arrives": rides[-1]["arrives"][:16] if rides else None,
        "changes": card.get("changes"),
        "price": price,
    }


def shortlist(result: dict, cards: int, offers: int = 5, photos: int = 3, varied: bool = True) -> dict:
    """Cut a result to its first cards and sellers, saying how much was left out. Cards arrive sorted; `varied`
    is for an order by price, where near-copies of one round trip would otherwise fill the list. The cards past
    the first ones come along as one short line each (`rest`), in the same order, so that a choice is made from
    all that passed the filters and not from the first page."""
    total = len(result["cards"])
    every = list(result["cards"])
    by_source: dict[str, int] = {}
    for card in result["cards"]:
        if "stay" in card:
            by_source[card["stay"]["source"]] = by_source.get(card["stay"]["source"], 0) + 1
    result["cards"] = _varied(result["cards"], cards, result["currency"]) if varied else result["cards"][:cards]
    for card in result["cards"]:
        for holder in card.get("groups", [card]):
            key = "fares" if "fares" in holder else "rates"
            holder[f"{key}_total"] = len(holder[key])
            holder[key] = holder[key][:offers]
        if "stay" in card:
            card["stay"]["photos_total"] = len(card["stay"]["photos"])
            card["stay"]["photos"] = card["stay"]["photos"][:photos]
    detailed = {id(card) for card in result["cards"]}
    rest = [card for card in every if id(card) not in detailed]
    result["rest"] = [row(card, result["currency"]) for card in rest[:REST_AT_MOST]]
    result["shown"] = {
        "cards": len(result["cards"]),
        "rest": len(result["rest"]),
        "of": total,
        "offers_per_group_at_most": offers,
    }
    if len(rest) > REST_AT_MOST:
        result["shown"]["rest_cut"] = f"{len(rest) - REST_AT_MOST} more passed the filters: narrow them to see"
    if "filtered" in result:
        result["shown"]["of_counts"] = "cards left after `filtered`"
    if by_source:
        result["shown"]["of_by_source"] = by_source
    return result
