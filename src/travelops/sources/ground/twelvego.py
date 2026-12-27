"""12Go through its public MCP server (https://mcp.12go.asia/mcp): no key. One of its tools is called,
`search_trips`; the one that opens a cart to price a trip never is. Strong in Turkey, China, south-east Asia and
parts of the Balkans; also ferries and shared minibuses. See docs/sources/12go.md."""

from __future__ import annotations

import json
from datetime import datetime

from ...core.common import Link
from ...core.ground import MODES, GroundOffer, GroundQuery, Ride
from ...core.money import Money
from ...core.stays import rating_out_of_10
from ...geo import locate
from ...net.client import Blocked
from ..base import Context, NotConfigured, Parsed, ParseError, SourceFault
from .._mcp import Refused, Server

URL = "https://mcp.12go.asia/mcp"
ROWS = 100  # the most one answer holds; a row is one class of one departure
PAGES = 5  # answers read for each mode of a day that does not fit into one
# What is read of an answer: the rest is text the server addresses to a model.
KEPT = (
    "status",
    "reason_code",
    "resolved_from",
    "resolved_to",
    "total_count",
    "truncated",
    "modes_found",
    "link",
    "departures",
)
# Reasons that are about the question. Any other refusal is 12Go's own trouble.
OURS = (None, "date_in_past", "invalid_input")


async def end(ctx: Context, role: str, place: str) -> dict:
    """The `from` or `to` of a search. 12Go knows a bare name in any language and none with its country after a
    comma ("Istanbul, Turkey" matched nothing, 2026-12-27): the country is an argument of its own, as a code."""
    if "," not in place:
        return {role: place}
    try:
        found = await locate(ctx.net, place)
    except Exception:  # the bare name still has a chance
        found = []
    code = found[0].country_code if found else ""
    return {role: place.split(",")[0].strip(), **({f"{role}_country": code} if code else {})}


def understood(place: dict | None) -> str | None:
    """The place 12Go searched; None when it was given as 12Go's own id."""
    return f"{place['name']} ({place.get('country_code')})" if place and place.get("name") else None


class Source:
    name = "12go"

    def __init__(self) -> None:
        self.server = Server(self.name, URL, queue="handshake")

    def max_requests(self, query: GroundQuery) -> int:
        return 3 + PAGES * len(query.modes)

    def typical_requests(self, query: GroundQuery) -> int:
        return 3

    async def fetch(self, query: GroundQuery, ctx: Context) -> list[bytes]:
        """The cheapest rows of every mode in one answer. A busy route has more rows than an answer holds, flights
        among them: then the day of each mode asked is read as well, from its first departure on."""
        if query.children:
            raise NotConfigured("12Go shows one adult price per seat; children's fares are not known")
        arguments = {
            **await end(ctx, "from", query.origin),
            **await end(ctx, "to", query.destination),
            "date": query.depart.isoformat(),
            "seats": query.adults,
            "currency": "EUR",
            "lang": "en",
            "limit": ROWS,
        }
        first = await self._ask(ctx, query, {**arguments, "vehicle": "all", "sort": "cheapest"})
        answers = [first]
        if first.get("truncated"):
            for mode in query.modes:
                if mode in (first.get("modes_found") or []):
                    answers += await self._day(ctx, query, {**arguments, "vehicle": mode, "sort": "earliest"})
        return [json.dumps(answer, ensure_ascii=False).encode() for answer in answers]

    async def _day(self, ctx: Context, query: GroundQuery, arguments: dict) -> list[dict]:
        """One mode's departures in order. There are no page numbers: the next answer starts at the minute the last
        one ended, and the rows of that minute come twice."""
        answers, after = [], ""
        for _ in range(PAGES):
            try:
                answer = await self._ask(ctx, query, {**arguments, **({"depart_after": after} if after else {})})
            except Blocked:
                raise
            except Exception:  # out of time or in trouble: what was read stays; the parser says the day is not whole
                break
            answers.append(answer)
            rows = answer.get("departures") or []
            last = rows[-1]["departure"][11:16] if rows else ""
            if not answer.get("truncated") or last <= after:
                break
            after = last
        return answers

    async def _ask(self, ctx: Context, query: GroundQuery, arguments: dict) -> dict:
        try:
            payload = await ctx.in_time(self.server.call(ctx, "search_trips", arguments))
        except Refused as exc:
            if exc.reason in OURS:  # a date out of range, too many seats: outside what it sells, not "nothing there"
                raise NotConfigured(str(exc)) from None
            raise SourceFault(str(exc)) from None
        if not isinstance(payload, dict) or payload.get("status") not in ("ok", "empty"):
            raise ParseError("12Go search_trips answered without a status it is known to give")
        if payload.get("reason_code") == "ambiguous_location":
            place = query.origin if payload.get("ambiguous_role") == "origin" else query.destination
            near = "; ".join(
                f"{c['id']} is {c['name']} ({c.get('country_code')}, {c.get('kind')})"
                for c in payload.get("candidates") or []
            )
            raise NotConfigured(
                f"12Go has no plain match for {place!r}. Its closest: {near or 'none'}. If one of them is meant, "
                "search 12go alone with that id as the place"
            )
        return {"vehicle": arguments["vehicle"], **{name: payload[name] for name in KEPT if name in payload}}

    def parse(self, raws: list[bytes], query: GroundQuery, seen_at: datetime) -> Parsed:
        rows: dict[str, tuple[dict, str | None]] = {}
        last: dict[str, dict] = {}  # the last answer read of each `vehicle`
        notes: list[str] = []
        try:
            for raw in raws:
                answer = json.loads(raw)
                last[answer["vehicle"]] = answer
                url = (answer.get("link") or {}).get("url")
                for row in answer.get("departures") or []:
                    rows.setdefault(row["trip_ref"], (row, url))
            trips: dict[tuple, list[tuple[dict, str | None]]] = {}
            for row, url in rows.values():
                modes = tuple(row["modes"])
                if not modes:
                    raise ValueError("a trip without a mode")
                if set(modes) <= set(MODES) and set(modes) & set(query.modes):
                    ends = row["from"]["name"], row["to"]["name"], row["departure"], row["arrival"]
                    trips.setdefault((*ends, modes, row.get("operator")), []).append((row, url))
            offers = [offer for classes in trips.values() if (offer := self._offer(classes, seen_at))]
            whole = last.get("all") or {}
            ends = understood(whole.get("resolved_from")), understood(whole.get("resolved_to"))
            if all(ends):
                notes.append(f"searched {ends[0]} to {ends[1]}")
            shown = {mode for offer in offers for mode in offer.rides[0].mode.split("+")}
            if others := set(whole.get("modes_found") or []) - set(query.modes) - shown:
                notes.append(f"also found by {', '.join(sorted(others))}, not asked for")
            notes += self._unread(query, whole, last)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise ParseError(f"12Go trip fields: {exc}") from exc
        if full := len(trips) - len(offers):
            notes.append(f"{full} departures without {query.adults} free seats in one class left out")
        if offers:
            notes.append("times are local; the price of one seat times the adults, before 12Go's payment fee")
        return Parsed(offers, notes)

    def _offer(self, classes: list[tuple[dict, str | None]], seen_at: datetime) -> GroundOffer | None:
        """One departure with every class that has a seat for each of the party; None when no class has."""
        fit = sorted(
            (c for c in classes if c[0].get("enough_seats") is not False),
            key=lambda c: c[0]["total_for_requested_seats"]["amount"],
        )
        if not fit:
            return None
        row, url = fit[0]
        seats: dict[str, Money] = {}
        for other, _ in fit:
            each = other["price_per_adult"]
            seats.setdefault(other.get("class") or "not stated", Money(each["amount"], each["currency"]))
        total, reviews = row["total_for_requested_seats"], row.get("rating_count") or None
        return GroundOffer(
            (
                Ride(
                    "+".join(row["modes"]),
                    row["from"]["name"],
                    row["to"]["name"],
                    datetime.fromisoformat(row["departure"]),
                    datetime.fromisoformat(row["arrival"]),
                    row.get("operator"),
                ),
            ),
            Money(total["amount"], total["currency"]),
            self.name,
            self.name,
            Link(url, "results") if url else None,
            seen_at,
            price_from=len(seats) > 1 or bool(row.get("approximate_price")),
            classes=seats,
            rating=rating_out_of_10(row.get("rating"), 5) if reviews else None,
            reviews=reviews,
            minutes=row.get("duration_minutes"),
            changes=len(row["modes"]) - 1,
        )

    def _unread(self, query: GroundQuery, whole: dict, last: dict[str, dict]) -> list[str]:
        """What a day too long for the answers read leaves out."""
        if not whole.get("truncated"):
            return []
        notes = []
        for mode in query.modes:
            if mode not in (whole.get("modes_found") or []):
                continue
            if mode not in last:
                notes.append(f"{mode}: results truncated: only the {ROWS} cheapest rows of all modes were read")
            elif last[mode].get("truncated"):
                until = last[mode]["departures"][-1]["departure"][11:16]
                notes.append(f"{mode}: results truncated: after {until} only the cheapest departures were read")
        return notes
