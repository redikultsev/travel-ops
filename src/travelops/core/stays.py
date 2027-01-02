"""Stay model. Ratings are kept on one 0–10 scale; Airbnb's 0–5 is doubled at the boundary."""

from __future__ import annotations

import re

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from .common import Link
from .money import Money


def rating_out_of_10(value: float | None, scale: float) -> float | None:
    return None if value is None else round(float(value) * 10 / scale, 1)


@dataclass(frozen=True)
class StayQuery:
    place: str
    checkin: date
    checkout: date
    adults: int = 2
    children: int = 0
    rooms: int = 1
    children_ages: tuple[int, ...] = ()  # sites price a child by age; a count alone is not enough for some
    # Bars a source may apply itself, so that its pages hold what passes them rather than what it ranks first.
    # The view applies them again: a source that cannot is not trusted to have.
    min_rating: float | None = None  # 0–10
    max_total: float | None = None  # the whole stay, in the currency of the search
    max_night_eur: float | None = None  # `max_total` per night in EUR, set by the search for the sources
    must_have: tuple[str, ...] = ()  # amenities, as `must_have` names them ("washer"), for sources that filter by them
    # The centre of the place, (lat, lon) from `geo.centre`, set by the search for the sources: a site that reads the
    # name alone can take it for a street of the same name elsewhere.
    center: tuple[float, float] | None = None
    # How far out to look, and from which point (lat, lon) when it is not the centre: for a site that can measure.
    within_km: float | None = None
    near: tuple[float, float] | None = None
    # Where a resumed search goes on: (source, EUR for the whole stay) for each source that stopped part of the way
    # up the price. Everything cheaper was read before.
    starts: tuple[tuple[str, float], ...] = ()

    def start(self, source: str) -> float:
        """The price of the whole stay, in EUR, from which `source` is to read; 0 from the beginning."""
        return dict(self.starts).get(source, 0.0)

    @property
    def nights(self) -> int:
        return (self.checkout - self.checkin).days


@dataclass(frozen=True)
class Stay:
    source: str
    source_id: str
    name: str
    kind: Literal["hotel", "apartment", "room", "house", "shared_room", "other"]
    lat: float | None
    lon: float | None
    rating: float | None  # 0–10
    reviews: int | None
    photos: tuple[str, ...] = ()
    amenities: tuple[str, ...] = ()
    district: str | None = None
    center_km: float | None = None  # from the centre of the place, as the source states it
    stars: int | None = None  # the hotel class, 1 to 5, as the source states it


@dataclass(frozen=True)
class Claim:
    """A discount a site claims for a rate, in its own terms. Reported as the site's word, never as a saving:
    struck-through prices are often not a price anyone paid."""

    percent: int  # off, as the site says it, or as its struck price makes it
    against: Literal["struck_price", "usual_price"]  # a struck-through earlier price; the stay's own usual price
    was: Money | None = None  # the struck-through price

    def __post_init__(self) -> None:
        if (self.against == "struck_price") != (self.was is not None):
            raise ValueError("a struck price is said with its amount, and only then")

    @classmethod
    def struck(cls, was: Money, now: Money) -> Claim | None:
        """The site's struck-through price against the price it charges; None when it is not higher."""
        if was.currency != now.currency or was.amount <= now.amount:
            return None
        return cls(int((1 - now.amount / was.amount) * 100), "struck_price", was)


@dataclass(frozen=True)
class Rate:
    total: Money
    seller: str
    source: str
    link: Link
    seen_at: datetime
    free_cancel_until: date | None = None
    meals: str | None = None
    room: str | None = None
    charges: Money | None = None  # taxes and fees on top of `total`; zero when included; None when not stated
    free_cancellation: bool | None = None
    pay_at_property: bool | None = None
    before_taxes: bool = False  # the source states that taxes come on top, without their amount
    fees_included: bool | None = None  # the source states that its fees (service, cleaning) are in the price
    claim: Claim | None = None  # the discount the site claims for this rate
    # Seen under the user's own sign-in to the site (`travelops login`): their member prices, not anyone's.
    signed_in: bool = False
    deals: tuple[str, ...] = ()  # the deals the site names on the rate, as it names them ("Genius")

    def price_basis(self) -> str:
        """What the price that counts (`all_in`, else `total`) holds, as the source states it: "total_with_taxes",
        "before_taxes" or "not_stated". The total charged is seen only at the payment step, which is not read."""
        if self.all_in() is not None:
            return "total_with_taxes"
        return "before_taxes" if self.before_taxes else "not_stated"

    def all_in(self) -> Money | None:
        """What the stay costs with the stated taxes and charges, when the source states them."""
        if self.charges is None or self.charges.currency != self.total.currency:
            return None
        return Money(self.total.amount + self.charges.amount, self.total.currency)

    def per_night(self, nights: int) -> Money:
        return Money((self.total.amount / nights).quantize(Decimal("0.01")), self.total.currency)


@dataclass(frozen=True)
class StayOffer:
    stay: Stay
    rate: Rate


def kind_of_room(room: str | None) -> str:
    """What the human gets, as far as a room name tells: a bed among strangers is not a room of one's own."""
    text = (room or "").lower()
    if (
        re.search(r"\bdorm(itory|itories|s)?\b", text)
        or "bunk bed" in text
        or text.startswith("bed in")
        or "shared room" in text
    ):
        return "shared_room"
    if "apartment" in text or "studio" in text or "suite" in text or "flat" in text:
        return "apartment"
    if any(word in text for word in ("house", "home", "villa", "chalet", "bungalow", "cottage", "cabin")):
        return "house"
    if "room" in text:
        return "room"
    return "other"


def kind_of_listing(title: str | None) -> str:
    """Airbnb names the kind of place before the town: "Apartment in Sibenik", "Shared room in hostel"."""
    text = (title or "").lower().split(" in ")[0] if " in " in (title or "").lower() else (title or "").lower()
    whole = (title or "").lower()
    if text.startswith("shared room") or "shared room" in whole:
        return "shared_room"
    if text in ("room", "private room", "hotel room") or text.endswith(" room"):
        return "room"
    if any(word in text for word in ("apartment", "condo", "loft", "flat", "rental unit", "studio")):
        return "apartment"
    if any(
        word in text
        for word in ("home", "house", "villa", "cabin", "cottage", "bungalow", "chalet", "guesthouse", "townhouse")
    ):
        return "house"
    if "hotel" in text or "hostel" in text:
        return "hotel"
    return "other"


AMENITY_WORDS = {
    # What people ask for, and how the sites spell it once punctuation is gone.
    "wifi": ("wifi", "internet"),
    "ac": ("airconditioning", "acsplit", "accentral", "acwindow", "acportable"),
    "air conditioning": ("airconditioning", "acsplit", "accentral", "acwindow", "acportable"),
    "parking": ("parking",),
    "kitchen": ("kitchen",),
    "washer": ("washer", "washingmachine", "laundry"),
    "breakfast": ("breakfast",),
    "pool": ("pool",),
    "balcony": ("balcony", "terrace", "patio"),
    "workspace": ("workspace", "desk"),
    "elevator": ("elevator", "lift"),
    "pets": ("petsallowed", "petfriendly", "petswelcome"),
}


def has_amenity(amenities: list[str], wanted: str) -> bool:
    squeeze = lambda text: "".join(ch for ch in text.lower() if ch.isalnum())
    needles = AMENITY_WORDS.get(wanted.strip().lower(), (squeeze(wanted),))
    return any(needle in squeeze(item) for item in amenities for needle in needles)


NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}


def bedrooms_of(room: str | None) -> int | None:
    """Bedrooms as a room name states them: "Two-Bedroom Apartment", "2 bedrooms", "Studio" (none apart)."""
    import re

    text = (room or "").lower()
    match = re.search(r"\b(one|two|three|four|five|six|\d)[- ]bedrooms?\b", text)
    if match:
        word = match[1]
        return int(word) if word.isdigit() else NUMBERS[word]
    if "studio" in text:
        return 0
    return None
