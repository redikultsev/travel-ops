from dataclasses import replace
from datetime import date, datetime, timezone
import pytest
from travelops.core.stays import StayQuery
from travelops.net.browser import Session
from travelops.net.client import Response
from travelops.sources.base import Context, NotConfigured, ParseError, SourceFault
from travelops.sources.stays.booking import Source, challenge

QUERY = StayQuery("Ljubljana", date(2026, 11, 14), date(2026, 11, 16))
NOW = datetime(2026, 10, 5, tzinfo=timezone.utc)


def walk_page(prices, counted):
    """A results page Booking would send: `counted` is its "properties found", one card per nightly price."""
    cards = "".join(
        f'<div data-testid="property-card"><div data-testid="title">Stay {p}</div>'
        f'<a href="https://www.booking.com/hotel/si/s{p}.html">x</a>'
        f'<span data-testid="price-and-discounted-price">€ {p * 2}</span></div>'
        for p in prices
    )
    return f'<html><div data-testid="search-results"><h1>Ljubljana: {counted:,} properties found</h1>{cards}</div></html>'.encode()


class Browser:
    async def get(self, *args, **kw):
        assert kw["engine"] == "chromium" and kw["ready_cookie"] == "aws-waf-token"
        return Session({"aws-waf-token": "test"}, "test-agent", "chromium", 0)


async def test_the_search_walks_up_the_price_until_what_passes_is_seen():
    pages = iter([walk_page(range(10, 35), 60), walk_page(range(33, 58), 37), walk_page(range(58, 70), 12)])

    class Net:
        calls = []

        async def request(self, *args, **kw):
            self.calls.append(kw["params"])
            return Response(200, next(pages))

    query = StayQuery("Ljubljana", date(2026, 11, 14), date(2026, 11, 16), min_rating=8.4)
    raws = await Source().fetch(query, Context(Net(), Browser(), lambda: NOW))
    assert len(raws) == 3 and Source().max_requests(query) == 11
    assert [c["nflt"] for c in Net.calls] == [
        "review_score=80;price=EUR-0-10000-1",
        "review_score=80;price=EUR-33-10000-1",
        "review_score=80;price=EUR-55-10000-1",
    ], "each page starts a little below the last card's night; a rating of 8.4 asks Booking for 8+"
    assert all(c["order"] == "price" for c in Net.calls)
    result = Source().parse(raws, query, NOW)
    assert len(result.offers) == 60 and "deduplicated: 60 properties of 60 Booking counts for these filters" in result.notes


async def test_a_ceiling_and_a_short_list_take_one_page():
    class Net:
        calls = []

        async def request(self, *args, **kw):
            self.calls.append(kw["params"])
            return Response(200, walk_page(range(10, 20), 10))

    query = replace(QUERY, max_night_eur=60.4)
    source = Source()
    raws = await source.fetch(query, Context(Net(), Browser(), lambda: NOW))
    assert [c["nflt"] for c in Net.calls] == ["price=EUR-0-61-1"]
    coverage = source.parse(raws, query, NOW).coverage
    assert coverage.complete and (coverage.read, coverage.counted, coverage.ceiling_eur) == (10, 10, 120.8)


async def test_under_a_ceiling_the_walk_goes_to_its_end_and_is_set_against_the_count():
    import re

    nights = list(range(10, 70))  # 60 properties, one a night's price each

    class Net:
        calls = []

        async def request(self, *args, **kw):
            self.calls.append(kw["params"]["nflt"])
            low, high = map(int, re.search(r"price=EUR-(\d+)-(\d+)", kw["params"]["nflt"]).groups())
            inside = [p for p in nights if low <= p <= high]
            shown = sorted(inside)[:20]  # a page of twenty
            return Response(200, walk_page(shown, len(inside)))

    query = replace(QUERY, max_night_eur=500.0)
    source = Source()
    raws = await source.fetch(query, Context(Net(), Browser(), lambda: NOW))
    assert source.max_requests(query) == 12, "a session and eleven pages: one window of Booking's budget"
    parsed = source.parse(raws, query, NOW)
    assert (parsed.coverage.read, parsed.coverage.counted) == (60, 60) and parsed.coverage.complete
    assert parsed.coverage.why is None
    assert Net.calls[0].endswith("price=EUR-0-500-1") and len(Net.calls) <= 11
    assert Source().parse(raws, QUERY, NOW).coverage.ceiling_eur is None, "no ceiling, no claim"


async def test_a_walk_that_never_reaches_its_end_is_not_complete():
    class Net:
        calls = []

        async def request(self, *args, **kw):
            self.calls.append(kw["params"]["nflt"])
            return Response(200, walk_page(range(10, 35), 60))  # always more than a page, whatever the band

    query = replace(QUERY, max_night_eur=500.0)
    source = Source()
    raws = await source.fetch(query, Context(Net(), Browser(), lambda: NOW))
    parsed = source.parse(raws, query, NOW)
    assert len(Net.calls) == 11 and not parsed.coverage.complete and parsed.coverage.why == "pages"
    assert any("not all of it" in n and "12 requests in 10 minutes" in n and "narrower search" in n for n in parsed.notes)


async def test_a_walk_out_of_time_keeps_the_pages_it_read():
    import asyncio
    import time

    from travelops.sources.base import SPARE

    class Net:
        calls = 0

        async def request(self, *args, **kw):
            self.calls += 1
            if self.calls > 2:
                await asyncio.sleep(60)
            return Response(200, walk_page(range(10, 35), 60))

    query = replace(QUERY, max_night_eur=500.0)
    source = Source()
    raws = await source.fetch(query, Context(Net(), Browser(), lambda: NOW, time.monotonic() + SPARE + 0.5))
    parsed = source.parse(raws, query, NOW)
    assert len(raws) == 2 and parsed.offers and parsed.coverage.why == "time"
    assert any("partial results: the time for one answer ran out" in n for n in parsed.notes)


async def test_children_need_actual_ages():
    with pytest.raises(NotConfigured):
        await Source().fetch(
            StayQuery(QUERY.place, QUERY.checkin, QUERY.checkout, children=1), Context(None, None, lambda: NOW)
        )


async def test_children_are_sent_with_one_age_each():
    class Browser:
        async def get(self, name, url, **kw):
            assert "group_children=2" in url and "age=3&age=9" in url
            return Session({"aws-waf-token": "test"}, "test-agent", "chromium", 0)

    class Net:
        calls = []

        async def request(self, *args, **kw):
            self.calls.append(kw["params"])
            return Response(200, walk_page(range(10, 12), 2))

    family = StayQuery(QUERY.place, QUERY.checkin, QUERY.checkout, adults=2, children=2, children_ages=(3, 9))
    await Source().fetch(family, Context(Net(), Browser(), lambda: NOW))
    assert all(call["age"] == [3, 9] and call["group_children"] == 2 for call in Net.calls)


def test_waf_is_blocked_but_scripts_on_real_pages_are_allowed():
    assert challenge(Response(202, b"Challenge"))
    assert challenge(Response(200, b"normal", {"x-amzn-waf-action": "challenge"}))
    assert challenge(Response(200, b"<html>" + b"normal " * 1000 + b"<script>challenge()</script>")) is None


def recorded():
    from pathlib import Path

    return (Path(__file__).parents[1] / "fixtures/booking/ljubljana-2026-11-14.html").read_bytes()


def test_recorded_cards_total_rating_and_query_links():
    from travelops.core.money import Money

    result = Source().parse([recorded()] * 4, QUERY, NOW)
    assert len(result.offers) == 6
    first = result.offers[0]
    assert first.stay.name == 'Rooms for rent "SARA"' and first.stay.lat is None and first.stay.lon is None
    assert first.stay.rating == 9.0 and first.stay.reviews == 252
    assert len(first.stay.photos) == 1 and first.stay.photos[0].startswith("https://cf.bstatic.com/xdata/images/hotel/")
    assert first.rate.total == Money(45, "EUR") and first.rate.per_night(2) == Money("22.50", "EUR")
    assert first.rate.room == "Twin Room" and first.rate.meals is None
    assert first.rate.free_cancel_until is None
    assert first.rate.link.kind == "property"
    assert first.rate.link.url == (
        "https://www.booking.com/hotel/si/hostel-sara-ljubljana1.en-gb.html"
        "?checkin=2026-11-14&checkout=2026-11-16&group_adults=2&group_children=0&no_rooms=1"
    )
    assert any("deduplicated: 6" in note for note in result.notes)
    assert first.rate.charges == Money(5, "EUR") and first.rate.all_in() == Money(50, "EUR"), "taxes are on top"
    assert first.rate.free_cancellation is True and first.rate.pay_at_property is True
    assert first.stay.district == "Bežigrad, Ljubljana" and first.stay.center_km == 6.7
    assert {o.rate.free_cancellation for o in result.offers} == {True, None}, "silence is not a refusal"
    assert result.offers[4].stay.reviews == 1521


def test_known_empty_and_invalid_html():
    from travelops.sources.base import ParseError

    assert Source().parse([b'<main data-testid="search-results">No properties found</main>'], QUERY, NOW).offers == []
    with pytest.raises(ParseError):
        Source().parse([b"<html>unrelated</html>"], QUERY, NOW)
    with pytest.raises(ParseError, match="price"):
        Source().parse([recorded().replace(b"price-and-discounted-price", b"no-price")], QUERY, NOW)


def test_one_stray_page_loses_its_properties_not_the_search():
    home = b"<html><head><title>Booking.com | Official site</title></head><body>home</body></html>"
    result = Source().parse([recorded(), home], QUERY, NOW)
    assert len(result.offers) == 6
    assert "page 2: not a results page, its properties are missing" in result.notes
    with pytest.raises(ParseError, match="no page"):
        Source().parse([home, home], QUERY, NOW)


@pytest.mark.live
async def test_live_search():
    from tests.live import check_source

    offers = await check_source(Source(), QUERY)
    assert offers[0].rate.link.kind == "property"


async def test_a_server_fault_stops_the_walk_and_is_said():
    class Net:
        def __init__(self, statuses):
            self.statuses = iter(statuses)

        async def request(self, *args, **kw):
            status = next(self.statuses)
            return Response(status, walk_page(range(10, 35), 80) if status == 200 else b"<html>fault</html>")

    raws = await Source().fetch(QUERY, Context(Net([200, 502]), Browser(), lambda: NOW))
    result = Source().parse(raws, QUERY, NOW)
    assert len(result.offers) == 25
    assert any("HTTP 5xx" in note for note in result.notes)
    assert any(note.startswith("the 55 not seen are dearer") for note in result.notes)
    with pytest.raises(SourceFault, match="HTTP 502"):
        await Source().fetch(QUERY, Context(Net([502]), Browser(), lambda: NOW))


def test_a_property_page_gives_amenities_place_rules_and_scores():
    from pathlib import Path

    page = (Path(__file__).parents[1] / "fixtures/booking/property-sibenik.html").read_bytes()
    details = Source().parse_details(page)
    assert details["amenities"][:2] == ["Free WiFi", "Air conditioning"] and "Kitchenette" in details["amenities"]
    assert (round(details["lat"], 4), round(details["lon"], 4)) == (43.7393, 15.8973)
    assert details["address"].startswith("436 Main Square, Sibenik Old Town")
    assert (
        details["check_in"] == "From 14:00 to 22:00"
        and "Cash only: This property only accepts cash payments." in details["rules"]
    )
    assert details["scores"]["Location"] == 9.3 and len(details["photos"]) == 4
    assert "description" not in details, "the property's own prose is not passed on"
    with pytest.raises(ParseError):
        Source().parse_details(b"<html>unrelated</html>")


async def test_one_property_is_found_through_the_search_box():
    from pathlib import Path

    page = (Path(__file__).parents[1] / "fixtures" / "booking" / "ljubljana-2026-11-14.html").read_bytes()

    class Browser:
        async def get(self, *args, **kw):
            return Session({"aws-waf-token": "test"}, "test-agent", "chromium", 0)

    class Net:
        calls = []

        async def request(self, source, method, url, **kw):
            self.calls.append((method, url, kw))
            if url.endswith("autocomplete.json"):
                hits = [
                    {"dest_type": "city", "dest_id": "-74001", "label": "Ljubljana, Slovenia"},
                    {"dest_type": "hotel", "dest_id": "42", "label": 'Rooms for rent "SARA", Ljubljana, Slovenia',
                     "label1": 'Rooms for rent "SARA"', "latitude": 44.8, "longitude": 20.46},
                ]
                return Response(200, __import__("json").dumps({"results": hits}).encode())
            return Response(200, page)

    net = Net()
    offers = await Source().lookup(QUERY, 'Rooms for rent "SARA", Ljubljana', Context(net, Browser(), lambda: NOW), NOW)
    (suggest, results) = net.calls
    assert suggest[2]["queue"] == "lookup" and suggest[2]["json"]["query"] == 'Rooms for rent "SARA", Ljubljana'
    assert results[2]["params"]["dest_id"] == "42" and results[2]["params"]["dest_type"] == "hotel"
    assert "order" not in results[2]["params"] and "nflt" not in results[2]["params"]
    first = offers[0].stay
    assert first.name == 'Rooms for rent "SARA"' and (first.lat, first.lon) == (44.8, 20.46)
    assert all(o.stay.lat is None for o in offers if o.stay.source_id != first.source_id), "only the one named"


async def test_a_name_the_search_box_does_not_know_finds_nothing():
    class Browser:
        async def get(self, *args, **kw):
            return Session({}, "test-agent", "chromium", 0)

    class Net:
        async def request(self, source, method, url, **kw):
            return Response(200, b'{"results": [{"dest_type": "city", "dest_id": "1"}]}')

    assert await Source().lookup(QUERY, "Nowhere Inn", Context(Net(), Browser(), lambda: NOW), NOW) == []


def test_a_property_unavailable_at_the_dates_is_left_out_not_an_error():
    from pathlib import Path

    page = (Path(__file__).parents[1] / "fixtures" / "booking" / "ljubljana-2026-11-14.html").read_bytes()
    sold = (
        b'<div data-testid="property-card"><div data-testid="title">Holiday Inn Express Jing\'an Temple</div>'
        b"<p>This property is unavailable on our site for your dates</p></div>"
    )
    whole = Source().parse([page], QUERY, NOW)
    parsed = Source().parse([page.replace(b"</body>", sold + b"</body>", 1)], QUERY, NOW)
    assert len(parsed.offers) == len(whole.offers) > 0
    assert "1 properties shown as unavailable at these dates left out" in parsed.notes


async def test_a_page_of_twenty_is_full_when_booking_counts_more():
    pages = iter([walk_page(range(10, 30), 50), walk_page(range(29, 49), 31), walk_page(range(49, 60), 11)])

    class Net:
        calls = []

        async def request(self, *args, **kw):
            self.calls.append(kw["params"]["nflt"])
            return Response(200, next(pages))

    raws = await Source().fetch(QUERY, Context(Net(), Browser(), lambda: NOW))
    assert len(raws) == 3, "twenty cards of fifty counted is not the last page"


def test_a_card_outside_the_ceiling_is_not_counted_as_read():
    source = Source()
    source.asked, source.walked = True, True
    query = replace(QUERY, max_night_eur=30.0)
    coverage = source.parse([walk_page([20, 25, 48], 2)], query, NOW).coverage
    assert (coverage.read, coverage.counted, coverage.complete) == (2, 2, True), "48 a night is above 30"



async def test_near_the_ceiling_with_more_counted_the_walk_closes_in_by_halves():
    pages = iter([walk_page(range(10, 30), 70), walk_page(range(30, 50), 50)] + [walk_page(range(44, 64), 30)] * 10)

    class Net:
        calls = []

        async def request(self, *args, **kw):
            self.calls.append(kw["params"]["nflt"])
            return Response(200, next(pages))

    query = replace(QUERY, max_night_eur=45.0)
    await Source().fetch(query, Context(Net(), Browser(), lambda: NOW))
    lows = [int(c.split("EUR-")[1].split("-")[0]) for c in Net.calls]
    assert lows[:3] == [0, 28, 36] and lows[-1] == 44, "past the ceiling's reach, halves: 36, 40, 42, 43, 44"


def test_a_price_says_whether_its_taxes_are_in_it():
    """The three lines Booking's cards carry (2,351 "+€ N taxes and charges", 2,241 "Includes taxes and charges" and
    68 "Additional charges may apply" in the answers kept to 2026-10-26)."""
    page = recorded().replace(b"+\xe2\x82\xac\xc2\xa05 taxes and charges", b"Includes taxes and charges", 1)
    page = page.replace(b"+\xe2\x82\xac\xc2\xa05 taxes and charges", b"Additional charges may apply", 1)
    rates = [o.rate for o in Source().parse([page], QUERY, NOW).offers]
    bases = [(r.price_basis(), r.fees_included, r.charges and r.charges.amount) for r in rates]
    assert bases.count(("total_with_taxes", True, 0)) == 1, "included"
    assert bases.count(("not_stated", None, None)) == 1, "may apply: neither included nor stated"
    assert bases.count(("total_with_taxes", True, 5)) == 4, "on top, and stated: `all_in` holds them"


def test_the_star_class_a_card_states_is_kept_and_booking_s_own_quality_squares_are_not_one():
    """"Property rating: 3 out of 5 stars" is the hotel's class; "3 out of 5 for accommodation quality" is Booking's
    own mark for a flat, not a class. The recorded cards show one price each: nothing struck, so nothing claimed."""
    offers = Source().parse([recorded()], QUERY, NOW).offers
    stars = {o.stay.name: o.stay.stars for o in offers}
    assert stars["B&B Stadion"] == 3
    assert stars["Airport Nikki Apartments"] is None and stars["iDoli Stan"] is None, "squares, not stars"
    assert sum(s is None for s in stars.values()) == 5
    assert {o.rate.claim for o in offers} == {None}
    odd = recorded().replace(b"Property rating: 3 out of 5 stars", b"Property rating: 7 out of 5 stars")
    assert next(o for o in Source().parse([odd], QUERY, NOW).offers if o.stay.name == "B&B Stadion").stay.stars is None


def member_page(cards: str, signed: bool = True) -> bytes:
    """A results page as Booking sends it to a signed-in member: their profile in the header."""
    header = '<button data-testid="header-profile" aria-label="Your account menu">x</button>' if signed else ""
    return (
        f'<html>{header}<div data-testid="search-results"><h1>Lakeford: 3 properties found</h1>{cards}</div></html>'
    ).encode()


def member_card(name: str, now: int, was: int | None = None, genius: bool = False, deal: str | None = None) -> str:
    struck = f'<span aria-hidden="true">Original price € {was}. Current price € {now}.</span>' if was else ""
    return (
        f'<div data-testid="property-card"><div data-testid="title">{name}</div>'
        + ('<span data-testid="genius-badge" aria-label="Genius discounts available at this property."></span>' if genius else "")
        + (f'<span data-testid="property-card-deal">{deal}</span>' if deal else "")
        + f'<a href="https://www.booking.com/hotel/xn/{name.lower()}.html">x</a>'
        + f'<span data-testid="price-and-discounted-price">€ {now}</span>{struck}</div>'
    )


def test_a_signed_in_page_gives_the_member_price_and_names_its_deals():
    from decimal import Decimal

    page = member_page(
        member_card("Harbor", 144, was=159, genius=True)
        + member_card("Quay", 149, was=228, genius=True, deal="Late Escape Deal")
        + member_card("Dock", 191, genius=True)
    )
    rates = {o.stay.name: o.rate for o in Source().parse([page], QUERY, NOW).offers}
    harbor = rates["Harbor"]
    assert harbor.signed_in and harbor.total.amount == Decimal(144) and harbor.deals == ("Genius",)
    assert (harbor.claim.percent, harbor.claim.was.amount) == (9, Decimal(159)), "the struck price, as the site's word"
    assert rates["Quay"].deals == ("Genius", "Late Escape Deal") and rates["Quay"].claim.percent == 34
    assert rates["Dock"].deals == () and rates["Dock"].claim is None, "a badge without a struck price: no deal here"
    anonymous = Source().parse([member_page(member_card("Harbor", 159), signed=False)], QUERY, NOW).offers[0].rate
    assert not anonymous.signed_in and anonymous.deals == ()


async def test_a_search_signed_in_that_gets_an_anonymous_page_says_so_and_does_not_fall_back():
    from travelops.sources.base import SignedOut

    class Net:
        async def request(self, *args, **kw):
            return Response(200, member_page(member_card("Harbor", 159), signed=False))

    class Member(Browser):
        dropped = []

        def signed_in(self, source):
            return True

        def drop(self, source):
            self.dropped.append(source)

    browser = Member()
    with pytest.raises(SignedOut, match="travelops login booking"):
        await Source().fetch(QUERY, Context(Net(), browser, lambda: NOW))
    assert browser.dropped == ["booking"], "the session that is no longer theirs is not reused"


async def test_a_walk_stops_where_the_budget_is_spent_and_keeps_what_it_read():
    class Limiter:
        def window_wait(self, bucket, requests=1):
            return 0.0 if len(Net.calls) < 2 else 300.0  # other searches spent the rest of the window

    class Net:
        calls, limiter, exit = [], Limiter(), ""

        async def request(self, *args, **kw):
            self.calls.append(kw["params"]["nflt"])
            low = int(kw["params"]["nflt"].split("EUR-")[1].split("-")[0])
            return Response(200, walk_page(range(max(low, 10), max(low, 10) + 25), 90))

    query = replace(QUERY, max_night_eur=500.0)
    source = Source()
    raws = await source.fetch(query, Context(Net(), Browser(), lambda: NOW))
    parsed = source.parse(raws, query, NOW)
    assert len(raws) == 2 and len(parsed.offers) > 25, "what was read stays: the run is not lost to its deadline"
    assert parsed.coverage.why == "budget" and any("other searches had spent" in n for n in parsed.notes)


async def test_a_washer_is_asked_of_booking_s_own_filter_and_its_cards_carry_it_once_the_page_shows_it_applied():
    shown = b'<script>{"count":3,"selected":true,"urlId":"roomfacility=34","source":"x"}</script>'

    class Net:
        calls = []

        async def request(self, *args, **kw):
            self.calls.append(kw["params"]["nflt"])
            return Response(200, walk_page(range(10, 13), 3).replace(b"</html>", shown + b"</html>"))

    query = replace(QUERY, max_night_eur=60.0, must_have=("sauna", "washer"))
    source = Source()
    raws = await source.fetch(query, Context(Net(), Browser(), lambda: NOW))
    assert Net.calls == ["price=EUR-0-60-1;roomfacility=34"], "a word Booking has no filter for is not sent"
    parsed = source.parse(raws, query, NOW)
    assert {o.stay.amenities for o in parsed.offers} == {("Washing machine",)}
    assert any("not asked for sauna" in n for n in parsed.notes)
    assert any("asked for washer: every card" in n for n in parsed.notes)
    unshown = Source().parse([walk_page(range(10, 13), 3)], query, NOW)
    assert {o.stay.amenities for o in unshown.offers} == {()}, "a filter the page does not show applied vouches for nothing"
    assert any("does not show its washer filter applied" in n for n in unshown.notes)
