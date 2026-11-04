"""Whose request it was. Runs of one source overlap (one per route and date), and a counter kept per source
cannot tell them apart: each run would report the requests of its neighbours as its own."""

from __future__ import annotations

from collections import Counter
from contextvars import ContextVar

# Set by a run for its own task; everything the run awaits, or starts, counts into it.
RUN: ContextVar[Counter | None] = ContextVar("travelops_run", default=None)


def count(totals: Counter | None, source: str) -> None:
    if totals is not None:
        totals[source] += 1
    run = RUN.get()
    if run is not None:
        run[source] += 1


# What a run's requests met, by the same run: answer codes ("http_200"), answers served from the cache, browser
# pages, and the seconds waited for our own spacing between requests.
SEEN: ContextVar[dict | None] = ContextVar("travelops_seen", default=None)


def seen(what: str, amount: float = 1) -> None:
    found = SEEN.get()
    if found is not None:
        found[what] = round(found.get(what, 0) + amount, 3)


# The raw-cache keys of the answers a run was served, in the order it was served them: its tape. A run that broke
# is played again from its tape, its fetch included, without asking the site.
TAPE: ContextVar[list | None] = ContextVar("travelops_tape", default=None)


def taped(key: str, sha: str | None = None, method: str = "", url: str = "") -> None:
    """Each entry: the request's key, the hash of the body served, and the request's method and address, by which
    a replay finds the answer to a request whose key changed (a fresh id, the time)."""
    tape = TAPE.get()
    if tape is not None:
        tape.append([key, sha, method, url])
