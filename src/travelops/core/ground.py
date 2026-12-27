"""Trains and buses: one way between two places on one day. Places are names, not codes: each source resolves them
itself and its stations say what it understood."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime

from .common import Link
from .money import Money

MODES = ("train", "bus", "ferry", "van")  # a van is a shared minibus with a timetable, sold like a bus


@dataclass(frozen=True)
class GroundQuery:
    origin: str
    destination: str
    depart: date
    adults: int = 1
    children: int = 0
    modes: tuple[str, ...] = ("train", "bus")


@dataclass(frozen=True)
class Ride:
    """One vehicle from one station to another. A time without a zone is the local time the source printed. A source
    that sells several vehicles as one trip without saying where it changes gives one ride, their modes joined by
    "+" ("bus+ferry")."""

    mode: str
    origin: str
    destination: str
    departs: datetime
    arrives: datetime
    carrier: str | None = None
    number: str | None = None


@dataclass(frozen=True)
class GroundOffer:
    rides: tuple[Ride, ...]
    price: Money  # for the whole party
    seller: str
    source: str
    link: Link | None
    seen_at: datetime
    # True when the price is the cheapest class, from which the party may not all find a seat.
    price_from: bool = False
    # Per-seat prices by class, for trains: seat, open berth, compartment, sleeper.
    classes: dict[str, Money] = field(default_factory=dict)
    rating: float | None = None  # 0-10, of the carrier or the train
    reviews: int | None = None
    minutes: int | None = None  # the length the source states, when its times have no zone
    changes: int | None = None  # as the source states them, when its one ride stands for several vehicles

    def duration_min(self) -> int | None:
        if self.minutes is not None:
            return self.minutes
        first, last = self.rides[0].departs, self.rides[-1].arrives
        if first.tzinfo is None or last.tzinfo is None:
            return None  # local times of two places say nothing of the hours between them
        return int((last - first).total_seconds() // 60)


def folded(text: str) -> str:
    """Lower case without accents, for comparing a place with a station name."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))
