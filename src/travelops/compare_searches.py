"""The same stays in two searches, such as one week's dates against another's: which properties both list, what a
night costs in each, and the medians. Nothing is searched: both searches are in memory, and each price is one they
returned. A property is the same when the two searches share one of its listings (a source and its own id); its
prices are compared source by source, so that a change is never one site's price against another's."""

from __future__ import annotations

import copy
from datetime import date
from decimal import Decimal
from statistics import median
from typing import Callable

from .cards import amount, price_basis
from .memory import Stored

CENT = Decimal("0.01")


def _keys(card: dict) -> set[tuple[str, str]]:
    return {(entry["source"], str(entry["source_id"])) for entry in card.get("listed_on") or [card["stay"]]}


def _nights(result: dict) -> int:
    asked = result["query"]
    return (date.fromisoformat(asked["checkout"]) - date.fromisoformat(asked["checkin"])).days


def _cheapest(card: dict, source: str, currency: str) -> tuple[Decimal, dict] | None:
    priced = [
        (Decimal(str(value)), rate)
        for rate in card["rates"]
        if rate.get("source", card["stay"]["source"]) == source and (value := amount(rate, currency)) is not None
    ]
    return min(priced, key=lambda item: item[0]) if priced else None


def _passing(stored: Stored, view: Callable[[Stored], dict]) -> tuple[list[dict], dict]:
    """The full cards of a search that pass the view's bars, and what the view hid. A view cuts a card's rates to
    its first few; the comparison wants every source's cheapest, so it reads the cards as stored."""
    full = copy.deepcopy(stored.result["cards"])
    shown = view(stored)
    kept = {(c["stay"]["source"], str(c["stay"]["source_id"])) for c in shown["cards"]}
    return [c for c in full if (c["stay"]["source"], str(c["stay"]["source_id"])) in kept], shown


def _side(stored: Stored, shown: dict, cards: list[dict]) -> dict:
    asked = stored.result["query"]
    return {
        "search_id": stored.id,
        "place": asked["place"],
        "checkin": asked["checkin"],
        "checkout": asked["checkout"],
        "nights": _nights(stored.result),
        "adults": asked.get("adults"),
        "searched_at": shown.get("searched_at"),
        "age_minutes": shown.get("age_minutes"),
        "rates_day": stored.result.get("rates_day"),
        "stays_after_filters": len(cards),
        **({"filtered": shown["filtered"]} if shown.get("filtered") else {}),
    }


def _money(value: Decimal) -> float:
    return float(value.quantize(CENT))


def compare_stay_searches(first: Stored, second: Stored, view: Callable[[Stored], dict], limit: int = 30) -> dict:
    """`view(stored)` is the view whose bars both searches pass through (the profile's, and any asked)."""
    if first.kind != "stays" or second.kind != "stays":
        raise ValueError("both searches must be stay searches")
    if first.id == second.id:
        raise ValueError("name two different searches")
    currency = first.result["currency"]
    if second.result["currency"] != currency:
        raise ValueError(
            f"the searches are in {currency} and {second.result['currency']}: search one of them again in the other's "
            "currency"
        )
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer from 1 to 200")
    cards_a, shown_a = _passing(first, view)
    cards_b, shown_b = _passing(second, view)
    nights_a, nights_b = _nights(first.result), _nights(second.result)
    by_key: dict[tuple[str, str], dict] = {}
    for card in cards_b:
        for key in _keys(card):
            by_key.setdefault(key, card)
    rows, matched_b, unpriced = [], set(), 0
    for card in cards_a:
        other = next((by_key[key] for key in sorted(_keys(card)) if key in by_key), None)
        if other is None:
            continue
        matched_b.add(id(other))
        shared = sorted({s for s, _ in _keys(card)} & {s for s, _ in _keys(other)})
        for source in shared:
            a, b = _cheapest(card, source, currency), _cheapest(other, source, currency)
            if a is None or b is None:
                unpriced += 1
                continue
            (total_a, rate_a), (total_b, rate_b) = a, b
            night_a, night_b = total_a / nights_a, total_b / nights_b
            row = {
                "name": card["stay"]["name"],
                "source": source,
                "per_night_a": _money(night_a),
                "per_night_b": _money(night_b),
                "difference": _money(night_b - night_a),
                "percent": float(((night_b - night_a) / night_a * 100).quantize(Decimal("0.1"))) if night_a else None,
                "total_a": _money(total_a),
                "total_b": _money(total_b),
                "price_basis": [price_basis(rate_a), price_basis(rate_b)],
                "room": [rate_a.get("room"), rate_b.get("room")],
                "seller": [rate_a.get("seller"), rate_b.get("seller")],
                "link_a": (rate_a.get("link") or {}).get("url"),
                "link_b": (rate_b.get("link") or {}).get("url"),
                "rating": card["stay"].get("rating"),
                "reviews": card["stay"].get("reviews"),
            }
            rows.append(row)
    summary = {}
    for source in sorted({row["source"] for row in rows}):
        mine = [row for row in rows if row["source"] == source]
        nights = [(Decimal(str(r["per_night_a"])), Decimal(str(r["per_night_b"]))) for r in mine]
        summary[source] = {
            "stays": len(mine),
            "median_per_night_a": _money(median(a for a, _ in nights)),
            "median_per_night_b": _money(median(b for _, b in nights)),
            "median_difference": _money(median(b - a for a, b in nights)),
            "dearer_in_b": sum(1 for a, b in nights if b > a),
            "cheaper_in_b": sum(1 for a, b in nights if b < a),
            "same": sum(1 for a, b in nights if b == a),
            "other_basis": sum(1 for r in mine if r["price_basis"][0] != r["price_basis"][1]),
            "other_room": sum(1 for r in mine if r["room"][0] != r["room"][1]),
        }
    rows.sort(key=lambda r: (r["source"], r["difference"]))
    caveats = [
        "per night is the stay's total over its nights, each search's own total; amounts are in "
        f"{currency}, converted at each search's `rates_day` where the seller charges in another currency, so a "
        "gap of a few units can rest on the rate",
        "the room can differ between the two dates (`room`, counted in `other_room`): a source shows one room per "
        "stay, its cheapest or its first",
        "the totals are what the sources show; the total charged is seen only at the payment step",
    ]
    if any(item["other_basis"] for item in summary.values()):
        caveats.append("`other_basis` stays have their taxes stated in one search and not in the other")
    return {
        "a": _side(first, shown_a, cards_a),
        "b": _side(second, shown_b, cards_b),
        "currency": currency,
        "in_both": len({id(c) for c in cards_a if any(k in by_key for k in _keys(c))}),
        "only_in_a": sum(1 for c in cards_a if not any(k in by_key for k in _keys(c))),
        "only_in_b": sum(1 for c in cards_b if id(c) not in matched_b),
        **({"unpriced_pairs": unpriced} if unpriced else {}),
        "by_source": summary,
        "stays": rows[:limit],
        "shown": {"stays": min(limit, len(rows)), "of": len(rows)},
        "caveats": caveats,
    }
