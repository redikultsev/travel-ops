"""On which days a flight was seen, from flight searches already made: the flights of their cards and those a source
listed without a price (Google's unpriced rows). No request to any site.

Seen on a day is evidence that the flight flies that day. Not seen is weaker: no source showed it on a day that was
searched, which a flight that does not fly then, a sold-out flight, a source that failed or a connection nobody
sold all explain alike. A day that was not searched is unknown."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from .core.flights import serves
from .core.report import brief
from .memory import Stored

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
CONNECTIONS_SHOWN = 3
COVERAGE = (
    "`seen_on`: a source listed the flight that day (its own departure day, local time). `not_seen_on`: a day "
    "that was searched and on which no source listed it; it may not fly then, but a sold-out flight, a source that "
    "failed, or a connection nobody sold look the same, so it is not proof. Days outside `searches[].days` are "
    "unknown: say so before naming the days a flight operates. `unpriced_on`: seen only in a list without a price "
    "(Google shows the flight but no seller priced it there): never a price."
)


def day_name(day: date) -> str:
    return f"{day.isoformat()} {WEEKDAYS[day.weekday()]}"


def searched_days(query: dict) -> dict[str, list[date]]:
    """The departure days a search asked for, by direction: a flexible search shifts both dates together."""
    flex = query.get("flex_days") or 0
    shifts = [timedelta(days=d) for d in range(-flex, flex + 1)]
    days = {"outbound": [date.fromisoformat(query["depart"]) + s for s in shifts]}
    if query.get("return"):
        days["return"] = [date.fromisoformat(query["return"]) + s for s in shifts]
    return days


def direction(leg: list[dict], query: dict) -> str | None:
    """Which way a leg flies in a search: from its origins to its destinations, or back. None for neither."""
    origins, destinations = query["origins"], query["destinations"]
    first, last = leg[0]["origin"], leg[-1]["destination"]
    if any(serves(o, first) for o in origins) and any(serves(d, last) for d in destinations):
        return "outbound"
    if query.get("return") and any(serves(d, first) for d in destinations) and any(serves(o, last) for o in origins):
        return "return"
    return None


def legs(result: dict):
    """(direction, segments, sources, priced) for every leg of a result: the cards first, then what was listed."""
    query = result["query"]
    for card in result["cards"]:
        sellers = sorted({fare["source"] for group in card["groups"] for fare in group["fares"]})
        yield "outbound", card["outbound"], sellers, True
        if card["inbound"]:
            yield "return", card["inbound"], sellers, True
    for entry in result.get("listed") or []:
        way = direction(entry["flights"], query) if entry["flights"] else None
        if way:
            yield way, entry["flights"], [entry["source"]], False


def flight_schedule(
    searches: list[Stored], now: float, flights=None, direct_only: bool = False, limit: int = 20
) -> dict:
    """Every flight number of the searches with the days it was seen and the searched days it was not. `flights`
    keeps flight numbers (MU286) or airline codes (MU); `direct_only` keeps flights seen as a leg of their own."""
    wanted = {str(f).replace(" ", "").upper() for f in flights or []}
    found: dict[tuple, dict] = {}
    about, spans = [], []  # spans: each search's route and the days it asked for, by direction
    for stored in searches:
        result = stored.result
        query = result["query"]
        route = (tuple(query["origins"]), tuple(query["destinations"]))
        days = searched_days(query)
        counted = {way: {day: 0 for day in each} for way, each in days.items()}
        for way, segments, sources, priced in legs(result):
            start = datetime.fromisoformat(segments[0]["departs"]).date()
            if start in counted.get(way, {}):
                counted[way][start] += 1
            chain = [s["flight"] for s in segments]
            for segment in segments:
                departs = datetime.fromisoformat(segment["departs"])
                arrives = datetime.fromisoformat(segment["arrives"])
                key = (way, segment["flight"], segment["origin"], segment["destination"])
                entry = found.setdefault(
                    key,
                    {
                        "carrier": segment["carrier"],
                        "operating": segment.get("operating"),
                        "days": {},
                        "offsets": set(),
                        "routes": set(),
                        "nonstop": False,
                        "connections": set(),
                    },
                )
                entry["routes"].add((route, way))
                entry["offsets"].add((departs.date() - start).days)
                entry["nonstop"] = entry["nonstop"] or len(segments) == 1
                if len(segments) > 1:
                    places = [segments[0]["origin"], *(s["destination"] for s in segments)]
                    entry["connections"].add(f"{'-'.join(places)}: {' + '.join(chain)}")
                day = entry["days"].setdefault(departs.date(), {"times": set(), "priced": False, "sources": set()})
                day["times"].add(
                    (departs.strftime("%H:%M"), arrives.strftime("%H:%M"), (arrives.date() - departs.date()).days)
                )
                day["priced"] = day["priced"] or priced
                day["sources"].update(sources)
        stamp = stored.stamp({}, now)
        stamp.pop("from_memory")
        spans.append((route, days))
        about.append(
            {
                **stamp,
                "route": f"{','.join(query['origins'])}→{','.join(query['destinations'])}",
                "days": {
                    way: [{"day": day_name(day), "itineraries_seen": count} for day, count in each.items()]
                    for way, each in counted.items()
                },
                "report": {
                    k: v for k, v in brief(result.get("sources", [])).items() if k in ("ok", "empty", "problems")
                },
            }
        )

    rows = []
    for (way, flight, origin, destination), entry in found.items():
        if wanted and not ({flight, entry["carrier"], entry["operating"]} & wanted):
            continue
        if direct_only and not entry["nonstop"]:
            continue
        covered = {
            day + timedelta(days=offset)
            for searched, asked in spans
            for route, side in entry["routes"]
            if searched == route
            for day in asked.get(side, [])
            for offset in entry["offsets"]
        }
        seen = sorted(entry["days"])
        times: dict[tuple, list[str]] = {}
        for day in seen:
            for clock in entry["days"][day]["times"]:
                times.setdefault(clock, []).append(day.isoformat())
        connections = sorted(entry["connections"])
        rows.append(
            {
                "flight": flight,
                "carrier": entry["carrier"],
                "operating": entry["operating"],
                "from": origin,
                "to": destination,
                "direction": way,
                "nonstop": entry["nonstop"],
                "times": [
                    {"departs": d, "arrives": a, "days_later": later, "on": on}
                    for (d, a, later), on in sorted(times.items(), key=lambda item: item[1][0])
                ],
                "seen_on": [day_name(day) for day in seen],
                "weekdays_seen": [name for i, name in enumerate(WEEKDAYS) if any(d.weekday() == i for d in seen)],
                "not_seen_on": [day_name(day) for day in sorted(covered - set(seen))],
                "unpriced_on": [day_name(day) for day in seen if not entry["days"][day]["priced"]],
                "sources": sorted(set().union(*(entry["days"][day]["sources"] for day in seen))),
                "connections": connections[:CONNECTIONS_SHOWN],
                "connections_total": len(connections),
            }
        )
    # Each way, the nonstop flights first, then those seen on most days, earliest first.
    rows.sort(
        key=lambda r: (r["direction"] != "outbound", not r["nonstop"], -len(r["seen_on"]), r["times"][0]["departs"])
    )
    return {
        "searches": about,
        "flights": rows[:limit],
        "shown": {"flights": min(limit, len(rows)), "of": len(rows)},
        "coverage": COVERAGE,
    }
