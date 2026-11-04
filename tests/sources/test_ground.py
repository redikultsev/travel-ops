import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from travelops.core.ground import GroundQuery
from travelops.net.client import Response
from travelops.sources.base import Context, NotConfigured
from travelops.sources.ground import tutu
from travelops.sources.ground.tutu import Source as Tutu
from travelops.sources.ground.twelvego import Source as TwelveGo

FIXTURES = Path(__file__).parents[1] / "fixtures"
NOW = datetime(2026, 10, 7, tzinfo=timezone.utc)


def raw(path: str) -> bytes:
    return (FIXTURES / path).read_bytes()


def test_tutu_train_prices_the_party_from_one_seat():
    query = GroundQuery("Moscow", "Saint Petersburg", date(2026, 11, 14), adults=2, modes=("train",))
    parsed = Tutu().parse([raw("tutu-ground/rail-moscow-spb-2026-11-14.json")], query, NOW)
    cheapest = min(parsed.offers, key=lambda o: o.price.amount)
    assert str(cheapest.price.amount) == "2159.98" and cheapest.price.currency == "RUB"
    assert cheapest.price_from and str(cheapest.classes["seat"].amount) == "1079.99"
    ride = cheapest.rides[0]
    assert ride.mode == "train" and ride.number == "746У" and ride.carrier == "ФПК"
    assert ride.origin.startswith("Москва — Ленинградский") and cheapest.duration_min() == 320
    assert cheapest.link.kind == "results" and cheapest.rating == 9.4
    assert "train: results truncated: 5 of 40" in parsed.notes
    assert "train: searched Москва (Москва) to Санкт-Петербург (Санкт-Петербург)" in parsed.notes


def test_tutu_bus_price_is_already_the_party():
    query = GroundQuery("Ljubljana", "Vienna", date(2026, 11, 14), adults=2, modes=("bus",))
    parsed = Tutu().parse([raw("tutu-ground/bus-ljubljana-vienna-2026-11-14.json")], query, NOW)
    (offer,) = parsed.offers
    assert str(offer.price.amount) == "8484.0" and not offer.price_from and offer.classes == {}
    assert offer.rides[0].carrier == "Litas" and offer.duration_min() == 530
    # A name Tutu had several places for is said as a limit, so the agent checks the place.
    assert any(n.startswith("bus: understood as Любляна") and "3 others" in n for n in parsed.notes)


def test_tutu_refuses_an_unknown_basis():
    payload = json.loads(raw("tutu-ground/bus-ljubljana-vienna-2026-11-14.json"))
    payload["meta"]["pricing"]["basis"] = "per_seat"
    query = GroundQuery("Ljubljana", "Vienna", date(2026, 11, 14), modes=("bus",))
    with pytest.raises(Exception, match="price basis"):
        Tutu().parse([json.dumps(payload).encode()], query, NOW)


async def test_tutu_calls_only_search_tools_with_russian_names(monkeypatch):
    calls = []

    class Net:
        async def request(self, source, method, url, **kw):
            calls.append(kw["json"])
            if kw["json"].get("method") == "tools/call":
                body = {"offers": [], "meta": {"pricing": {"basis": "per_seat"}, "checkout_hint": "x"}}
                answer = {"jsonrpc": "2.0", "id": 2, "result": {"structuredContent": body}}
            else:
                answer = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}}
            return Response(200, json.dumps(answer).encode(), {"mcp-session-id": "s"})

    async def russian(ctx, place):
        return {"Ljubljana": "Любляна, Словения", "Vienna": "Вена, Австрия"}[place]

    monkeypatch.setattr(tutu, "russian", russian)
    query = GroundQuery("Ljubljana", "Vienna", date(2026, 11, 14), adults=1, children=1)
    raws = await Tutu().fetch(query, Context(Net(), None, lambda: NOW))
    tools = [c["params"]["name"] for c in calls if c.get("method") == "tools/call"]
    assert tools == ["search_bus"]  # a child's train fare is not known: the train is not asked
    bus = next(c for c in calls if c.get("method") == "tools/call")["params"]["arguments"]
    assert bus["origin"] == "Любляна, Словения" and bus["children"] == 1
    assert json.loads(raws[0]) == {"mode": "train", "skipped": "children's train fares are not priced"}
    assert "checkout_hint" not in json.loads(raws[1])["meta"]


def test_12go_drops_stops_short_of_the_place_and_prices_each_seat():
    query = GroundQuery("Ljubljana", "Sarajevo", date(2026, 11, 14), adults=2, modes=("train", "bus"))
    parsed = TwelveGo().parse([raw("12go/ljubljana-sarajevo-2026-11-14.json")], query, NOW)
    assert [str(o.price.amount) for o in parsed.offers] == ["60", "70"]
    assert all(o.rides[-1].destination == "Sarajevo East Bus Station" for o in parsed.offers)
    assert parsed.offers[0].duration_min() is None  # local times only
    assert "rides to stops short of Sarajevo left out: Ustipraca" in parsed.notes


def test_12go_keeps_modes_not_asked_out():
    query = GroundQuery("Ljubljana", "Sarajevo", date(2026, 11, 14), modes=("train",))
    parsed = TwelveGo().parse([raw("12go/ljubljana-sarajevo-2026-11-14.json")], query, NOW)
    assert parsed.offers == [] and "also found by bus, not asked for" in parsed.notes


async def test_12go_does_not_guess_children():
    with pytest.raises(NotConfigured):
        await TwelveGo().fetch(GroundQuery("A", "B", date(2026, 11, 14), children=1), Context(None, None, lambda: NOW))


FLIX = "flixbus/ljubljana-vienna-2026-11-14.json"


def test_flixbus_prices_the_party_with_its_fee_and_names_partner_carriers():
    from travelops.sources.ground.flixbus import Source as FlixBus

    query = GroundQuery("Ljubljana", "Vienna", date(2026, 11, 14), adults=2, modes=("train", "bus"))
    parsed = FlixBus().parse([raw(FLIX)], query, NOW)
    assert len(parsed.offers) == 7
    direct = next(o for o in parsed.offers if len(o.rides) == 1 and o.rides[0].carrier == "FUDEKS d.o.o.")
    assert (str(direct.price.amount), direct.price.currency) == ("82.59", "EUR"), "81.60 plus the service fee"
    assert direct.duration_min() == 525 and direct.link.url.startswith("https://shop.global.flixbus.com/search?")
    change = next(o for o in parsed.offers if len(o.rides) == 2)
    assert change.rides[0].destination == change.rides[1].origin == "Budapest Népliget"
    assert not any("understood as" in n for n in parsed.notes), "the names were plain to FlixBus"
    assert any("service fee" in n for n in parsed.notes)


def test_flixbus_keeps_modes_not_asked_out_and_says_a_place_it_read_otherwise():
    from travelops.sources.ground.flixbus import Source as FlixBus

    trains = FlixBus().parse([raw(FLIX)], GroundQuery("Ljubljana", "Vienna", date(2026, 11, 14), modes=("train",)), NOW)
    assert trains.offers == [] and "also found by bus, not asked for" in trains.notes
    other = FlixBus().parse([raw(FLIX)], GroundQuery("Laibach", "Wien", date(2026, 11, 14)), NOW)
    assert "Laibach: understood as Ljubljana (SI)" in other.notes


async def test_flixbus_looks_up_both_places_then_searches_once_and_drops_traveller_text():
    from travelops.sources.ground.flixbus import Source as FlixBus

    calls = []
    answer = {
        "trips": [{"results": {"t": {"uid": "t", "status": "available", "messages": ["call us"], "legs": []}}}],
        "stations": {},
        "operators": {},
        "platform_fee_in_price_required": True,
    }

    class Net:
        async def request(self, source, method, url, **kw):
            calls.append((url.rsplit("/", 1)[-1], kw.get("queue"), kw.get("params")))
            if "autocomplete" in url:
                return Response(
                    200, json.dumps([{"id": kw["params"]["q"].lower(), "name": kw["params"]["q"]}]).encode()
                )
            return Response(200, json.dumps(answer).encode())

    query = GroundQuery("Ljubljana", "Vienna", date(2026, 11, 14), adults=2)
    (raw_answer,) = await FlixBus().fetch(query, Context(Net(), None, lambda: NOW))
    assert [(c[0], c[1]) for c in calls] == [("cities", "lookup"), ("cities", "lookup"), ("search", None)]
    sent = calls[-1][2]
    assert sent["from_city_id"] == "ljubljana" and sent["departure_date"] == "14.11.2026"
    assert json.loads(sent["products"]) == {"adult": 2}
    assert "messages" not in json.loads(raw_answer)["trips"][0]
    with pytest.raises(NotConfigured):
        await FlixBus().fetch(GroundQuery("A", "B", date(2026, 11, 14), children=1), Context(None, None, lambda: NOW))


def test_tutu_refusing_every_place_is_not_configured_not_empty():
    refusal = "tutu refused the query: railway cannot search origin='Милан, Италия': no railway_id"
    query = GroundQuery("Milan", "Valmora", date(2027, 6, 14), modes=("train",))
    with pytest.raises(NotConfigured, match="no railway_id"):
        Tutu().parse([json.dumps({"mode": "train", "refused": refusal}).encode()], query, NOW)



def _mcp_refusing(text: str):
    class Net:
        async def request(self, source, method, url, **kw):
            if kw["json"].get("method") == "tools/call":
                result = {"isError": True, "content": [{"type": "text", "text": text}]}
                return Response(200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": result}).encode(), {})
            answer = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26"}}
            return Response(200, json.dumps(answer).encode(), {"mcp-session-id": "s"})

    return Net()


async def test_12go_refusing_a_place_it_does_not_know_is_not_configured_not_empty():
    query = GroundQuery("Milan", "Valmora", date(2027, 6, 1))
    with pytest.raises(NotConfigured, match="Valmora"):
        await TwelveGo().fetch(query, Context(_mcp_refusing("Unknown place: Valmora"), None, lambda: NOW))


async def test_flixbus_not_knowing_a_place_is_not_configured_not_empty():
    from travelops.sources.ground.flixbus import Source as FlixBus

    class Net:
        async def request(self, source, method, url, **kw):
            known = kw["params"]["q"] == "Milan"
            return Response(200, json.dumps([{"id": "mi", "name": "Milan"}] if known else []).encode())

    query = GroundQuery("Milan", "Valmora", date(2027, 6, 1))
    with pytest.raises(NotConfigured, match="FlixBus does not know a place named Valmora"):
        await FlixBus().fetch(query, Context(Net(), None, lambda: NOW))
