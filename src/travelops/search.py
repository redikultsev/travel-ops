"""One search: every source × every date runs concurrently and in isolation. A failed source never fails the
search; it gets a status and a reason in words. Merging happens once, over everything that came back."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable

from .core.flights import FlightQuery, on_route
from .core.ground import GroundOffer, GroundQuery
from .core.money import Money, Rates, UnknownCurrency
from .core.report import SourceReport, Status, combine, narrows
from .core.stays import StayQuery
from .merge.flights import FlightCard, merge_flights
from .merge.stays import StayCard, list_stays
from .net.browser import BrowserUnavailable, NoAnswer
from .net.client import Blocked, Offline
from .net.limiter import Limiter, Quarantined
from .journal import RECORD
from .net.tally import RUN, SEEN, TAPE
from .sources.base import ArgumentsRejected, Context, NotConfigured, ParseError, SignedOut, SourceFault

log = logging.getLogger("travelops.search")
# Told of each source of a search as soon as it has answered: (source name, its offers, its report).
Arrived = Callable[[str, list, SourceReport], None]
# Tracebacks of our own bugs go here, not to the screen: the app sends it to a file in the data directory.
trace = logging.getLogger("travelops.trace")
trace.propagate = False
trace.addHandler(logging.NullHandler())


def keep_traces(path) -> None:
    """Write the tracebacks of failed sources to `path`, once per process."""
    if not any(isinstance(h, logging.FileHandler) for h in trace.handlers):
        handler = logging.FileHandler(path, encoding="utf-8", delay=True)
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        trace.addHandler(handler)


@dataclass
class FlightSearch:
    query: FlightQuery
    currency: str
    cards: list[FlightCard]
    reports: list[SourceReport]
    # (source, legs) a source listed without an offer: what `flight_schedule` reads besides the cards.
    listed: list = field(default_factory=list)


@dataclass
class StaySearch:
    query: StayQuery
    currency: str
    cards: list[StayCard]
    reports: list[SourceReport]


@dataclass
class GroundSearch:
    query: GroundQuery
    currency: str
    offers: list[GroundOffer]
    reports: list[SourceReport]


def until(moment: float) -> str:
    """When a rest ends, as a person reads it: the time today, the day and time later, with the clock's offset so
    that nobody reads it in another zone."""
    when = datetime.fromtimestamp(moment).astimezone()
    offset = when.strftime("%z")
    zone = f"UTC{offset[:3]}:{offset[3:]}"
    if when.date() == datetime.now().astimezone().date():
        return f"{when:%H:%M} {zone}"
    return f"{when:%Y-%m-%d %H:%M} {zone}"


def moment_iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec="seconds")


# Failures of the connection itself, before any answer: curl's codes for an unresolved host, a refused or reset
# connection, a TLS handshake cut short, nothing received; the browser's words for the same.
CURL_LOST = {5, 6, 7, 35, 52, 55, 56}
BROWSER_LOST = re.compile(
    r"NS_ERROR_(?:NET_\w+|CONNECTION_REFUSED|UNKNOWN_HOST|OFFLINE|PROXY_\w+)|net::ERR_(?:INTERNET_DISCONNECTED|"
    r"NAME_NOT_RESOLVED|CONNECTION_\w+|NETWORK_CHANGED|PROXY_\w+|TUNNEL_\w+)"
)


def connection_lost(exc: BaseException) -> str | None:
    """The reason in a few words when no connection was made or it was cut, along the chain of causes."""
    seen = exc
    while seen is not None:
        text = str(seen)
        if (m := re.search(r"curl: \((\d+)\) ([^.]*)", text)) and int(m[1]) in CURL_LOST:
            return f"no connection: {m[2].strip()} (curl {m[1]})"
        if m := BROWSER_LOST.search(text):
            return f"no connection: {m[0]}"
        seen = seen.__cause__ or seen.__context__
    return None


async def run_source(
    source, query, ctx: Context, timeout: float, label: str = "", screen=None
) -> tuple[list, SourceReport]:
    """One source, one date, one route. Runs as a task of its own: `gather` gives each run a context of
    its own, so the tally it sets here is not seen by its neighbours. `screen(offers, query)` keeps the offers
    that answer the query and says in notes what it left out. The journal, when the search keeps one, gets the
    run's report, what its requests met and what it fetched, so that its parser can be run on it again."""
    got: dict = {}
    offers, report = await _run_source(source, query, ctx, timeout, label, screen, got)
    if (record := RECORD.get()) is not None:
        try:
            record(source.name, label, query, got.get("raws"), report, got.get("seen") or {}, got.get("tape"))
        except Exception:
            log.exception("could not journal a run of %s", source.name)
    return offers, report


async def _run_source(source, query, ctx: Context, timeout: float, label, screen, got: dict):
    started = time.monotonic()
    # This run's own requests: runs of one source overlap, so the source's total would count the neighbours too.
    mine: Counter = Counter()
    RUN.set(mine)
    got["seen"], got["tape"] = {}, []
    SEEN.set(got["seen"])
    TAPE.set(got["tape"])

    def report(
        status: Status,
        reason: str = "",
        notes: list[str] | None = None,
        offers: int = 0,
        coverage=None,
        retry_after: float | None = None,
    ) -> SourceReport:
        return SourceReport(
            source.name,
            status,
            reason,
            notes or ([label] if label and status not in (Status.OK, Status.EMPTY) else []),
            offers,
            mine[source.name],
            round(time.monotonic() - started, 1),
            asdict(coverage) if coverage is not None else None,
            moment_iso(retry_after) if retry_after is not None else None,
        )

    ctx = replace(ctx, until=time.monotonic() + timeout)
    try:
        raws = await asyncio.wait_for(source.fetch(query, ctx), timeout)
        got["raws"] = raws
        parsed = source.parse(raws, query, ctx.now())
    except Quarantined as exc:
        return [], report(Status.BLOCKED, f"resting after a block until {until(exc.until)}", retry_after=exc.until)
    except Blocked as exc:
        return [], report(Status.BLOCKED, str(exc))
    except (TimeoutError, asyncio.TimeoutError) as exc:
        # A single request that hung says so itself; an empty message is the deadline of the whole run, which our
        # own request budget for the source can be the cause of.
        reason = str(exc) or f"no answer in {timeout:.0f} s"
        if not str(exc) and ctx.net:
            bucket = Limiter.bucket(source.name, ctx.net.exit)
            if (free := ctx.net.limiter.window_wait(bucket)) > 0:
                # The site was not slow: we stopped asking it, to keep within our own budget.
                rule = ctx.net.limiter.rule(bucket)
                reason = (
                    f"our own request budget for {source.name} ({rule.window} per {rule.per / 60:.0f} min) is spent; "
                    + (f"it frees in {math.ceil(free / 60)} min" if free >= 60 else "it frees within a minute")
                )
                return [], report(Status.THROTTLED, reason, retry_after=time.time() + free)
        return [], report(Status.TIMEOUT, reason)
    except ParseError as exc:
        return [], report(Status.UNPARSED, f"answer not understood: {exc}")
    except NoAnswer as exc:
        return [], report(Status.UNPARSED, str(exc))
    except (NotConfigured, BrowserUnavailable) as exc:
        return [], report(Status.NOT_CONFIGURED, str(exc))
    except SignedOut as exc:
        return [], report(Status.SIGNED_OUT, str(exc))
    except SourceFault as exc:
        return [], report(Status.FAILED, str(exc))
    except ArgumentsRejected as exc:
        return [], report(Status.FAILED, f"our bug: {exc}")
    except Offline as exc:  # only a replayed run is offline: it asked for something its tape does not hold
        return [], report(Status.FAILED, f"not replayable: {exc}")
    except Exception as exc:
        if lost := connection_lost(exc):
            return [], report(Status.UNREACHABLE, lost)
        # Our bug: keep the search alive and name it in one line; the traceback goes to the log file.
        first = str(exc).splitlines()[0][:200] if str(exc) else ""
        log.error("%s failed: %s: %s", source.name, type(exc).__name__, first)
        trace.error("%s failed", source.name, exc_info=exc)
        return [], report(Status.FAILED, f"{type(exc).__name__}: {exc}")
    offers, notes = parsed.offers, list(parsed.notes)
    if screen is not None:
        offers, left_out = screen(offers, query)
        notes += left_out
    status = Status.OK if offers else Status.EMPTY

    # A note that narrows the answer says which date and route it is about; the others read the same for all.
    def labelled(note: str) -> str:
        if not label or not narrows(note):
            return note
        missing = [part for part in label.split(" ") if not note.startswith(part) and f" {part}" not in note[:40]]
        return f"{' '.join(missing)}: {note}" if missing else note

    notes = [labelled(note) for note in notes]
    if label and not offers:
        notes.append(f"{label}: no offers")
    done = report(status, notes=notes, offers=len(offers), coverage=getattr(parsed, "coverage", None))
    done.listed = list(getattr(parsed, "listed", []))
    return offers, done


def on_the_route(offers: list, query: FlightQuery) -> tuple[list, list[str]]:
    """Flights that land where they were asked to. A source that took a place for another is not an answer."""
    kept = [o for o in offers if on_route(o.itinerary, query.origins, query.destinations)]
    if len(kept) == len(offers):
        return offers, []
    strays = {o.itinerary.outbound[-1].destination for o in offers if o not in kept}
    return kept, [
        f"{len(offers) - len(kept)} offers fly elsewhere than asked ({', '.join(sorted(strays))}) "
        "and were left out: the source took the place for another"
    ]


def completed(offers: list) -> tuple[list, Counter]:
    """Partial itineraries given the stops of another source's itinerary of the same flights; those no other source
    listed are left out and counted by source: a connection without its stops cannot be shown or filtered."""
    full = {o.itinerary.chain(): o.itinerary for o in offers if not o.itinerary.partial}
    kept, dropped = [], Counter()
    for o in offers:
        if not o.itinerary.partial:
            kept.append(o)
        elif (match := full.get(o.itinerary.chain())) is not None:
            kept.append(replace(o, itinerary=match))
        else:
            dropped[o.fare.source] += 1
    return kept, dropped


def deadline(source, query, ctx: Context, timeout: float, runs: int = 1, within: float | None = None) -> float:
    """`timeout` is what the site may take to answer. Our own request spacing is added on top: every run of a
    source waits in one queue, so without this a search over several dates would time out on its own politeness.
    A source that reads one long list may say with `reading_s` how much longer than an answer that takes.
    `within` is how long the caller waits for the whole search: past it nobody hears the answer."""
    longest = math.inf if within is None else within
    timeout += source.reading_s(query) if hasattr(source, "reading_s") else 0
    if not ctx.net:
        return min(timeout, longest)
    spacing = ctx.net.limiter.longest_wait(Limiter.bucket(source.name, ctx.net.exit), source.max_requests(query) * runs)
    return min(timeout + spacing, longest)


async def by_source(runs: list[tuple], arrived: Arrived | None = None) -> list[tuple[list, SourceReport]]:
    """Each source's offers and one report, in the order of `runs` (a source and the coroutines of its runs).
    `arrived(name, offers, report)` hears of a source as soon as its last run is done, not when the slowest of the
    others is: a search cut short keeps what came."""

    async def one(source, coroutines):
        done = await asyncio.gather(*coroutines)
        offers, report = [o for found, _ in done for o in found], combine([report for _, report in done])
        if arrived is not None:
            arrived(source.name, offers, report)
        return offers, report

    return list(await asyncio.gather(*(one(source, coroutines) for source, coroutines in runs)))


async def search_flights(
    query: FlightQuery,
    sources: list,
    ctx: Context,
    rates: Rates,
    currency: str,
    timeout: float = 120,
    sharing: int = 1,
    arrived: Arrived | None = None,
    within: float | None = None,
) -> FlightSearch:
    """Every date and every route is its own run of a source: one that fails costs that date or route only.
    `sharing` is how many searches run at once over the same sources: they wait in the same queues, so each
    gets that much more time before it is called a timeout. `within` is the most the whole search may
    take, for a caller that stops listening."""
    dates = query.date_pairs()
    routes = [(o, d) for o in query.origins for d in query.destinations]
    jobs = []
    for source in sources:
        for depart, back in dates:
            for origin, destination in routes:
                label = " ".join(
                    part
                    for part in (
                        depart.isoformat() if len(dates) > 1 else "",
                        f"{origin}-{destination}" if len(routes) > 1 else "",
                    )
                    if part
                )
                jobs.append(
                    (source, replace(query.on(depart, back), origins=(origin,), destinations=(destination,)), label)
                )
    runs = len(dates) * len(routes) * sharing
    found = await by_source(
        [
            (
                source,
                [
                    run_source(s, q, ctx, deadline(s, q, ctx, timeout, runs, within), label, on_the_route)
                    for s, q, label in jobs
                    if s is source
                ],
            )
            for source in sources
        ],
        arrived,
    )
    return assemble_flights(query, found, rates, currency)


def assemble_flights(query: FlightQuery, found: list[tuple[list, SourceReport]], rates: Rates, currency: str):
    """A flight search from each source's offers and report: those that arrived so far, or all of them."""
    offers, dropped = completed([o for offers, _ in found for o in offers])
    reports = [replace(report, notes=list(report.notes), listed=[]) for _, report in found]
    listed = [(report.source, leg) for _, report in found for leg in report.listed]
    for report in reports:
        if dropped[report.source]:
            report.notes.append(
                f"{dropped[report.source]} connections only {report.source} listed were left out: it names their "
                "flights but not where they change planes"
            )
    return FlightSearch(query, currency, merge_flights(offers, rates, currency), reports, listed)


def night_cap_eur(query: StayQuery, rates: Rates, currency: str) -> float | None:
    """`max_total` as a nightly price in EUR, the unit the sites filter by; None when it cannot be converted."""
    if query.max_total is None:
        return None
    try:
        whole = rates.convert(Money(Decimal(str(query.max_total)), currency), "EUR").amount
    except UnknownCurrency:
        return None
    return float(whole) / query.nights


async def search_stays(
    query: StayQuery,
    sources: list,
    ctx: Context,
    rates: Rates,
    currency: str,
    timeout: float = 120,
    sharing: int = 1,
    arrived: Arrived | None = None,
    within: float | None = None,
) -> StaySearch:
    asked = replace(query, max_night_eur=night_cap_eur(query, rates, currency))
    found = await by_source(
        [(s, [run_source(s, asked, ctx, deadline(s, asked, ctx, timeout, sharing, within))]) for s in sources], arrived
    )
    return assemble_stays(query, found, rates, currency)


def assemble_stays(query: StayQuery, found: list[tuple[list, SourceReport]], rates: Rates, currency: str):
    offers = [o for offers, _ in found for o in offers]
    return StaySearch(query, currency, list_stays(offers, rates, currency, query.place), [rep for _, rep in found])


async def search_ground(
    query: GroundQuery,
    sources: list,
    ctx: Context,
    rates: Rates,
    currency: str,
    timeout: float = 120,
    sharing: int = 1,
    arrived: Arrived | None = None,
    within: float | None = None,
) -> GroundSearch:
    """Each source answers for every mode it carries. Offers are not merged across sources: two sources name one
    station in two languages, and a bus at the same minute may be another company's."""
    found = await by_source(
        [(s, [run_source(s, query, ctx, deadline(s, query, ctx, timeout, sharing, within))]) for s in sources], arrived
    )
    return assemble_ground(query, found, rates, currency)


def assemble_ground(query: GroundQuery, found: list[tuple[list, SourceReport]], rates: Rates, currency: str):
    return GroundSearch(query, currency, [o for offers, _ in found for o in offers], [rep for _, rep in found])


def expected_requests(source, query) -> int:
    """What a search usually costs. `max_requests` is the ceiling, kept for deadlines: telling the user the ceiling
    makes a two-minute search look like six and asks for a confirmation nobody needs."""
    return getattr(source, "typical_requests", source.max_requests)(query)


def estimate(query, sources: list, limiter, exit_: str) -> float:
    """Sources run in parallel, requests within a source wait for each other: the slowest source decides."""
    return max(
        (limiter.estimate(Limiter.bucket(s.name, exit_), expected_requests(s, query)) for s in sources), default=0.0
    )


def estimate_flights(query: FlightQuery, sources: list, limiter, exit_: str) -> float:
    """Every date and route of a flight search is a run of each source: one route's requests times the runs."""
    runs = len(query.date_pairs()) * len(query.origins) * len(query.destinations)
    one = replace(query, origins=query.origins[:1], destinations=query.destinations[:1])
    return max(
        (limiter.estimate(Limiter.bucket(s.name, exit_), expected_requests(s, one) * runs) for s in sources),
        default=0.0,
    )
