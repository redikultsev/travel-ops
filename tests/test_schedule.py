import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from travelops import mcp as api
from travelops.app import build
from travelops.core.flights import FlightQuery
from travelops.core.money import Rates
from travelops.memory import Results
from travelops.schedule import flight_schedule
from travelops.search import search_flights
from travelops.serialize import flight_search_json
from travelops.sources.base import Context
from travelops.sources.flights import google
from tests.fakes import fake_searches

FIXTURES = Path(__file__).parent / "fixtures" / "google"
NOW = datetime(2026, 10, 26, 16, 43, tzinfo=timezone.utc)
RATES = Rates("EUR", {}, "offline-test")
# Google, Athens to Milan Linate, 28 to 30 May 2027: a search of the 29th with flex_days=1.
FLEX = FlightQuery(("ATH",), ("LIN",), date(2027, 5, 29), flex_days=1)
PAGES = json.loads((FIXTURES / "ath-lin-2027-05-28-30.json").read_text())


class Recorded(google.Source):
    async def fetch(self, query, ctx):
        return [json.dumps(PAGES[query.depart.isoformat()]).encode()]


async def recorded_search(query, sources, ctx, rates, currency, **kwargs):
    return await search_flights(query, [Recorded()], Context(None, None, lambda: NOW), rates, currency)


async def stored_flex():
    found = await recorded_search(FLEX, None, None, RATES, "EUR")
    return Results(None, clock=lambda: NOW.timestamp()).put("flights", "key", flight_search_json(found, RATES))


def entry(schedule, flight, origin):
    return next(row for row in schedule["flights"] if row["flight"] == flight and row["from"] == origin)


async def test_flights_without_a_price_are_stored_with_the_search_but_never_as_cards():
    stored = await stored_flex()
    assert [[s["flight"] for s in leg["flights"]] for leg in stored.result["listed"]] == [
        ["V7829", "V71523", "V78588"],
        ["V7829", "V7829", "V78588"],
    ]
    assert all(leg["source"] == "google" for leg in stored.result["listed"])
    assert not any(s["flight"] == "V7829" for card in stored.result["cards"] for s in card["outbound"])
    assert "listed" not in stored.result["sources"][0]


async def test_a_schedule_says_the_days_a_flight_was_seen_and_the_searched_days_it_was_not():
    schedule = flight_schedule([await stored_flex()], NOW.timestamp(), limit=100)
    searched = schedule["searches"][0]
    assert [d["day"] for d in searched["days"]["outbound"]] == ["2027-05-28 Fri", "2027-05-29 Sat", "2027-05-30 Sun"]
    assert searched["report"]["ok"] == ["google"] and searched["age_minutes"] == 0
    # The evening flight to Bari is AZ4487 on Saturday and AZ9472 on Sunday; Friday has neither.
    saturday = entry(schedule, "AZ4487", "ATH")
    assert saturday["seen_on"] == ["2027-05-29 Sat"] and saturday["weekdays_seen"] == ["Sat"]
    assert saturday["not_seen_on"] == ["2027-05-28 Fri", "2027-05-30 Sun"]
    assert saturday["times"] == [{"departs": "22:50", "arrives": "07:30", "days_later": 1, "on": ["2027-05-29"]}]
    assert saturday["direction"] == "outbound" and not saturday["nonstop"] and saturday["unpriced_on"] == []
    assert saturday["connections_total"] > 1 and saturday["connections"][0].startswith("ATH-BRI-")
    assert entry(schedule, "AZ9472", "ATH")["seen_on"] == ["2027-05-30 Sun"]
    # A later flight of a connection leaves a day after the searched one: its searched days shift with it.
    onward = entry(schedule, "AZ4487", "BRI")
    assert onward["seen_on"] == ["2027-05-30 Sun"] and onward["not_seen_on"] == ["2027-05-29 Sat", "2027-05-31 Mon"]
    # Volotea is listed on Saturday without a price: a schedule's evidence, never a price.
    volotea = entry(schedule, "V7829", "ATH")
    assert volotea["unpriced_on"] == ["2027-05-29 Sat"] and volotea["sources"] == ["google"]
    assert "not proof" in schedule["coverage"]


async def test_a_schedule_narrows_to_flights_or_airlines_and_cuts_to_a_limit():
    stored = await stored_flex()
    only = flight_schedule([stored], NOW.timestamp(), flights=["v7 829"])
    assert {(r["flight"], r["from"]) for r in only["flights"]} == {("V7829", "ATH"), ("V7829", "BRI")}
    airline = flight_schedule([stored], NOW.timestamp(), flights=["V7"], limit=2)
    assert all(r["carrier"] == "V7" for r in airline["flights"]) and airline["shown"]["flights"] == 2
    assert airline["shown"]["of"] > 2
    assert flight_schedule([stored], NOW.timestamp(), direct_only=True)["flights"] == []


def test_a_round_trip_schedule_has_both_ways_and_the_outbound_flights_no_return_was_priced_for():
    query = FlightQuery(("LJU",), ("IST",), date(2026, 11, 14), date(2026, 11, 17))
    parsed = google.Source().parse([(FIXTURES / "lju-ist-2026-11-14-17.json").read_bytes()], query, NOW)
    assert len(parsed.listed) == 5 and all(leg[0].origin == "LJU" for leg in parsed.listed)
    sold = {o.itinerary.outbound for o in parsed.offers}
    assert not any(leg in sold for leg in parsed.listed)


@pytest.fixture
async def app(tmp_path):
    value = build(tmp_path, None)
    yield value
    await value.close()


async def test_the_tool_reads_a_stored_search_and_views_do_not_carry_the_listed_flights(app):
    tools = api.Tools(app, fake_searches(app, flights=recorded_search))
    found = await tools.search_flights(origin="ATH", destination="LIN", depart="2027-05-29", flex_days=1)
    assert "listed" not in found
    refined = await tools.refine_flights(found["search_id"])
    assert "listed" not in refined
    schedule = await tools.flight_schedule(found["search_id"], flights=["AZ4487"])
    assert schedule["searches"][0]["search_id"] == found["search_id"]
    assert {r["from"] for r in schedule["flights"]} == {"ATH", "BRI"}
    again = await tools.flight_schedule([found["search_id"], found["search_id"]], flights=["AZ4487"])
    assert entry(again, "AZ4487", "ATH")["seen_on"] == ["2027-05-29 Sat"]
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError, match="no search"):
        await tools.flight_schedule("fnothere")
