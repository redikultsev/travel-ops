"""Read-only MCP tools over one application lifetime. A tool reads its arguments, asks `Searches` and puts the
answer in words an agent can act on; searching itself lives in `searches.py`."""

import functools
import inspect
import json
import os
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from mcp.server import MCPServer
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from .app import App, build
from .combine import separate_tickets as pair_tickets
from .compare import compare_stays as compare_prices
from .compare_searches import compare_stay_searches as compare_dates
from .details import read_details, read_photos
from .geo import airports_near, find, locate, place_json, with_roads
from .journal import CALLER, reparse
from .kinds import bar, flight_query, ground_query, stay_query
from .profile import home
from .schedule import flight_schedule
from .searches import NeedsConfirmation, Searches, stamp_iso
from .trip import plan_trip, search_trip
from .watch import checked_arguments, watch_json

DESCRIPTION = (
    "Search live prices with seen_at timestamps. Dates are YYYY-MM-DD; airports are IATA codes; stay ratings are "
    "on a 0-10 scale. Never present a price absent from this result. "
    "Report the sources block and every limitation to the user. No booking, checkout, passenger data or login. "
    "If needs_confirmation is true, ask the human before calling again with confirm=True. "
    "The first `limit` cards come in full; every other card that passed the filters follows as one short line in "
    "`rest` (name or flights, price, rating, distance; a card several sources sell has `by_source`, each one's "
    "cheapest in the search's currency), in the same order: choose from all of them, and use the "
    "refine tool to see any of them in full. A source's own notes say how far it read (pages, totals it counts); "
    "say when a source read only part of what it holds. A stay source's `coverage` sets what it read against "
    "the site's own count under the asked `max_total`: `complete` true means everything that site has under the "
    "ceiling was read; without `max_total` no search is complete, so say the cheapest shown may not be the "
    "cheapest there is. The same search within 30 minutes is "
    "answered from memory (`from_memory`, `age_minutes`); pass refresh=True only when the human wants new prices. "
    "For more cards, other times or another filter, do not search again: call the refine tool with `search_id`."
)
REFINE = (
    "Another view of a search already made, by its `search_id`: more cards, another order, filters. No request to "
    "any travel site, so it is instant and free. A view starts from the profile's bars, as the search did "
    "(max_stops and max_leg_hours for flights, min_rating for stays); pass a value to loosen or tighten one. "
    "Filters apply in the "
    "order `filtered.by` lists them, each to what the earlier ones left: `hidden` failed the filter, "
    "`hidden_unknown` (not included in `hidden`) was hidden only because the source does not say. Prices are as "
    "old as the search: see `age_minutes`; when `stale` is present, search again before recommending a booking. "
)
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True)
LOCAL = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
HTTP_PATH = "/mcp"
CHECK_PATH = "/human-check"  # over HTTP, the picture of an open check: an agent's client may not hand it on
OUTCOMES = ("chosen", "booked", "rejected")
KEEPS = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)


def answers(what: str):
    """A tool's failures in words an agent can act on. A search that needs a confirmation is an answer, not an
    error; a bad argument is `Invalid <what>: <why>`."""

    def decorate(method):
        @functools.wraps(method)
        async def tool(self, *args, **kwargs):
            try:
                return await method(self, *args, **kwargs)
            except NeedsConfirmation as ask:
                return ask.json()
            except ValueError as exc:
                raise ToolError(f"Invalid {what}: {exc}") from exc
            except TimeoutError as exc:
                raise ToolError("Exchange-rate feed timed out before search; try later") from exc

        return tool

    return decorate


def filters_of(arguments: dict) -> dict:
    """The parameters of a refine tool that are filters of the view: all but the search and the number of cards."""
    return {k: v for k, v in arguments.items() if k not in ("self", "search_id", "limit")}


class Tools:
    """Every tool is a coroutine: the SDK runs a plain function in a worker thread, away from the thread that
    owns the app's SQLite connections."""

    def __init__(self, app: App | None, searches: Searches | None = None):
        self.app = app
        self.searches = searches or (Searches(app) if app is not None else None)

    @answers("flight search")
    async def search_flights(
        self,
        destination: str,
        depart: str,
        origin: str | None = None,  # not named: the profile's home airports
        return_date: str | None = None,
        flex_days: int = 0,
        adults: int | None = None,
        children_ages: list[int] | None = None,
        cabin: str | None = None,
        sources: list[str] | None = None,
        currency: str | None = None,
        confirm: bool = False,
        limit: int = 10,
        max_stops: int | None = None,
        separate_tickets: bool = False,
        refresh: bool = False,
    ) -> dict[str, Any]:
        self._limit(limit)
        query = flight_query(
            self.app.profile, origin, destination, depart, return_date, flex_days, adults, cabin, children_ages
        )
        queries = [query, *query.one_ways()] if separate_tickets else [query]
        found = await self.searches.run(
            "flights", queries, sources=sources, currency=currency, refresh=refresh, confirm=confirm
        )
        now = self.app.results.clock()

        def view(stored, cards):
            return self.searches.view("flights", stored, cards, now=now, max_stops=max_stops)

        result = view(found[0], limit)
        if separate_tickets:
            result["separate_tickets"] = pair_tickets(view(found[1], 12), view(found[2], 12), result, limit)
        return result

    @answers("stay search")
    async def search_stays(
        self,
        place: str,
        checkin: str,
        checkout: str,
        adults: int | None = None,
        children_ages: list[int] | None = None,
        sources: list[str] | None = None,
        currency: str | None = None,
        confirm: bool = False,
        limit: int = 10,
        min_rating: float | None = None,
        max_center_km: float | None = None,
        max_total: float | None = None,
        near: str | None = None,
        must_have: list[str] | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        self._limit(limit)
        query = stay_query(
            self.app.profile,
            place,
            checkin,
            checkout,
            adults,
            children_ages,
            min_rating=min_rating,
            max_total=max_total,
            must_have=must_have,
        )
        point = await self._near(near)
        if max_center_km is not None:
            query = replace(
                query,
                within_km=bar(max_center_km, "max_center_km"),
                near=(point["lat"], point["lon"]) if point else None,
            )
        (stored,) = await self.searches.run(
            "stays", [query], sources=sources, currency=currency, refresh=refresh, confirm=confirm
        )
        return self.searches.view(
            "stays",
            stored,
            limit,
            min_rating=min_rating,
            max_center_km=max_center_km,
            max_total=max_total,
            near=point,
            **({"must_have": list(query.must_have)} if query.must_have else {}),
        )

    async def _near(self, near: str | None) -> dict | None:
        """The point a `near` names, from the geocoder and OpenStreetMap: no request to a travel site."""
        if near is None:
            return None
        if not isinstance(near, str) or not near.strip():
            raise ValueError("near must name a place, as \"Eiffel Tower, Paris\"")
        found = await find(self.app.net, near.strip())
        if found is None:
            raise ValueError(f"near: {near!r} was not found; write it in Latin script with its town")
        return found.center

    @answers("ground search")
    async def search_ground(
        self,
        origin: str,
        destination: str,
        depart: str,
        adults: int | None = None,
        children_ages: list[int] | None = None,
        modes: list[str] | None = None,
        sources: list[str] | None = None,
        currency: str | None = None,
        confirm: bool = False,
        limit: int = 10,
        refresh: bool = False,
    ) -> dict[str, Any]:
        self._limit(limit)
        query = ground_query(self.app.profile, origin, destination, depart, adults, children_ages, modes)
        (stored,) = await self.searches.run(
            "ground", [query], sources=sources, currency=currency, refresh=refresh, confirm=confirm
        )
        return self.searches.view("ground", stored, limit)

    @answers("ground view")
    async def refine_ground(
        self,
        search_id: str,
        limit: int = 10,
        modes: list[str] | None = None,
        depart_after: str | None = None,
        depart_before: str | None = None,
        max_changes: int | None = None,
        max_price: float | None = None,
        sources: list[str] | None = None,
        sort: str = "price",
    ) -> dict[str, Any]:
        self._limit(limit)
        return self.searches.refine("ground", search_id, limit, **filters_of(locals()))

    @answers("flight view")
    async def refine_flights(
        self,
        search_id: str,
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
        not_in_air: list[str] | None = None,
        same_airport: bool | None = None,
        one_ticket: bool | None = None,
        avoid_transit: list[str] | None = None,
        airlines: list[str] | None = None,
        avoid_airlines: list[str] | None = None,
        destination: str | None = None,
        checked_bag: bool | None = None,
        max_price: float | None = None,
        sort: str = "price",
    ) -> dict[str, Any]:
        self._limit(limit)
        return self.searches.refine("flights", search_id, limit, **filters_of(locals()))

    @answers("schedule request")
    async def flight_schedule(
        self,
        search_id: str | list[str],
        flights: list[str] | None = None,
        direct_only: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        self._limit(limit)
        ids = [search_id] if isinstance(search_id, str) else list(search_id)
        if not ids:
            raise ValueError("search_id names at least one flight search")
        stored = [self.searches.stored("flights", ident) for ident in ids]
        return flight_schedule(stored, self.app.results.clock(), flights, direct_only, limit)

    @answers("stay view")
    async def refine_stays(
        self,
        search_id: str,
        limit: int = 10,
        min_rating: float | None = None,
        min_reviews: int | None = None,
        max_total: float | None = None,
        kinds: list[str] | None = None,
        exclude_kinds: list[str] | None = None,
        no_hostels: bool = False,
        min_bedrooms: int | None = None,
        sources: list[str] | None = None,
        max_center_km: float | None = None,
        free_cancellation: bool | None = None,
        must_have: list[str] | None = None,
        room_contains: list[str] | None = None,
        price_basis: list[str] | None = None,
        near: str | None = None,
        sort: str = "price",
    ) -> dict[str, Any]:
        self._limit(limit)
        filters = filters_of(locals())
        return self.searches.refine("stays", search_id, limit, **{**filters, "near": await self._near(near)})

    @answers("details request")
    async def stay_details(self, search_id: str, stays: list[str], refresh: bool = False) -> dict[str, Any]:
        stored = self.searches.stored("stays", search_id)
        found = await read_details(self.app, stored, stays, refresh)
        return {
            "search_id": stored.id,
            "stays": found,
            "note": "Amenities, rules and scores are the property page's own lists. `not_available` is what the "
            "page marks as absent; anything in neither list is not stated. Prices are from the search.",
        }

    @answers("price comparison")
    async def compare_stays(self, search_id: str, stays: list[str]) -> dict[str, Any]:
        stored = self.searches.stored("stays", search_id)
        found = await compare_prices(self.app, stored, stays, await self.searches.rates(self.app.net))
        return {
            "search_id": stored.id,
            "stays": found,
            "note": "Each source's price is its own: a different room, meals or cancellation terms can explain a gap, "
            "so compare `room`, `meals` and `free_cancellation` before calling one cheaper. `all_in` includes the "
            "taxes a source states; a price without it may end higher: `price_basis` says which, and "
            "`price_basis_differs` when a stay's rates are on different bases. `checked` says what each source "
            "answered.",
        }

    @answers("search comparison")
    async def compare_stay_searches(
        self,
        search_id_a: str,
        search_id_b: str,
        min_rating: float | None = None,
        max_center_km: float | None = None,
        sources: list[str] | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        first, second = self.searches.stored("stays", search_id_a), self.searches.stored("stays", search_id_b)
        now = self.app.results.clock()
        bars = {"min_rating": min_rating, "max_center_km": max_center_km, "sources": sources}
        return compare_dates(
            first, second, lambda stored: self.searches.view("stays", stored, None, now, **bars), limit
        )

    @answers("photo request")
    async def stay_photos(self, search_id: str, stays: list[str], per_stay: int = 2) -> list[Any]:
        found = await read_photos(self.app, self.searches.stored("stays", search_id), stays, per_stay)
        content: list[Any] = []
        for entry in found:
            if entry.get("status") == "not_found":
                content.append(f"{entry['asked']}: no single stay of this search has this name")
                continue
            content.append(f"{entry['name']} ({entry['source']}): {entry['photos_total']} photos known")
            for number, photo in enumerate(entry["photos"], 1):
                if photo["status"] == "ok":
                    content.append(f"photo {number}: {photo['url']}")
                    content.append(Image(data=photo["data"], format=photo["format"]))
                else:
                    content.append(f"photo {number} could not be loaded ({photo['reason']}): {photo['url']}")
        return content

    @answers("resume")
    async def resume_search(self, search_id: str, confirm: bool = False, limit: int = 10) -> dict[str, Any]:
        self._limit(limit)
        stored = await self.searches.resume(search_id, confirm=confirm)
        view = self.searches.view(stored.kind, stored, limit)
        view["resumed"] = stored.result.get("resumed")
        return view

    @staticmethod
    def _limit(value):
        if type(value) is not int or not 1 <= value <= 100:
            raise ValueError("limit must be an integer from 1 to 100")

    async def airports_near(self, place: str, country: str | None = None, radius_km: int = 100) -> dict[str, Any]:
        try:
            if not 10 <= radius_km <= 400:
                raise ValueError("radius_km must be from 10 to 400")
            places = await locate(self.app.net, place, country)
            if not places:  # a park, a mountain or a district: OpenStreetMap knows what the geocoder does not
                found = await find(self.app.net, place, country)
                places = [found.place] if found else []
        except ValueError as exc:
            raise ToolError(f"Invalid place lookup: {exc}") from exc
        if not places:
            return {
                "place": None,
                "airports": [],
                "message": "Place not found; write it in Latin script with its country.",
            }
        here = places[0]
        airports, roads = await with_roads(
            self.app.net, here.lat, here.lon, airports_near(here.lat, here.lon, radius_km)
        )
        return {
            "place": place_json(here),
            "other_places_with_this_name": [place_json(p) for p in places[1:4]],
            "airports": airports,
            "roads": roads,
            "note": "Sorted by straight-line distance. Scheduled service is not known here; a flight search tells.",
        }

    @answers("trip search")
    async def search_trip(
        self,
        place: str,
        depart: str,
        origin: str | None = None,  # not named: the profile's home airports
        return_date: str | None = None,
        checkout: str | None = None,
        flex_days: int = 0,
        separate_tickets: bool = False,
        country: str | None = None,
        airports: str | None = None,
        max_airports: int = 2,
        adults: int | None = None,
        stay_adults: int | None = None,
        children_ages: list[int] | None = None,
        cabin: str | None = None,
        max_stops: int | None = None,
        min_rating: float | None = None,
        max_center_km: float | None = None,
        near: str | None = None,
        currency: str | None = None,
        confirm: bool = False,
        limit: int = 5,
        refresh: bool = False,
    ) -> dict[str, Any]:
        self._limit(limit)
        point = await self._near(near)
        plan = await plan_trip(
            self.app,
            origin,
            place,
            depart,
            return_date,
            checkout=checkout,
            flex_days=flex_days,
            separate=separate_tickets,
            country=country,
            airports=airports,
            max_airports=max_airports,
            adults=adults,
            stay_adults=stay_adults,
            children_ages=children_ages,
            cabin=cabin,
        )
        currency = self.searches.currency(currency)
        seconds = plan.estimate(self.searches, currency, refresh)
        if seconds > self.app.profile.confirm_over_seconds and not confirm:
            ask = NeedsConfirmation(seconds).json()
            return dict(ask, place=place_json(plan.place), airports=list(plan.flights.destinations))
        return await search_trip(
            self.searches,
            plan,
            currency,
            limit=limit,
            max_stops=max_stops,
            min_rating=min_rating,
            max_center_km=max_center_km,
            near=point,
            refresh=refresh,
        )

    def _watches(self):
        if self.app.watches is None:
            raise ValueError("this server keeps no watches (a replay has none)")
        return self.app.watches

    @answers("watch")
    async def watch_price(
        self,
        kind: str,
        arguments: dict[str, Any],
        filters: dict[str, Any] | None = None,
        below: float | None = None,
        drop_percent: float = 5.0,
        every_hours: float = 6.0,
        currency: str | None = None,
    ) -> dict[str, Any]:
        watches = self._watches()
        searching = self.searches.kind(kind)
        arguments = checked_arguments(getattr(self, searching.tool), arguments, "arguments")
        filters = checked_arguments(getattr(self, searching.refine_tool), filters or {}, "filters", partial=True)
        if "search_id" in filters:
            raise ValueError("filters cannot set search_id: each check is a new search")
        try:
            searching.read(self.app.profile, arguments)  # the query must make sense now, not at three in the morning
        except KeyError as exc:
            raise ValueError(f"arguments miss {exc}") from exc
        watch = watches.add(
            kind, arguments, filters, self.searches.currency(currency), below, drop_percent, every_hours
        )
        return dict(
            watch_json(watch, watches),
            note="Saved. It runs only where `travelops watch run` is scheduled; the first check sets the price "
            "the next alerts are measured against.",
        )

    @answers("watch list")
    async def watches(self, include_stopped: bool = False) -> dict[str, Any]:
        watches = self._watches()
        return {"watches": [watch_json(w, watches) for w in watches.list(ended=include_stopped)]}

    @answers("alert collection")
    async def watch_alerts(self, take: bool = True, upto: int | None = None) -> dict[str, Any]:
        return {
            "alerts": self._watches().pending(take, upto),
            "note": "Each alert is given out once with take=true: tell the human now. Its price is as old as "
            "`seen_at`; search again before recommending a booking.",
        }

    @answers("watch")
    async def stop_watch(self, watch_id: str) -> dict[str, Any]:
        watches = self._watches()
        return watch_json(watches.stop(watch_id), watches)

    @answers("outcome")
    async def record_outcome(
        self,
        status: str,
        choice: str,
        search_id: str | None = None,
        seller: str | None = None,
        source: str | None = None,
        quoted: float | None = None,
        quoted_currency: str | None = None,
        paid: float | None = None,
        paid_currency: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        if status not in OUTCOMES:
            raise ValueError(f"status is one of {', '.join(OUTCOMES)}")
        if not choice.strip():
            raise ValueError("choice names what was chosen: flights, a stay, a ride")
        if self.app.journal is None:
            raise ValueError("this run keeps no journal (a replay)")
        ident = self.app.journal.outcome(
            search_id,
            status,
            choice.strip(),
            seller=seller,
            source=source,
            quoted=quoted,
            quoted_currency=(quoted_currency or "").upper() or None,
            paid=paid,
            paid_currency=(paid_currency or "").upper() or None,
            note=note,
        )
        return {"recorded": ident, "status": status, "search_id": search_id}

    @answers("review")
    async def journal_review(self, days: float = 7, baseline_days: float = 28) -> dict[str, Any]:
        from .review import review
        from .sources import RULES

        if self.app.journal is None:
            raise ValueError("this run keeps no journal (a replay)")
        return review(self.app.journal, days, baseline_days, watches=self.app.watches, rules=RULES, failures=30)

    @answers("reparse")
    async def reparse_run(self, run: int) -> dict[str, Any]:
        if self.app.journal is None:
            raise ValueError("this run keeps no journal (a replay)")
        return reparse(self.app.journal, run)

    @answers("check")
    async def human_check(self, source: str) -> list[Any]:
        return self._check_shown(await self._checks().open(source.strip().lower()))

    @answers("check answer")
    async def human_check_answer(
        self, check_id: str, taps: list[list[float]] | None = None, drag: list[list[float]] | None = None
    ) -> list[Any]:
        return self._check_shown(await self._checks().answer(check_id, taps, drag))

    def _checks(self):
        if self.app.checks is None:
            raise ValueError("this server opens no pages (a replay does not)")
        return self.app.checks

    @staticmethod
    def _check_shown(shown) -> list[Any]:
        said = {"check_id": shown.id, "source": shown.source, "state": shown.state}
        if shown.state == "passed":
            said["next"] = "the source may be asked again: resume the search, or search"
        elif shown.state == "expired":
            said["next"] = "the page was closed: call human_check again and show the human the new picture"
        else:
            said |= {
                "picture": {"width": shown.width, "height": shown.height, "path": f"{CHECK_PATH}/{shown.id}.png"},
                "expires": stamp_iso(shown.expires),
                "next": "show the human this picture; pass the points they give to human_check_answer. Do not work "
                "the check out yourself",
            }
        content: list[Any] = [json.dumps(said)]
        if shown.picture:
            content.append(Image(data=shown.picture, format="png"))
        return content

    async def sources(self) -> dict[str, Any]:
        return {
            **{f"{kind.noun}_sources": [s.name for s in kind.sources()] for kind in self.searches.kinds.values()},
            "buckets": [
                {
                    "bucket": bucket,
                    "interval_seconds": interval,
                    "quarantine_seconds": round(max(0, until - time.time()), 1),
                }
                for bucket, interval, until in self.app.limiter.overview()
            ],
        }


def traced(tool, path: str | None):
    """Every call goes to the journal: the tool, its arguments, how long it took and how it ended. With a path,
    each call, its arguments and its answer also go to that file: what the agent asked and what it was told."""

    @functools.wraps(tool)
    async def wrapper(*args, **kwargs):
        arguments = inspect.signature(tool).bind(*args, **kwargs).arguments
        entry = {"tool": tool.__name__, "arguments": arguments}
        calling = CALLER.set(f"mcp:{tool.__name__}")
        started, outcome, error, result = time.monotonic(), "ok", "", None
        try:
            result = await tool(*args, **kwargs)
            if isinstance(result, dict) and result.get("needs_confirmation"):
                outcome = "needs_confirmation"
            entry["result"] = (
                [x if isinstance(x, str) else "<image>" for x in result] if isinstance(result, list) else result
            )
            return result
        except BaseException as exc:  # a cancelled call too: it did not answer
            outcome, error = type(exc).__name__, str(exc)
            entry["error"] = str(exc) or type(exc).__name__
            raise
        finally:
            CALLER.reset(calling)
            app = getattr(getattr(tool, "__self__", None), "app", None)
            if (journal := getattr(app, "journal", None)) is not None:
                ident = arguments.get("search_id") or (result.get("search_id") if isinstance(result, dict) else None)
                journal.tool(
                    tool.__name__,
                    arguments,
                    round((time.monotonic() - started) * 1000, 1),
                    outcome,
                    error,
                    ident if isinstance(ident, str) else None,
                )
            if path:
                with open(path, "a") as file:
                    file.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")

    return wrapper


WATCH = (
    "Save a search to repeat on its own and alert when the price falls. `kind` is flights, stays or ground; "
    "`arguments` are exactly what that search tool takes (without refresh, confirm, limit, currency); `filters` "
    "are what its refine tool takes (without search_id), applied to every check, so the watched "
    "price is the cheapest that passes them. An alert comes when the cheapest is `drop_percent` below the price "
    "last told (the first check, then each alert), or first reaches `below` (in `currency`). The first check "
    "only sets that price, unless it is already at or under `below`; the price the human saw in this "
    "conversation is not the reference, so say so. Checks run every "
    "`every_hours` (at least 3) until the departure or check-in day, one search at a time, only where "
    "`travelops watch run` is scheduled. Alerts wait for `watch_alerts`. Saving makes no request to any site. "
    "Ask the human before saving one. "
)
GROUND = (
    "Trains and buses between two places on one day, one way: for a return, search the other way on its day. "
    "Places are names in Latin script (Ljubljana, Sarajevo, Moscow); each source says which place it understood, "
    "and stations name where a ride really starts and ends. `modes`: train, bus, ferry, van (a shared minibus), "
    "default train and bus. Prices are for the whole party. `price_from` marks the price of the "
    "cheapest class, which the party may not all get; `classes_per_seat` gives one seat in each class (tutu: seat, "
    "open_berth, compartment, sleeper; 12go: as the railway names it, `Standing` is a ticket without a seat). A ride "
    "whose `mode` is `bus+ferry` is one ticket for both; `changes` counts them. Sources: tutu (Russia and the CIS, "
    "some international buses), 12go (Turkey, China, south-east Asia, parts of the Balkans, ferries), flixbus "
    "(Europe and North America, with partner carriers). Flights are not here: use the flight tools. "
)
TRIP = (
    "Whole trip in one call: flights from `origin` (IATA codes, e.g. LJU or a city code such as MOW) to the airports "
    "nearest to `place` and back, and stays in `place` for the same dates, searched side by side. `place` in Latin "
    "script, with `country` when the name is ambiguous. Returns the place it understood, the airports in reach with "
    "distances and which were searched, flight and stay shortlists each with its own `search_id`, and every source "
    "report. Shapes: omit `return_date` for a one-way trip (then `checkout` is the last day of the stay, or no stay "
    "is searched); `checkout` also sets a stay that ends on another day than the flight back; `flex_days` (1 to 3) "
    "tries the same trip shifted by that many days each way, flights only; `separate_tickets=true` also searches "
    "each direction one way and returns the cheapest pairs of two tickets, including into one airport and out of "
    "another, which roughly triples the time; `children_ages` lists the age of every child on the travel dates. "
    "`place` may be a district, a park or a mountain (\"Plitvice Lakes National Park\"): it is found on OpenStreetMap "
    "when the geocoder does not know it, and `ambiguous` says when a name belongs to places far apart. "
)
NEAR = (
    "`near` names a landmark or a district with its town (\"Eiffel Tower, Paris\", \"Trastevere, Rome\"): the "
    "sources still search the place, and distances are straight lines from that point; the view's `center` is it, "
    "with `town_center`. Finding it asks a geocoder and OpenStreetMap, no travel site. `center.ambiguous` and "
    "`center.other_candidates` name other places of the same name. "
)
PARTY = (
    "`children_ages` lists the age of every child (0 to 17) on the travel dates; `adults` counts the grown-ups only. "
    "Sources that cannot price that party say so in their status. "
)
SEPARATE = (
    "`separate_tickets=true` (round trips only) also searches each direction one way and adds `separate_tickets`: "
    "the cheapest pairs of two tickets, with what they save against the cheapest round trip. About three times "
    "the waiting. "
)


def create_server(
    root: Path | None = None,
    proxy: str | None = None,
    *,
    app: App | None = None,
    searches: Searches | None = None,
    within: float | None = None,
) -> MCPServer[App]:
    """`within`: the most seconds one search may take (see `Searches`)."""
    root = home() if root is None else Path(root)
    tools = Tools(app, searches)

    @asynccontextmanager
    async def lifespan(server):
        tools.app = app if app is not None else build(root, proxy)
        tools.searches = tools.searches or Searches(tools.app, within=within)
        try:
            yield tools.app
        finally:
            await tools.app.close()

    server = MCPServer("travel-ops", version="0.1.0", instructions=DESCRIPTION, lifespan=lifespan)
    trace = os.environ.get("TRAVELOPS_TRACE")
    server.add_tool(traced(tools.search_trip, trace), description=TRIP + NEAR + DESCRIPTION, annotations=READ_ONLY)
    server.add_tool(
        traced(tools.search_flights, trace), description=DESCRIPTION + " " + SEPARATE + PARTY, annotations=READ_ONLY
    )
    server.add_tool(
        traced(tools.search_stays, trace),
        description=DESCRIPTION
        + " "
        + PARTY
        + " `min_rating` and `max_total` (the whole stay, in the result's currency) are also passed to the sources "
        "that can filter by them, so their pages hold what passes rather than what they rank first: give them when "
        "the human states a bar or a budget. `must_have` (washer, kitchen, …) goes to the sources that filter by an "
        "amenity, Booking among them, and the view keeps the stays that are known to have it. `searched_with` in a "
        "view says when it is looser than what the sources were asked for. A rate with `signed_in` was seen under "
        "the human's own sign-in to the site: their member price, with the `deals` the site names; a `signed_out` "
        "source asks them to run `travelops login <source>` again. " + NEAR,
        annotations=READ_ONLY,
    )
    server.add_tool(traced(tools.search_ground, trace), description=GROUND + DESCRIPTION, annotations=READ_ONLY)
    server.add_tool(
        traced(tools.refine_ground, trace),
        description=REFINE + "Times are local to the station, HH:MM. `modes` keeps only these (train, bus, ferry, "
        "van); `max_changes` 0 keeps direct rides; `max_price` is in the currency of the result. `sort`: price, "
        "duration or departure; a ride whose source gives local times only has no duration and sorts last.",
        annotations=LOCAL,
    )
    server.add_tool(
        traced(tools.flight_schedule, trace),
        description="On which days each flight of one or more flight searches already made was seen, by its "
        "`search_id` (a flexible-date search covers the most days): flight number, airports, local times, "
        "`seen_on` with weekdays, `not_seen_on` (searched days without it) and `unpriced_on` (listed without a "
        "price, as Google lists a flight no seller prices; never a price). Not seen is not proof that a flight does "
        "not operate, and days that were not searched are unknown: say both. `flights` keeps flight numbers or "
        "airline codes; `direct_only` keeps flights seen without a connection. No request to any site.",
        annotations=LOCAL,
    )
    server.add_tool(
        traced(tools.refine_flights, trace),
        description=REFINE + "Times are local to the departure airport, HH:MM. `airlines` keeps only these carrier "
        "codes, `destination` only flights landing at these airports, `checked_bag=true` only fares that include "
        "one, `max_price` is in the currency of the result, `max_connection_hours` drops itineraries with a longer "
        "wait between two flights of one leg. `sort`: price, duration, departure or comfort (direct first, then "
        "no airport change, then one ticket, then the shorter journey, then price). On a one-way "
        "search the `depart_*` filters are its times, whichever direction it flies. `arrive_*` and "
        "`return_arrive_*` are local to the airport of arrival; landing the next day is later than any hour of the "
        "day of departure. `no_night=true` drops any flight that leaves or lands from 00:00 to 06:00. "
        "`workday_depart_after` (on Monday to Friday, leave no earlier) and `arrive_before_workday` (on the eve of "
        "Monday to Friday, land by this; after midnight counts as late) apply to every leg. `not_in_air` lists "
        "windows `start/end` (2030-12-31T23:00/2031-01-01T01:00, local where the flight leaves and lands) to be on "
        "the ground. `same_airport=true` drops airport changes. `one_ticket=true` keeps fares sold as one ticket; "
        "a fare whose source does not say is `hidden_unknown` (one flight one way is always one ticket). "
        "`avoid_transit` drops itineraries that change planes in these places: schengen, country codes (DE), "
        "airport codes (IST); its `where` names the airports that hid them. The profile may set these as bars: pass "
        "false, [] or \"\" to drop one. A group's `bags` is checked, carry_on_only, no_checked_bag or not_stated; "
        "`bags_note` says when every fare of a card has a checked bag. `entry_point` / `return_entry_point` is where "
        "a leg enters its destination country at a connection, with border control there.",
        annotations=LOCAL,
    )
    server.add_tool(
        traced(tools.refine_stays, trace),
        description=REFINE + "`max_total` is for the whole stay in the currency of the result, with the stated "
        "taxes and charges. `min_reviews` drops ratings that rest on a handful of reviews. Kinds: hotel, apartment, "
        "room, house, shared_room (a bed in a dormitory), other (the source does not say). `no_hostels=true` drops "
        "every stay whose name or link says hostel, private rooms included. `min_bedrooms` reads the bedrooms from "
        "the room name (a studio has none apart); a name that does not say is `hidden_unknown`. `max_center_km` is the "
        "distance from the centre. `free_cancellation=true` keeps stays that state it. `must_have` names amenities "
        "(wifi, kitchen, parking, ac, washer, breakfast, pool, balcony, workspace, elevator, pets, or any word of a "
        "page's list); only a stay whose page `stay_details` has read can pass, the rest are `hidden_unknown`. "
        "`room_contains` keeps rates whose room name holds any of the words, as written (\"mountain view\", "
        "\"high floor\"); a rate without a room name is `hidden_unknown`, and a source shows one room per stay, so a "
        "hidden stay may still have such a room. Each rate's `price_basis` is total_with_taxes, before_taxes or "
        "not_stated, as its source states it; the view's `price_basis` counts them when they differ, and the "
        "`price_basis` filter keeps rates on the bases given. "
        "`sort`: price, rating, reviews, center or value (each stay's price against the median of at least five "
        "stays of this search alike to it: star class (or kind, for stays other than hotels), rating point, price basis; "
        "a hotel without a class gets none; given in its `value`). "
        "`stars` is the class a source states; a rate's `site_claims` is a discount the site claims, its word only. "
        + NEAR + "A view does not keep `near`: pass it with each view.",
        annotations=LOCAL,
    )
    server.add_tool(
        traced(tools.stay_details, trace),
        description="What the search cards do not say about up to five stays of a search: every amenity, exact "
        "address and coordinates, check-in times, house rules, review subscores, more photo links. `stays` are "
        "names or source ids from that search. One request to a property page per stay, about ten seconds apart, "
        "so ask only for the stays you are about to recommend; a page already read is answered from memory. Each "
        "stay has its own `status`. No booking, no login. After it, `refine_stays` can filter by `must_have`.",
        annotations=READ_ONLY,
    )
    server.add_tool(
        traced(tools.compare_stays, trace),
        description="Compare the price of up to five stays of a search across sources: each stay is looked up by "
        "name on the stay sources that did not list it (Booking.com, trivago, Trip.com, Google Hotels), at the same "
        "dates and "
        "party, and the rates found join its card, so `refine_stays` shows them too. A search lists each source's own first "
        "page, so the same hotel is seldom on two of them: ask this for the stays you are about to recommend. A "
        "request or two per source and stay; a source that does not have the stay says `not_found`. "
        "`listed_on[].matched` is `similar_name_same_spot` when the names differ by a word: say so. Google Hotels "
        "adds one rate per seller it lists for the stay (`googlehotels:Booking.com`, `googlehotels:Agoda`): that is "
        "how a seller's price reaches the comparison when its own site refused us; Google does not state whether its "
        "totals include taxes.",
        annotations=READ_ONLY,
    )
    server.add_tool(
        traced(tools.compare_stay_searches, trace),
        description="The same stays in two stay searches already made, such as one weekend against another: the "
        "properties both list (the same listing id on a source), each one's price per night in each search from the "
        "same source, the difference, and per source the medians. No request to any site. Both views start from the "
        "profile's bars; `min_rating`, `max_center_km` and `sources` set them as in refine_stays. Prices are in the "
        "searches' currency at each one's `rates_day`; give their age. `room` and `price_basis` per pair say when a "
        "difference may be another room or another basis. `only_in_a` and `only_in_b` count the stays one search "
        "has and the other does not: a stay missing from one is not sold out.",
        annotations=LOCAL,
    )
    server.add_tool(
        traced(tools.stay_photos, trace),
        description="Look at the photos of up to five stays of a search: returns the images themselves, each after "
        "a line with its link, so that you can judge what the human asked about (light, view, state of the "
        "bathroom, what the bed is). `per_stay` from 1 to 4. A search card carries one to a few photos; a stay "
        "whose page `stay_details` has read has its whole gallery. Describe only what a photo shows, and give the "
        "human the links: they cannot see the images you were sent.",
        annotations=READ_ONLY,
        structured_output=False,
    )
    server.add_tool(
        traced(tools.airports_near, trace),
        description="Find a place and the airports near it, nearest first, with the straight-line distance and, for "
        "the nearest four, the drive (`km_road`, `minutes_road`). Use it instead of guessing which airport serves a "
        "town. One request to a geocoder and one to a routing service, none to travel sites.",
        annotations=ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
        ),
    )
    server.add_tool(
        traced(tools.watch_price, trace),
        description=WATCH,
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
        ),
    )
    server.add_tool(
        traced(tools.watches, trace),
        description="List the price watches with their last checks (newest first). No network requests.",
        annotations=LOCAL,
    )
    server.add_tool(
        traced(tools.watch_alerts, trace),
        description="Price drops found by the watches since the last collection, oldest first: what, the price "
        "and the one last told, why it is worth telling, seller, link, `search_id`, when it was seen. With "
        "take=true (default) each alert is given out once, so the assistant that collects them is the one that "
        "tells the human; take=false only looks. A collector that keeps alerts before telling looks with "
        "take=false, keeps them, then passes `upto`, the last `alert_id` it kept: exactly those are marked "
        "given out and returned. No network requests.",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
        ),
    )
    server.add_tool(
        traced(tools.stop_watch, trace),
        description="Stop a price watch by `watch_id`. Its checks stay listed with include_stopped=true.",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        ),
    )
    server.add_tool(
        traced(tools.sources, trace),
        description="List known sources, request spacing and remaining quarantine. No network requests.",
        annotations=LOCAL,
    )
    server.add_tool(
        traced(tools.resume_search, trace),
        description="Ask again only the sources of a search that did not answer (status other than ok or empty: "
        "blocked, throttled, timeout, unfinished after a search cut short, ...) and merge what they bring into the "
        "same search: the same `search_id`, every source's report updated, `searched_at` on each report saying when "
        "that source answered, `resumed` saying who was asked again. A source with `retry_after` still ahead is "
        "waited for; when every one is, the wait is until the earliest, and a long wait returns "
        "needs_confirmation first, as a search does. Prices of the sources not asked again keep their age: give "
        "each source's `searched_at`. Then use the refine tool with the same `search_id`.",
        annotations=READ_ONLY,
    )
    server.add_tool(
        traced(tools.human_check, trace),
        description="A source that is `blocked` because its site asks the visitor to prove they are human: open that "
        "check for the human to pass. Returns `check_id` and the picture of the check. Show the picture to the human "
        "and ask where they tap; never answer for them, not even when the picture looks easy: if they are not here, "
        "leave the source blocked and say so. Over HTTP the picture is also at `picture.path` on this server.",
        annotations=READ_ONLY,
        structured_output=False,
    )
    server.add_tool(
        traced(tools.human_check_answer, trace),
        description="Repeat on the open check what the human did on its picture: `taps`, points [x, y] in the "
        "picture's pixels in their order, the site's own submit or refresh button included; or `drag`, the point "
        "they pressed and the point they let go. Only points the human gave. `state` is then `passed` (the source's "
        "rest is over: resume the search), `asked` with the picture as it is now (a new one may be shown: ask the "
        "human again) or `expired`.",
        annotations=READ_ONLY,
        structured_output=False,
    )
    server.add_tool(
        traced(tools.record_outcome, trace),
        description="Keep what the human did with a search, so that travel-ops can be checked against it: `status` "
        "chosen (picked, not bought yet), booked (bought) or rejected; `choice` in a few words (flights SU6567 "
        "15 Nov, the stay Hotel Galia); `seller` and `source` as the result named them; `quoted` the price "
        "travel-ops gave and `paid` the total at the payment step, each with its currency. Call it when the human "
        "says what they chose or bought, and pass `paid` whenever they say what the payment step showed: the gap "
        "between the two is what this tool measures. Written to the local journal only; no request to any site.",
        annotations=KEEPS,
    )
    server.add_tool(
        traced(tools.journal_review, trace),
        description="What the local journal says about the last `days` against the `baseline_days` before them: "
        "each source's success, refusals, broken answers, speed, cost and offers; what its offers leave unknown; "
        "how prices moved when a search was made again and against what was paid; how the tools were used; watches; "
        "`failures` with the run to replay, and `alerts`. For maintaining travel-ops, not for a traveller's answer.",
        annotations=LOCAL,
    )
    server.add_tool(
        traced(tools.reparse_run, trace),
        description="Run one kept source answer (a `run` from `journal_review` failures) through today's parser: "
        "what it said then and what it says now, `fixed` when a broken run now parses. No request to any site.",
        annotations=LOCAL,
    )
    _strict(server)

    @server.custom_route(CHECK_PATH + "/{name}", methods=["GET"])
    async def check_picture(request):
        from starlette.responses import Response

        checks = tools.app.checks if tools.app is not None else None
        shown = checks.shown(request.path_params["name"].removesuffix(".png")) if checks else None
        if shown is None:
            return Response(status_code=404)
        return Response(shown.picture, media_type="image/png", headers={"cache-control": "no-store"})

    return server


def _strict(server: MCPServer) -> None:
    """An argument no tool takes is an error, not silence: `return` for `return_date` would otherwise spend a
    one-way search on a round trip."""
    from pydantic import ConfigDict

    for tool in server._tool_manager.list_tools():
        loose = tool.fn_metadata.arg_model
        tool.fn_metadata.arg_model = type(
            loose.__name__, (loose,), {"model_config": ConfigDict(arbitrary_types_allowed=True, extra="forbid")}
        )


def http_app(server: MCPServer, host: str):
    """The same tools over HTTP: one POST per call, JSON in and JSON out, no session to keep, so a restart on
    either side loses nothing but the call in flight. There is no authentication: listen only where the one
    client that may call is the only one that can reach."""
    return server.streamable_http_app(
        streamable_http_path=HTTP_PATH, stateless_http=True, json_response=True, host=host
    )


def serve_http(server: MCPServer, host: str, port: int) -> None:
    import uvicorn

    uvicorn.run(http_app(server, host), host=host, port=port, log_level="warning")
