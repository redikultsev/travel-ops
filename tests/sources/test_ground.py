import asyncio
import json
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from travelops.core.ground import GroundQuery
from travelops.core.money import Rates
from travelops.net.client import Response
from travelops.search import GroundSearch
from travelops.serialize import ground_search_json
from travelops.sources.base import SPARE, Context, NotConfigured, SourceFault
from travelops.sources.ground import tutu, twelvego
from travelops.sources.ground.tutu import Source as Tutu
from travelops.sources.ground.twelvego import Source as TwelveGo

FIXTURES = Path(__file__).parents[1] / "fixtures"
NOW = datetime(2026, 10, 7, tzinfo=timezone.utc)
RATES = Rates("EUR", {}, "offline-test")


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


PORTVALE = "12go/portvale-eastbank-2027-06-05.json"  # invented places, carriers and prices in the live shape


def test_12go_makes_one_ride_of_a_departures_classes_and_prices_the_party():
    query = GroundQuery("Portvale", "Eastbank", date(2027, 6, 5), adults=2)
    parsed = TwelveGo().parse([raw(PORTVALE)], query, NOW)
    trains = [o for o in parsed.offers if o.rides[0].mode == "train"]
    morning, evening = trains
    assert (str(morning.price.amount), morning.price.currency, morning.price_from) == ("25.0", "EUR", True)
    assert {k: str(v.amount) for k, v in morning.classes.items()} == {
        "Standing": "12.5",
        "Second Class Seat": "12.5",
        "First Class Seat": "20.1",
    }
    ride = morning.rides[0]
    assert (ride.origin, ride.destination, ride.carrier) == ("Portvale North", "Eastbank Central", "Example Rail")
    assert ride.departs == datetime(2027, 6, 5, 8, 30) and morning.duration_min() == 155, "local times, a stated length"
    assert (morning.rating, morning.reviews) == (9.2, 130) and morning.link.kind == "results"
    # One seat is left in second class and two travel: the price is the class both can have.
    assert (
        str(evening.price.amount) == "42.8" and not evening.price_from and list(evening.classes) == ["First Class Seat"]
    )
    assert "1 departures without 2 free seats in one class left out" in parsed.notes
    assert "searched Portvale (XX) to Eastbank (XX)" in parsed.notes


def test_12go_keeps_every_stop_of_the_place_and_a_bus_with_its_ferry():
    query = GroundQuery("Portvale", "Eastbank", date(2027, 6, 5), adults=2, modes=("bus",))
    parsed = TwelveGo().parse([raw(PORTVALE)], query, NOW)
    buses = [o for o in parsed.offers if o.rides[0].mode == "bus"]
    # 12Go knows which stops are in the place: one whose name does not say it is not a stop short of it.
    assert [o.rides[0].destination for o in buses] == ["Eastbank Central", "Harbour Street 5"]
    assert buses[0].rating is None and buses[0].reviews is None
    (both,) = [o for o in parsed.offers if o not in buses]
    assert both.rides[0].mode == "bus+ferry" and both.rides[0].destination == "Eastbank Pier" and both.changes == 1
    assert "also found by avia, charter, train, not asked for" in parsed.notes
    card = next(c for c in ground_search_json(_searched(query, [both]), RATES)["cards"])
    assert card["modes"] == ["bus", "ferry"] and card["changes"] == 1 and card["duration_min"] == 390


def _searched(query, offers):
    return GroundSearch(query, "EUR", offers, [])


def _row(at: str, name: str = "bus") -> dict:
    row = json.loads(raw(PORTVALE))["departures"][6]
    return dict(row, trip_ref=f"{name}/{at}", departure=f"2027-06-05T{at}", arrival="2027-06-05T23:59", modes=[name])


class TwelveGoNet:
    """12Go's server with a day of `rows`, answering as many at once as `room`."""

    def __init__(self, rows, room, **extra):
        self.rows, self.room, self.extra, self.calls = rows, room, extra, []

    async def request(self, source, method, url, **kw):
        if kw["json"].get("method") != "tools/call":
            return Response(200, b'{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}')
        params = kw["json"]["params"]
        asked = params["arguments"]
        self.calls.append((params["name"], asked))
        fit = [
            row
            for row in self.rows
            if asked["vehicle"] in ("all", *row["modes"]) and row["departure"][11:16] >= asked.get("depart_after", "")
        ]
        answer = {
            "status": "ok" if fit else "empty",
            "reason_code": None if fit else "no_trips",
            "total_count": len(fit),
            "truncated": len(fit) > self.room,
            "modes_found": sorted({mode for row in fit for mode in row["modes"]}),
            "departures": fit[: self.room],
            "next_step": "text for a model",
            **self.extra,
        }
        return Response(200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"structuredContent": answer}}).encode())


async def _twelvego(net, query):
    source = TwelveGo()
    raws = await source.fetch(query, Context(net, None, lambda: NOW))
    assert len(net.calls) <= source.max_requests(query) - 2, "two of them are the handshake"
    return raws, source.parse(raws, query, NOW)


async def test_12go_answers_a_quiet_route_in_one_request():
    net = TwelveGoNet([_row("08:00"), _row("12:00")], 100)
    raws, parsed = await _twelvego(net, GroundQuery("Portvale", "Eastbank", date(2027, 6, 5), adults=2))
    ((tool, asked),) = net.calls
    assert tool == "search_trips" and "next_step" not in json.loads(raws[0])
    assert asked == {
        "from": "Portvale",
        "to": "Eastbank",
        "date": "2027-06-05",
        "seats": 2,
        "currency": "EUR",
        "lang": "en",
        "limit": 100,
        "vehicle": "all",
        "sort": "cheapest",
    }
    assert len(parsed.offers) == 2


async def test_12go_reads_the_day_of_each_mode_when_one_answer_does_not_hold_it():
    rows = [_row(f"{hour:02}:00", "avia") for hour in range(4)] + [_row(f"{hour:02}:30") for hour in range(6, 12)]
    net = TwelveGoNet(rows, 3)
    _, parsed = await _twelvego(net, GroundQuery("Portvale", "Eastbank", date(2027, 6, 5)))
    assert [(a["vehicle"], a.get("depart_after")) for _, a in net.calls] == [
        ("all", None),
        ("bus", None),
        ("bus", "08:30"),
        ("bus", "10:30"),
    ], "no train was found, so none is asked; each answer starts at the last minute of the one before"
    assert len(parsed.offers) == 6 and not any("truncated" in n for n in parsed.notes)


async def test_12go_says_which_part_of_a_day_it_did_not_read():
    rows = [_row(f"{minute // 60:02}:{minute % 60:02}") for minute in range(0, 600, 10)]
    _, parsed = await _twelvego(TwelveGoNet(rows, 3), GroundQuery("Portvale", "Eastbank", date(2027, 6, 5)))
    assert any(n.startswith("bus: results truncated: after 01:40") for n in parsed.notes)


async def test_12go_out_of_time_in_the_middle_of_a_day_hands_over_what_it_read():
    class Stuck(TwelveGoNet):
        async def request(self, source, method, url, **kw):
            if kw["json"].get("method") == "tools/call" and len(self.calls) == 2:
                await asyncio.sleep(60)
            return await super().request(source, method, url, **kw)

    query = GroundQuery("Portvale", "Eastbank", date(2027, 6, 5))
    rows = [_row(f"{hour:02}:30") for hour in range(6, 18)]
    source, started = TwelveGo(), time.monotonic()
    raws = await source.fetch(query, Context(Stuck(rows, 3), None, lambda: NOW, until=started + SPARE + 0.2))
    parsed = source.parse(raws, query, NOW)
    assert time.monotonic() - started < 2 and len(raws) == 2 and parsed.offers
    assert any(n.startswith("bus: results truncated: after 08:30") for n in parsed.notes)


async def test_12go_takes_the_country_apart_from_the_name(monkeypatch):
    class Found:
        country_code = "XX"

    async def locate(net, name):
        assert name == "Portvale, Exampleland"
        return [Found]

    monkeypatch.setattr(twelvego, "locate", locate)
    net = TwelveGoNet([_row("08:00")], 100)
    await _twelvego(net, GroundQuery("Portvale, Exampleland", "Eastbank", date(2027, 6, 5)))
    asked = net.calls[0][1]
    assert (asked["from"], asked["from_country"], asked["to"]) == ("Portvale", "XX", "Eastbank")
    assert "to_country" not in asked


async def test_12go_naming_other_places_for_one_it_does_not_know_is_not_configured():
    near = [{"id": "7p", "name": "Valmoor", "country_code": "XX", "kind": "city", "match": "none"}]
    net = TwelveGoNet([], 100, reason_code="ambiguous_location", ambiguous_role="destination", candidates=near)
    with pytest.raises(NotConfigured, match=r"'Valmora'.*7p is Valmoor \(XX, city\)"):
        await _twelvego(net, GroundQuery("Portvale", "Valmora", date(2027, 6, 5)))


async def test_12go_tells_our_question_from_its_own_trouble():
    def refusing(reason):
        said = {"status": "error", "reason_code": reason, "message": "no"}
        result = {"isError": True, "structuredContent": said, "content": [{"type": "text", "text": json.dumps(said)}]}

        class Net:
            async def request(self, *args, **kw):
                return Response(200, json.dumps({"jsonrpc": "2.0", "id": 2, "result": result}).encode())

        return Context(Net(), None, lambda: NOW)

    query = GroundQuery("Portvale", "Eastbank", date(2026, 1, 1))
    with pytest.raises(NotConfigured, match="12go refused the query: no$"):
        await TwelveGo().fetch(query, refusing("date_in_past"))
    with pytest.raises(SourceFault):
        await TwelveGo().fetch(query, refusing("search_unavailable"))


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
