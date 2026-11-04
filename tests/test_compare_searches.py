import json
from pathlib import Path

import pytest

from travelops import mcp as api
from travelops.app import build
from tests.fakes import fake_searches

# Two searches made the same day, cut to six cards each: an invented town for the Saturday night of 5 June and
# of 3 July.
FIXTURES = Path(__file__).parent / "fixtures" / "searches"


def search(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
async def app(tmp_path):
    value = build(tmp_path, None)
    yield value
    await value.close()


@pytest.fixture
def tools(app):
    return api.Tools(app, fake_searches(app))


def ids(app):
    june = app.results.put("stays", "jun", search("lakeford-2027-06-05.json"))
    july = app.results.put("stays", "jul", search("lakeford-2027-07-03.json"))
    return june.id, july.id


async def test_the_same_hotels_are_set_side_by_side_source_by_source(app, tools):
    june, july = ids(app)
    found = await tools.compare_stay_searches(june, july)
    assert (found["in_both"], found["only_in_a"], found["only_in_b"]) == (5, 1, 1)
    assert found["currency"] == "EUR" and found["a"]["rates_day"] == found["b"]["rates_day"] == "2026-10-21"
    assert (found["a"]["checkin"], found["b"]["checkin"]) == ("2027-06-05", "2027-07-03")
    trip = found["by_source"]["tripcom"]
    assert (trip["stays"], trip["median_per_night_a"], trip["median_per_night_b"]) == (5, 19.36, 24.11)
    assert trip["median_difference"] == 2.23, "the median of the differences, not of the prices"
    assert (trip["dearer_in_b"], trip["cheaper_in_b"], trip["same"]) == (3, 1, 1)
    assert trip["other_room"] == 2, "Birchwood and Capsule Select show another room in July"
    rows = {(r["name"].split(" (")[0], r["source"]): r for r in found["stays"]}
    heron = rows["Little Heron Hotel", "tripcom"]
    assert (heron["per_night_a"], heron["per_night_b"]) == (14.31, 13.82)
    assert (heron["difference"], heron["percent"]) == (-0.49, -3.4)
    assert heron["price_basis"] == ["total_with_taxes", "total_with_taxes"]
    assert "checkIn=2027-07-03" in heron["link_b"]
    harbour = rows["Harbourview Lakeford Harbour Road", "booking"]
    assert (harbour["total_a"], harbour["total_b"]) == (36.0, 33.0), "Booking against Booking, not against Trip.com"
    assert found["shown"] == {"stays": 6, "of": 6}


async def test_the_bars_apply_to_both_searches(app, tools):
    june, july = ids(app)
    found = await tools.compare_stay_searches(june, july, min_rating=9.0)
    assert (found["in_both"], found["only_in_a"], found["only_in_b"]) == (4, 1, 0), "Harbourview 8.1, Capsule Inn 8.7"
    assert set(found["by_source"]) == {"tripcom"}
    assert found["b"]["filtered"]["by"][0]["filter"] == "min_rating"


async def test_another_currency_or_kind_or_the_same_search_is_refused(app, tools):
    june, july = ids(app)
    other = search("lakeford-2027-07-03.json")
    other["currency"] = "USD"
    dollars = app.results.put("stays", "usd", other).id
    flights = app.results.put("flights", "f", {"cards": []}).id
    for a, b, why in (
        (june, dollars, "EUR and USD"),
        (june, june, "two different"),
        (june, flights, "flights search"),
    ):
        with pytest.raises(Exception, match=why):
            await tools.compare_stay_searches(a, b)
