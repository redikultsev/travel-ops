import json
from datetime import date, datetime, timezone

import pytest

from travelops.core.flights import FlightQuery
from travelops.net.client import Response
from travelops.sources.base import Context, ParseError
from travelops.sources.flights.onetwotrip import Source, challenge

NOW = datetime(2026, 10, 5, tzinfo=timezone.utc)
QUERY = FlightQuery(("LJU",), ("MOW",), date(2026, 11, 14))


async def test_fetch_one_requested_cabin_and_whole_party():
    class FakeNet:
        calls = []

        async def request(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return Response(200, b'{"prices":{},"trips":{},"transportationVariants":{}}')

    net = FakeNet()
    query = FlightQuery(QUERY.origins, QUERY.destinations, QUERY.depart, adults=2, cabin="business")
    raws = await Source().fetch(query, Context(net, None, lambda: NOW))
    assert len(raws) == 1 and len(net.calls) == Source().max_requests(query) == 1
    params = net.calls[0][1]["params"]
    assert params["route"] == "1411LJUMOW" and params["cs"] == "B" and params["ad"] == "2"
    assert params["showDeeplink"] == "true"
    assert "sc=B&p=2_0_0" in net.calls[0][1]["headers"]["referer"]


def test_success_status_can_still_be_rate_limited():
    assert challenge(Response(200, b'{"error":"ATTEMPTS_EXCEEDED"}'))


def recorded():
    from pathlib import Path

    return (Path(__file__).parents[1] / "fixtures/onetwotrip/lju-mow-2026-11-14-0.json").read_bytes()


def test_recorded_prices_and_complete_chain():
    from travelops.core.money import Money

    parsed = Source().parse([recorded()], QUERY, NOW)
    assert len(parsed.offers) == 102
    first = parsed.offers[0]
    assert [s.flight for s in first.itinerary.outbound] == ["JP426", "DP996"]
    assert first.itinerary.outbound[0].departs.isoformat() == "2026-11-14T00:50:00+01:00"
    assert first.itinerary.outbound[-1].arrives.isoformat() == "2026-11-14T23:25:00+03:00"
    assert first.itinerary.duration().total_seconds() == 1235 * 60
    assert first.fare.price == Money("29472.75", "RUB")
    assert first.fare.cabin == "economy"
    assert first.fare.baggage.checked == 0
    assert first.fare.baggage.carry_on is None
    assert first.fare.refundable is None
    assert first.fare.link.kind == "ticket" and first.fare.link.url.startswith("https://www.onetwotrip.com/ru/f/book/")
    assert "requested cabin: economy" in parsed.notes


def test_empty_garbage_missing_return_and_results_link():
    assert Source().parse([b'{"prices":{},"transportationVariants":{},"trips":{}}'], QUERY, NOW).offers == []
    with pytest.raises(ParseError):
        Source().parse([b"{}"], QUERY, NOW)
    one_way_answer = Source().parse(
        [recorded()], FlightQuery(QUERY.origins, QUERY.destinations, QUERY.depart, date(2026, 11, 16)), NOW
    )
    assert one_way_answer.offers == [] and "one-way halves" in one_way_answer.notes[-1]
    data = json.loads(recorded())
    for price in data["prices"].values():
        price.pop("deeplink", None)
    first = Source().parse([json.dumps(data).encode()], QUERY, NOW).offers[0]
    assert first.fare.link.kind == "results" and "sc=E&p=1_0_0" in first.fare.link.url


def test_recorded_round_trip_keeps_whole_trips_and_counts_the_halves():
    from pathlib import Path

    raw = (Path(__file__).parents[1] / "fixtures/onetwotrip/lju-zad-round-trip-2026-10-22.json").read_bytes()
    query = FlightQuery(("LJU",), ("ZAD",), date(2026, 10, 22), date(2026, 10, 23))
    parsed = Source().parse([raw], query, NOW)
    assert len(parsed.offers) == 3
    assert all(
        o.itinerary.outbound[0].origin == "LJU" and o.itinerary.inbound[-1].destination == "LJU" for o in parsed.offers
    )
    assert all(o.itinerary.inbound[0].departs.date() == date(2026, 10, 23) for o in parsed.offers)
    assert "2 one-way halves of split round trips were left out; search each direction for them" in parsed.notes


@pytest.mark.live
async def test_live_search():
    from tests.live import check_source

    offers = await check_source(Source(), QUERY)
    assert offers[0].fare.link is not None


def test_the_site_says_which_fares_are_several_tickets():
    data = json.loads(recorded())
    flags = {price_id: price["isMultiticket"] for price_id, price in data["prices"].items()}
    offers = Source().parse([recorded()], QUERY, NOW).offers
    assert sorted(o.fare.tickets for o in offers) == sorted(2 if flag else 1 for flag in flags.values())
    for price in data["prices"].values():
        price.pop("isMultiticket"), price.pop("is2OW4RT", None)
    assert {o.fare.tickets for o in Source().parse([json.dumps(data).encode()], QUERY, NOW).offers} == {None}
