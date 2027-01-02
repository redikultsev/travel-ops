import json
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote

import pytest

from travelops.core.stays import StayQuery
from travelops.net.client import Response
from travelops.sources.base import Context, NotConfigured, ParseError
from travelops.sources.stays import googlehotels
from travelops.sources.stays.googlehotels import Source

FIXTURES = Path(__file__).parents[1] / "fixtures" / "googlehotels"
SEARCH = (FIXTURES / "istanbul-2026-11-14.txt").read_bytes()
DETAIL = (FIXTURES / "santa-sophia-detail.txt").read_bytes()
NOW = datetime(2026, 10, 8, tzinfo=timezone.utc)
QUERY = StayQuery("Istanbul, Turkey", date(2026, 11, 14), date(2026, 11, 18))


def inner(body: str) -> list:
    return json.loads(json.loads(unquote(body[len("f.req="):]))[0][0][1])


def test_a_search_card_gives_the_stays_total_rating_out_of_10_and_place():
    parsed = Source().parse([SEARCH], QUERY, NOW)
    assert len(parsed.offers) == 18
    santa = next(o for o in parsed.offers if o.stay.name == "Santa Sophia Hotel")
    assert santa.rate.total.amount == Decimal("101") and santa.rate.total.currency == "EUR", "four nights, as shown"
    assert santa.stay.rating == 7.8 and santa.stay.reviews == 1609, "3.9 of 5"
    assert round(santa.stay.lat, 3) == 41.007 and santa.rate.charges is None, "taxes are not stated"
    assert santa.rate.link.url.startswith("https://www.google.com/travel/search?q=Santa%20Sophia%20Hotel")


def test_a_hotels_own_answer_lists_each_sellers_total():
    entry = googlehotels.hotels(googlehotels.answer(DETAIL))[0]
    assert [(name, int(total.amount), room) for name, total, room in googlehotels.sellers(entry)] == [
        ("Expedia.dk", 223, None),
        ("Agoda", 101, None),
        ("TUI.com", 135, None),
        ("Vio.com", 120, None),
    ]


def test_a_seller_names_the_room_its_price_is_for():
    seller = [["Booking.com", 184, "/aclk"], None, None, None, None, None, None,
              [["Deluxe Double Room", []]], True, 1, 3, None,
              [None, None, None, None, ["€54", None, 54], ["€216", None, 216]]]
    entry = [None] * 6 + [[None, None, [None, None, [seller]]]]
    ((name, total, room),) = googlehotels.sellers(entry)
    assert (name, total.amount, room) == ("Booking.com", Decimal("216"), "Deluxe Double Room")


def test_the_request_carries_dates_party_bars_and_the_hotel_asked():
    asked = replace(QUERY, adults=1, children=1, children_ages=(7,), min_rating=8.5, max_night_eur=90.0)
    body = inner(googlehotels.request(asked, "istanbul hotels", stars=4, entity="ChcI"))
    text, params, meta = body
    assert text == "istanbul hotels" and meta[5] == "ChcI"
    assert params[1] == [[[3], [2, 12]], 1], "one adult and a child of seven"
    assert params[2][1][1] == [[2026, 11, 14], [2026, 11, 18], 4]
    details, _, _, price, rating = params[4]
    assert details[1] == [4] and details[4] == 3 and details[6] == "EUR"
    assert price == [None, [None, 90], 1] and rating == 8, "4.0 of 5 and up"
    assert googlehotels.guest_rating(6.0) is None


def test_an_answer_without_its_frame_is_not_an_empty_city():
    with pytest.raises(ParseError):
        Source().parse([b")]}'\n<html>unusual traffic</html>"], QUERY, NOW)


async def test_a_lookup_details_the_closest_name_and_returns_every_seller():
    calls = []

    class Net:
        async def request(self, source, method, url, data=None, headers=None):
            calls.append(inner(data))
            return Response(200, DETAIL if calls[-1][2][5] else SEARCH)

    ctx = type("Ctx", (), {"net": Net()})()
    offers = await Source().lookup(QUERY, "Santa Sophia Hotel", ctx, NOW)
    assert calls[1][2][5] == next(
        e[20] for e in googlehotels.hotels(googlehotels.answer(SEARCH)) if e[1] == "Santa Sophia Hotel"
    ), "the hotel of that name, not the first of the list"
    assert [o.rate.seller for o in offers][:2] == ["googlehotels:Expedia.dk", "googlehotels:Agoda"]


async def test_more_than_one_room_is_not_configured():
    with pytest.raises(NotConfigured):
        await Source().fetch(replace(QUERY, rooms=2), None)


def test_google_does_not_state_whether_its_totals_hold_taxes():
    """A seller's link can carry `taxDisplayMode=BP` (Trip.com's), but Google's own answer says nothing of taxes."""
    parsed = Source().parse([SEARCH], QUERY, NOW)
    assert {o.rate.price_basis() for o in parsed.offers} == {"not_stated"}
    assert {o.rate.fees_included for o in parsed.offers} == {None}


def test_a_card_gives_the_hotel_class_google_states():
    """`entry[3]` is ["3-star hotel", 3]; Google's own "GREAT PRICE for a 4-star hotel" badge names the same class."""
    stays = {o.stay.name: o.stay for o in Source().parse([SEARCH], QUERY, NOW).offers}
    assert stays["Santa Sophia Hotel"].stars == 3
    assert stays["ayþe 'M' sultana"].stars == 2
    assert stays["Porta Romanos Hotel"].stars == 4 and stays["ACTUEL LİFE HOTEL"].stars == 4
    assert stays["The Laila Hotel"].stars is None, "no class stated"


def test_a_less_than_usual_badge_is_the_sites_claim_for_the_cards_price():
    offers = {o.stay.name: o.rate for o in Source().parse([SEARCH], QUERY, NOW).offers}
    kocak, royal = offers["KOCAK PENSION OTEL"].claim, offers["The Royal Luxury Hotel"].claim
    assert (kocak.percent, kocak.against, kocak.was) == (22, "usual_price", None)
    assert (royal.percent, royal.against) == (41, "usual_price")
    assert offers["ayþe 'M' sultana"].claim.percent == 27
    assert offers["Santa Sophia Hotel"].claim is None, "a GREAT PRICE badge states no percent"
    assert offers["Divas Hotel"].claim is None
    assert sum(rate.claim is not None for rate in offers.values()) == 3


async def test_a_sellers_price_in_a_hotels_own_answer_carries_no_claim_of_the_card():
    """The badge is for the card's cheapest price; each seller's own price is another one."""
    calls = []

    class Net:
        async def request(self, source, method, url, data=None, headers=None):
            calls.append(inner(data))
            return Response(200, DETAIL if calls[-1][2][5] else SEARCH)

    ctx = type("Ctx", (), {"net": Net()})()
    offers = await Source().lookup(QUERY, "KOCAK PENSION OTEL", ctx, NOW)
    assert offers and {o.rate.claim for o in offers} == {None}


async def test_under_a_ceiling_the_search_walks_up_the_price_until_an_answer_goes_past_it(monkeypatch):
    from dataclasses import replace

    nights, lows = list(range(10, 70)), []

    def entry(price):
        found = [None] * 21
        found[1], found[2], found[9], found[20] = f"Hotel {price}", [[46.0, 14.5]], f"m{price}", f"k{price}"
        found[6] = [None, None, [None, None, [f"€{price * 4}"]]]
        return found

    class Net:
        async def request(self, source, method, url, data=None, headers=None):
            asked = inner(data)[1][4][3]
            low = asked[0][1] if asked[0] else 0
            lows.append(low)
            assert asked[1] == [None, 41]
            shown = [p for p in nights if p >= low][:18]
            shown += nights[: 18 - len(shown)]
            body = json.dumps([entry(p) for p in shown])
            return Response(200, ('[["wrb.fr","AtySUc",' + json.dumps(body) + ',null]]').encode())

    query = replace(QUERY, max_night_eur=40.5)
    assert query.nights == 4
    source = googlehotels.Source()
    raws = await source.fetch(query, Context(Net(), None, lambda: NOW))
    parsed = source.parse(raws, query, NOW)
    assert lows == [0, 27], "the next answer starts at the last night seen"
    assert parsed.coverage.complete and parsed.coverage.read == 31 and parsed.coverage.ceiling_eur == 162.0
    lows.clear()
    monkeypatch.setattr(googlehotels, "SWEEP", 1)
    cut = source.parse(await source.fetch(query, Context(Net(), None, lambda: NOW)), query, NOW).coverage
    assert (cut.why, cut.reached_eur, cut.complete) == ("pages", 108, False)
    monkeypatch.undo()
    nights[:] = [*range(10, 30), *range(30, 36)]  # nothing between 36 and the ceiling: Google starts over
    shown_again = source.parse(await source.fetch(query, Context(Net(), None, lambda: NOW)), query, NOW)
    assert shown_again.coverage.complete and shown_again.coverage.read == 26
    nights[:] = range(10, 70)
    lows.clear()
    await source.fetch(replace(query, starts=(("googlehotels", 108.0),)), Context(Net(), None, lambda: NOW))
    assert lows[0] == 27
