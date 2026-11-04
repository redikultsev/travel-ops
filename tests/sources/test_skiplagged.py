import json
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

from travelops.core.flights import Baggage, Fare, FlightOffer, FlightQuery, Itinerary, Segment, at_airport
from travelops.core.money import Money
from travelops.search import completed
from travelops.sources.flights import skiplagged
from travelops.sources.flights.skiplagged import Source

FIXTURES = Path(__file__).parents[1] / "fixtures" / "skiplagged"
NOW = datetime(2026, 10, 8, tzinfo=timezone.utc)
ONE_WAY = FlightQuery(("LJU",), ("IST",), date(2026, 11, 14))
ROUND = FlightQuery(("LJU",), ("LIS",), date(2026, 11, 20), date(2026, 11, 24))


def parsed(name, query):
    return Source().parse([(FIXTURES / name).read_bytes()], query, NOW)


def test_a_nonstop_is_whole_and_a_connection_is_a_chain():
    found = parsed("lju-ist-2026-11-14.json", ONE_WAY)
    nonstop = next(o for o in found.offers if o.itinerary.outbound[0].flight == "JP426")
    assert not nonstop.itinerary.partial and nonstop.itinerary.outbound[0].destination == "IST"
    assert (nonstop.fare.price.amount, nonstop.fare.price.currency) == (88, "USD")
    assert nonstop.fare.link.url.endswith("#trip=JP426")
    chain = next(o for o in found.offers if len(o.itinerary.outbound) == 2)
    assert chain.itinerary.partial and chain.itinerary.chain()[0][0] == ("JP1106", "JP1424")
    assert "several tickets" in found.notes[-1]


def test_a_round_trip_names_the_flights_back():
    found = parsed("lju-lis-2026-11-20-24.json", ROUND)
    first = found.offers[0]
    assert [s.flight for s in first.itinerary.inbound] == ["JP563"] and first.itinerary.inbound[0].origin == "LIS"
    assert first.itinerary.partial, "the way out changes planes somewhere unnamed"


def test_hidden_city_fares_are_left_out():
    data = json.loads((FIXTURES / "lju-ist-2026-11-14.json").read_text())
    data["flights"][0]["attributes"] = ["hidden-city", "nonstop"]
    found = Source().parse([json.dumps(data).encode()], ONE_WAY, NOW)
    assert all(o.itinerary.outbound[0].flight != "JP426" for o in found.offers)
    assert any("1 hidden-city fares were left out" in n for n in found.notes)


def test_a_chain_takes_the_stops_of_another_sources_same_flights_or_is_left_out():
    found = parsed("lju-ist-2026-11-14.json", ONE_WAY)
    chain = next(o for o in found.offers if o.itinerary.partial)
    first, last = chain.itinerary.outbound[0], chain.itinerary.outbound[-1]
    stop = at_airport("2026-11-14T10:00:00", "VIE")
    whole = Itinerary(
        (
            Segment(first.carrier, first.flight, "LJU", "VIE", first.departs, stop),
            Segment(last.carrier, last.flight, "VIE", "IST", stop.replace(hour=11), last.arrives),
        )
    )
    other = FlightOffer(
        whole, Fare(Money("100", "EUR"), "kupibilet", "kupibilet", "economy", Baggage(), None, NOW)
    )
    kept, dropped = completed([other, chain, replace(chain, itinerary=replace(chain.itinerary, outbound=(
        replace(first, flight="ZZ1"), last)))])
    assert [o.itinerary for o in kept] == [whole, whole], "completed with the stop at Vienna"
    assert dropped == {"skiplagged": 1}


async def test_one_call_per_route_and_the_shortest_when_there_are_more():
    calls = []

    class Server:
        async def call(self, ctx, tool, arguments):
            calls.append(arguments)
            return {"flights": [], "pagination": {"totalAvailable": 140}}

    source = Source()
    source.server = Server()
    await source.fetch(ONE_WAY, None)
    assert [c["sort"] for c in calls] == ["price", "duration"] and calls[0]["limit"] == skiplagged.AT_MOST
    assert calls[0]["maxStops"] == "one" and "offset" not in calls[1]


def test_a_one_way_card_in_a_round_trip_answer_is_left_out_not_the_answer():
    payload = json.loads((FIXTURES / "lju-lis-2026-11-20-24.json").read_bytes())
    stray = dict(payload["flights"][0])
    stray.pop("returnFlight")
    stray["id"] = stray["id"].split("|")[0] if "|" in stray["id"] else stray["id"]
    payload["flights"].append(stray)
    found = Source().parse([json.dumps(payload).encode()], ROUND, NOW)
    assert found.offers and any("one way where a round trip was asked" in n for n in found.notes)


async def test_a_city_code_is_not_sent_to_skiplagged():
    import pytest

    from travelops.sources.base import Context, NotConfigured

    with pytest.raises(NotConfigured, match="not city codes"):
        await Source().fetch(FlightQuery(("AMS",), ("MOW",), date(2026, 11, 14)), Context(None, None, lambda: NOW))


def test_virtual_interlining_is_several_tickets_and_standard_is_one():
    found = parsed("lju-ist-2026-11-14.json", ONE_WAY)
    tickets = {o.itinerary.chain()[0][0]: o.fare.tickets for o in found.offers}
    assert tickets[("JP426",)] == 1 and tickets[("JP1106", "JP1424")] == 2
    # One way of a round trip on several tickets makes the whole trip several.
    assert {o.fare.tickets for o in parsed("lju-lis-2026-11-20-24.json", ROUND).offers} == {2}


async def test_a_city_code_beside_airports_is_said_not_searched():
    from travelops.sources.base import Context

    class Server:
        async def call(self, ctx, tool, arguments):
            return json.loads((FIXTURES / "lju-ist-2026-11-14.json").read_bytes())

    source = Source()
    source.server = Server()
    query = FlightQuery(("LJU",), ("IST", "MOW"), date(2026, 11, 14))
    raws = await source.fetch(query, Context(None, None, lambda: NOW))
    assert raws, "the airport pair is searched"
    assert any("not searched: LJU-MOW" in n for n in source.parse(raws, query, NOW).notes)
