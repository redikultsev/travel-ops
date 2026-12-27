"""What a source is: `fetch` goes to the network through the context, `parse` turns raw bodies into offers.
`parse` never touches the network, so parsers are tested and repaired on recorded answers."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Awaitable, Callable, Generic, Protocol, TypeVar

from ..net.browser import BrowserSessions
from ..net.client import Net


class ParseError(Exception):
    """The answer is not in the shape we know. The raw body stays in the cache for repair."""


class NotConfigured(Exception):
    pass


class SignedOut(Exception):
    """The user signed in to the site (`travelops login`), and its answer is no longer theirs: the session ended.
    Not a fall back to anonymous prices: they sign in again."""


class SourceFault(Exception):
    """The site answered with its own server error. Not a block and not our bug."""


class ArgumentsRejected(Exception):
    """The site rejected the arguments we sent as invalid: our bug, not an answer about the trip."""


# Seconds a source that reads many pages keeps for handing over what it has read before its run is cut.
SPARE = 5.0


@dataclass
class Context:
    net: Net
    browser: BrowserSessions
    now: Callable[[], datetime]
    until: float | None = None  # when this run is cut, by `time.monotonic()`; None: never

    async def in_time(self, page: Awaitable):
        """`page`, or a TimeoutError shortly before the run is cut: a source with pages already read then returns
        them instead of losing them all to the cut."""
        if self.until is None:
            return await page
        return await asyncio.wait_for(page, max(0.0, self.until - SPARE - time.monotonic()))


@dataclass
class Coverage:
    """Whether everything a site has under a ceiling was read: its own count against the listings read. A source
    that gives no count, or a search with no ceiling, cannot be complete; it says what it read."""

    read: int
    counted: int | None = None  # what the site says it has for the search, under the ceiling
    ceiling_eur: float | None = None  # for the whole stay; None: none was asked
    complete: bool = False
    why: str | None = None  # why an incomplete read stopped short, in the source's own words ("pages", "budget")


@dataclass
class Parsed:
    offers: list = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # e.g. "results truncated: 120 of 300"
    coverage: Coverage | None = None
    # Flights the source listed without an offer (a tuple of Segments per leg): evidence of a schedule, never a price.
    listed: list = field(default_factory=list)


Query = TypeVar("Query", contravariant=True)


class Source(Protocol, Generic[Query]):
    """A site or server that answers the queries of one kind: a FlightQuery, a StayQuery or a GroundQuery. A new
    instance serves one search, and every date and route of that search is a run of it.

    `max_requests` is the most one run can send: deadlines are made from it. A source whose runs usually send
    fewer, because a handshake is shared or a second page is rare, also says `typical_requests(query)`, and the
    wait told before a search is made from that. Without it the ceiling is what is told."""

    name: str

    def max_requests(self, query: Query) -> int: ...
    async def fetch(self, query: Query, ctx: Context) -> list[bytes]: ...
    def parse(self, raws: list[bytes], query: Query, seen_at: datetime) -> Parsed: ...
