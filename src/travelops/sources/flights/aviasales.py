"""Aviasales transport implemented from docs/sources/aviasales.md."""

from __future__ import annotations

import json
from itertools import product
from urllib.parse import urlsplit

from datetime import datetime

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
    is_airport,
)
from ...core.money import Money
from ...net.client import Blocked
from ..base import Context, ParseError, Parsed

START = "https://tickets-api.aviasales.ru/search/v2/start"
SITE = "https://www.aviasales.ru"
CLASSES = {"economy": "Y", "premium_economy": "W", "business": "C", "first": "F"}
MAX_POLLS = 12
RESULTS = r"/search/(v2/start|v3\.2/results)"
# How long the results page is watched for its own search to finish: it polls until the final stamp.
PAGE_PATIENCE = 90
WAF_COOKIE = "aws-waf-token"
# What a search is answered before the page has its anti-bot token. The page then earns one and asks again.
REFUSED = b"access denied"


def challenge(response) -> str | None:
    # Search answers are JSON; an HTML page in their place is the anti-bot. Words inside JSON prove nothing.
    if response.body.lstrip()[:1] == b"<":
        return "Aviasales returned an anti-bot page instead of results"
    return None


def results_page(query: FlightQuery, origin: str, destination: str) -> str:
    route = f"{origin}{query.depart:%d%m}{destination}"
    if query.return_:
        route += f"{query.return_:%d%m}"
    return f"{SITE}/search/{route}{query.adults}"


def results_link(query: FlightQuery, origin: str, destination: str) -> Link | None:
    """The results page for this route and dates. Only the party and cabin whose URL form was observed."""
    if query.children or query.infants or query.cabin != "economy":
        return None
    return Link(results_page(query, origin, destination), "results")


def answers(body: bytes) -> list[dict]:
    """The result objects of one answer the page received; a 304 or anything else is none."""
    try:
        payload = json.loads(body)
    except ValueError:
        return []
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


def everything(bodies: list[bytes]) -> str | None:
    """The page shows the first tickets and loads more on request. Once its search is done, the page asks once
    more for all of them from the start (`limit` 1000, stamp 0), with its own token, as its "show more" does."""
    for body in bodies:
        try:
            start = json.loads(body)
        except ValueError:
            continue
        if isinstance(start, dict) and start.get("search_id") and start.get("results_url"):
            host = urlsplit(f"https://{start['results_url']}").hostname or ""
            if not host.endswith(".aviasales.ru"):
                return None
            ask = json.dumps(
                {
                    "search_id": start["search_id"],
                    "limit": 1000,
                    "price_per_person": False,
                    "search_by_airport": False,
                    "last_update_timestamp": 0,
                }
            )
            return f"""async () => {{
                const token = (document.cookie.match(/aws-waf-token=([^;]+)/) || [])[1];
                const headers = {{"content-type": "application/json", "x-client-type": "web"}};
                if (token) headers["x-aws-waf-token"] = token;
                const r = await fetch("https://{host}/search/v3.2/results",
                    {{method: "POST", credentials: "include", headers, body: {json.dumps(ask)}}});
                return r.ok ? await r.text() : "";
            }}"""
    return None


def finished(bodies: list[bytes]) -> bool:
    """Whether the search has reached its final stamp: an answer whose `last_update_timestamp` is 0."""
    return any(items and items[0].get("last_update_timestamp") == 0 for items in map(answers, bodies))


class Source:
    name = "aviasales"

    def max_requests(self, query: FlightQuery) -> int:
        return 1 + (1 + MAX_POLLS) * len(query.origins) * len(query.destinations)

    def typical_requests(self, query: FlightQuery) -> int:
        # The browser warm-up, then per route a start and usually one or two polls.
        return 1 + 3 * len(query.origins) * len(query.destinations)

    async def fetch(self, query: FlightQuery, ctx: Context) -> list[bytes]:
        if query.cabin not in CLASSES:
            raise ValueError(f"unsupported cabin: {query.cabin}")
        pairs = list(product(query.origins, query.destinations))
        if results_link(query, *pairs[0]) is not None:
            # The results page searches by itself and polls until done; its own answers are read, so nothing
            # carries its token out of the browser (a token replayed over HTTP drew a 403 on 2026-10-08).
            return [await self._page(query, origin, destination, ctx) for origin, destination in pairs]
        # The site's own results page is where the anti-bot issues its token; the token is short-lived.
        session = await ctx.browser.get(
            self.name, results_page(query, *pairs[0]), engine="camoufox", ready_cookie=WAF_COOKIE, max_age=240
        )
        headers = {
            "origin": SITE,
            "referer": SITE + "/",
            "x-web-client": "web_desktop",
            "x-client-type": "web",
            "user-agent": session.user_agent,
            "x-aws-waf-token": session.cookies[WAF_COOKIE],
            "x-origin-cookie": "; ".join(f"{key}={value}" for key, value in session.cookies.items()),
        }
        common = {
            "headers": headers,
            "cookies": session.cookies,
            "impersonate": session.impersonate,
            "blocked_if": challenge,
        }
        raws = []
        try:
            for origin, destination in pairs:
                raws.append(await self._search(query, origin, destination, ctx, common))
        except Blocked:
            ctx.browser.drop(self.name)
            raise
        return raws

    async def _page(self, query: FlightQuery, origin: str, destination: str, ctx: Context) -> bytes:
        bodies = await ctx.browser.search(
            self.name,
            results_page(query, origin, destination),
            RESULTS,
            until=finished,
            patience=PAGE_PATIENCE,
            then=everything,
        )
        responses = [item for body in bodies for item in answers(body)]
        if not responses:
            if all(body.strip() == REFUSED for body in bodies):
                raise Blocked("Aviasales refused its page's search (access denied), and the page did not get past it")
            raise ParseError("the Aviasales results page received no results")
        return json.dumps(
            {"origin": origin, "destination": destination, "complete": finished(bodies), "responses": responses}
        ).encode()

    async def _search(self, query: FlightQuery, origin: str, destination: str, ctx: Context, common: dict) -> bytes:
        directions = [
            {
                "origin": origin,
                "destination": destination,
                "date": query.depart.isoformat(),
                "is_origin_airport": False,
                "is_destination_airport": False,
            }
        ]
        if query.return_:
            directions.append(
                {
                    "origin": destination,
                    "destination": origin,
                    "date": query.return_.isoformat(),
                    "is_origin_airport": False,
                    "is_destination_airport": False,
                }
            )
        response = await ctx.net.request(
            self.name,
            "POST",
            START,
            json={
                "search_params": {
                    "directions": directions,
                    "passengers": {"adults": query.adults, "children": query.children, "infants": query.infants},
                    "trip_class": CLASSES[query.cabin],
                },
                "market_code": "ru",
                "marker": "direct",
                "citizenship": "RU",
                "currency_code": "rub",
                "languages": {"ru": 1},
                "brand": "AS",
            },
            **common,
        )
        try:
            start = response.json()
            search_id, results_host = start["search_id"], start["results_url"]
            address = urlsplit(results_host if "://" in results_host else f"https://{results_host}")
            host = address.hostname or ""
            if address.scheme != "https" or address.username or address.password or not host.endswith(".aviasales.ru"):
                raise ParseError("unexpected Aviasales results host")
            url = f"https://{host}/search/v3.2/results"
        except (KeyError, TypeError, ValueError) as exc:
            raise ParseError("missing Aviasales start identifiers") from exc
        responses, stamp, complete = [], 0, False
        for _ in range(MAX_POLLS):
            response = await ctx.net.request(
                self.name,
                "POST",
                url,
                json={
                    "search_id": search_id,
                    "limit": 1000,
                    "price_per_person": False,
                    "search_by_airport": False,
                    "last_update_timestamp": stamp,
                },
                **common,
            )
            if response.status == 304:
                continue
            try:
                payload = response.json()
                if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
                    raise ValueError("expected a list of result objects")
                responses += payload
                stamp = payload[0].get("last_update_timestamp")
            except (ValueError, TypeError) as exc:
                raise ParseError("Aviasales results are not a list of objects") from exc
            if stamp == 0:
                complete = True
                break
        if not responses:
            raise TimeoutError("Aviasales did not return results within the poll limit")
        # Every answer of one search is kept: later answers may carry only what changed since the stamp.
        return json.dumps(
            {"origin": origin, "destination": destination, "complete": complete, "responses": responses}
        ).encode()

    def parse(self, raws: list[bytes], query: FlightQuery, seen_at: datetime) -> Parsed:
        offers, notes = [], []
        left_out: dict[str, set[tuple]] = {}
        for raw in raws:
            try:
                search = json.loads(raw)
                payloads = search["responses"]
                if not isinstance(payloads, list):
                    raise ValueError("expected a list of responses")
                link = results_link(query, search["origin"], search["destination"])
                if not search["complete"]:
                    notes.append("partial results: polling stopped before the search completed")
                if link is None:
                    notes.append("no results link: its form is known only for an economy search without children")
                for payload in payloads:
                    tickets, flights = payload["tickets"], payload["flight_legs"]
                    if not isinstance(tickets, list) or not isinstance(flights, list):
                        raise ValueError("expected tickets and flight_legs lists")
                    agents = payload.get("agents") or {}
                    if len(tickets) >= 1000:
                        notes.append(f"results cap reached: {len(tickets)} tickets; total unknown")
                    for ticket in tickets:
                        # Between some cities Aviasales also sells trains, with station codes in place of airports.
                        used = [flights[index] for leg in ticket["segments"] for index in leg["flights"]]
                        ground = {
                            kind
                            for flight in used
                            if (kind := (flight.get("equipment") or {}).get("type")) not in (None, "plane")
                        }
                        if ground:
                            # The same ticket can arrive in several answers: count it once.
                            route = tuple(
                                (flight["origin"], flight["destination"], flight["local_departure_date_time"])
                                for flight in used
                            )
                            for kind in ground:
                                left_out.setdefault(kind, set()).add(route)
                            continue
                        legs, identifiers = [], []
                        for leg in ticket["segments"]:
                            chain = []
                            for index in leg["flights"]:
                                flight = flights[index]
                                designator = flight["operating_carrier_designator"]
                                carrier = designator["carrier"].upper()
                                chain.append(
                                    Segment(
                                        carrier,
                                        flight_number(carrier, designator["number"]),
                                        flight["origin"],
                                        flight["destination"],
                                        at_airport(flight["local_departure_date_time"], flight["origin"]),
                                        at_airport(flight["local_arrival_date_time"], flight["destination"]),
                                        operating=carrier,
                                    )
                                )
                                identifiers.append(str(index))
                            if not chain:
                                raise ValueError("empty ticket leg")
                            legs.append(tuple(chain))
                        if not 1 <= len(legs) <= 2:
                            raise ValueError("expected one or two ticket legs")
                        itinerary = Itinerary(legs[0], legs[1] if len(legs) == 2 else ())
                        # A search for SAW also brings flights into IST, which the SAW page does not list: such a
                        # ticket gets the page of its own airport. A city code (MOW) already covers its airports.
                        ends = [
                            asked if asked == actual or not is_airport(asked) else actual
                            for asked, actual in (
                                (search["origin"], legs[0][0].origin),
                                (search["destination"], legs[0][-1].destination),
                            )
                        ]
                        ticket_link = link and results_link(query, *ends)
                        for proposal in ticket["proposals"]:
                            price = proposal["price"]
                            terms = [proposal.get("flight_terms", {}).get(index, {}) for index in identifiers]
                            bags = [term.get("baggage", {}) for term in terms]
                            hands = [term.get("handbags", {}).get("count") for term in terms]
                            counts = [bag.get("count") for bag in bags]
                            weights = [bag.get("weight") for bag in bags]
                            checked = min(counts) if all(x is not None for x in counts) else None
                            checked_kg = min(weights) if all(x is not None for x in weights) else None
                            carry_on = all(x > 0 for x in hands) if all(x is not None for x in hands) else None
                            classes = {cabin(term.get("trip_class")) for term in terms}
                            normalized = next(iter(classes)) if len(classes) == 1 else None
                            info = terms[0].get("additional_tariff_info", {})
                            refundable = info.get("return_before_flight", {}).get("available")
                            # Aviasales is a metasearch: the agency that takes the money is the seller.
                            gate = (agents.get(str(proposal.get("agent_id"))) or {}).get("gate_name")
                            seller = f"{self.name}:{gate}" if gate else self.name
                            offers.append(
                                FlightOffer(
                                    itinerary,
                                    Fare(
                                        Money(
                                            price["value"], price.get("currency_code") or price.get("currency", "RUB")
                                        ),
                                        seller,
                                        self.name,
                                        normalized,
                                        Baggage(checked, checked_kg, carry_on),
                                        ticket_link,
                                        seen_at,
                                        refundable=refundable,
                                        fare_name=info.get("fare_name"),
                                    ),
                                )
                            )
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise ParseError(f"invalid Aviasales result: {exc}") from exc
        for kind, routes in sorted(left_out.items()):
            notes.append(f"tickets with a {kind} leg left out: {len(routes)}; this is a flight search")
        # One ticket can arrive in several answers of the same search.
        return Parsed(list(dict.fromkeys(offers)), list(dict.fromkeys(notes)))
