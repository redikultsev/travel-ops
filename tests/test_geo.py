import pytest

from travelops.geo import airports_near, distance_km, parse_places

FEED = {
    "results": [
        {
            "name": "Sibenik",
            "country": "Croatia",
            "country_code": "HR",
            "admin1": "Sibenik",
            "latitude": 43.735,
            "longitude": 15.895,
        },
        {
            "name": "Sibenik",
            "country": "Bosnia and Herzegovina",
            "country_code": "BA",
            "latitude": 44.613,
            "longitude": 17.367,
        },
    ]
}


def test_places_keep_the_geocoder_order_and_a_country_narrows_them():
    places = parse_places(FEED)
    assert [p.country_code for p in places] == ["HR", "BA"] and places[0].label() == "Sibenik, Croatia"
    assert [p.country_code for p in parse_places(FEED, "ba")] == ["BA"]
    assert [p.country_code for p in parse_places(FEED, "Croatia")] == ["HR"]
    assert parse_places({}) == []


def test_a_town_without_an_airport_gets_the_ones_that_serve_it():
    near = airports_near(43.735, 15.895, radius_km=100)
    assert [a["iata"] for a in near] == ["SPU", "ZAD", "BWK"]
    assert near[0]["km_straight"] < 45 and near[2]["country_code"] == "HR"
    assert airports_near(43.735, 15.895, radius_km=100, limit=1) == near[:1]


def test_distance():
    assert round(distance_km(46.22, 14.46, 43.54, 16.30)) in range(315, 345)  # roughly LJU to SPU


async def test_the_drive_from_each_airport_comes_from_one_routing_request_and_failure_costs_only_it():
    import json as jsonlib

    from travelops.geo import airports_near, with_roads
    from travelops.net.client import Response

    class Net:
        calls = []

        def __init__(self, answer):
            self.answer = answer

        async def request(self, source, method, url, **kw):
            self.calls.append((source, url, kw))
            if isinstance(self.answer, Exception):
                raise self.answer
            return Response(200, jsonlib.dumps(self.answer).encode())

    near = airports_near(43.73467, 15.89525)
    table = {"code": "Ok", "distances": [[6600.0], [75000.0], [None]], "durations": [[540.0], [5700.0], [None]]}
    airports, credit = await with_roads(Net(table), 43.73467, 15.89525, [dict(a) for a in near])
    source, url, kw = Net.calls[-1]
    assert source == "routing" and url.startswith(
        "https://routing.openstreetmap.de/routed-car/table/v1/driving/15.89525,43.73467;"
    )
    assert kw["params"]["destinations"] == "0" and kw["cache_ttl"] > 0 and "travel-ops" in kw["headers"]["user-agent"]
    assert [(a["iata"], a.get("km_road"), a.get("minutes_road")) for a in airports] == [
        ("SPU", 7, 9),
        ("ZAD", 75, 95),
        ("BWK", None, None),
    ], "a route the service could not find stays without a drive"
    assert "OpenStreetMap" in credit
    kept, note = await with_roads(Net(TimeoutError("slow")), 43.73467, 15.89525, [dict(a) for a in near])
    assert all("km_road" not in a for a in kept) and "unavailable" in note and kept[0]["km_straight"] == 39


def test_a_country_is_found_as_people_write_it():
    from travelops.geo import Place, in_country

    turkey = Place("Istanbul", "Republic of Türkiye", "TR", None, 41.0, 29.0)
    assert all(in_country(turkey, c) for c in ("Turkey", "TR", "tr", "Türkiye", "Turkiye", "Republic of Türkiye"))
    assert not in_country(turkey, "Tur"), "a fragment is not a country"
    bosnia = Place("Sibenik", "Bosnia and Herzegovina", "BA", None, 44.6, 17.4)
    assert in_country(bosnia, "Bosnia") and not in_country(bosnia, "Croatia")


def test_a_place_is_labelled_the_way_a_search_box_reads_it():
    from travelops.geo import Place

    assert Place("Istanbul", "Republic of Türkiye", "TR", None, 41.0, 29.0).label() == "Istanbul, Türkiye"
    assert Place("Sibenik", "Croatia", "HR", None, 42.4, 18.8).label() == "Sibenik, Croatia"


def test_only_airports_with_scheduled_flights_serve_a_place():
    from travelops.geo import airports_near

    istanbul = [a["iata"] for a in airports_near(41.01, 28.98, 100)]
    assert istanbul[:2] == ["SAW", "IST"] and "ISL" not in istanbul, "Atatürk is closed to passengers"
    tokyo = [a["iata"] for a in airports_near(35.68, 139.76, 100)]
    assert tokyo[:2] == ["HND", "NRT"] and not {"NJA", "OKO"} & set(tokyo), "air bases sell no tickets"


FIXTURES = __import__("pathlib").Path(__file__).parent / "fixtures"
# Live answers of 2026-10-10, and a landmark of each historic centre to measure from.
LANDMARKS = {
    "sarajevo": ("Bosnia and Herzegovina", (43.8597, 18.4313)),  # Baščaršija
    "ljubljana": ("Slovenia", (46.0563, 14.5102)),  # Preseren Square
    "istanbul": ("Türkiye", (41.0055, 28.9768)),  # Sultanahmet
    "maribor": ("Slovenia", (46.5551, 15.6551)),  # Glavni trg
}


def fixture(source, city) -> bytes:
    return (FIXTURES / source / f"{city}.json").read_bytes()


def located(city):
    import json as jsonlib

    return parse_places(jsonlib.loads(fixture("geocoder", city)), LANDMARKS[city][0])[0]


class Answers:
    """A network that answers each source with its body, its status, or an exception, and remembers the calls."""

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    async def request(self, source, method, url, **kw):
        from travelops.net.client import Response

        self.calls.append((source, url, kw))
        answer = self.answers[source]
        if isinstance(answer, Exception):
            raise answer
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        return Response(status, body)


def test_the_geocoder_id_is_kept_but_not_shown():
    from travelops.geo import place_json

    place = located("sarajevo")
    assert place.geonames_id == 3191281 and (place.lat, place.lon) == (43.84864, 18.35644)
    assert "geonames_id" not in place_json(place)


async def test_the_centre_is_openstreetmaps_place_node_of_the_towns_wikidata_item():
    from travelops.geo import centre

    for city, (_, landmark) in LANDMARKS.items():
        place = located(city)
        net = Answers(wikidata=fixture("wikidata", city), nominatim=fixture("nominatim", city))
        found = await centre(net, place)
        assert found["from"] == "openstreetmap" and "OpenStreetMap contributors" in found["credit"], city
        assert distance_km(*landmark, found["lat"], found["lon"]) < 1.6, city
        assert [source for source, _, _ in net.calls] == ["wikidata", "nominatim"]
        (_, _, asked), (_, _, searched) = net.calls
        assert asked["params"]["gsrsearch"] == f"haswbstatement:P1566={place.geonames_id}"
        assert searched["params"]["countrycodes"] == place.country_code.lower() and searched["params"]["extratags"]
        assert all(kw["cache_ttl"] >= 86400 and "travel-ops" in kw["headers"]["user-agent"] for _, _, kw in net.calls)
    sarajevo = await centre(
        Answers(wikidata=fixture("wikidata", "sarajevo"), nominatim=fixture("nominatim", "sarajevo")),
        located("sarajevo"),
    )
    assert (
        distance_km(*LANDMARKS["sarajevo"][1], 43.84864, 18.35644)
        > 6
        > 1.6
        > distance_km(*LANDMARKS["sarajevo"][1], sarajevo["lat"], sarajevo["lon"])
    ), "the geocoder's point was 6 km out"


def test_a_boundary_stands_for_the_town_only_through_its_linked_place_node():
    import json as jsonlib

    from travelops.geo import parse_place_node

    ljubljana = jsonlib.loads(fixture("nominatim", "ljubljana"))
    assert ljubljana[0]["category"] == "boundary" and "linked_place" not in ljubljana[0]["extratags"]
    assert parse_place_node(ljubljana, "Q437", located("ljubljana")) == (
        46.0578131,
        14.5068974,
    ), "the node, not the area"
    assert parse_place_node(ljubljana[:1], "Q437", located("ljubljana")) is None
    maribor = jsonlib.loads(fixture("nominatim", "maribor"))
    assert parse_place_node(maribor, "Q1011", located("maribor")) == (46.5551338, 15.6551756)
    assert parse_place_node(maribor, "Q437", located("maribor")) is None, "another item's node is not this town's"


async def test_each_step_that_fails_leaves_the_one_before():
    import json as jsonlib

    from travelops.geo import Place, centre

    place = located("sarajevo")
    geonames = {"name": "Sarajevo, Bosnia and Herzegovina", "lat": 43.84864, "lon": 18.35644, "from": "geonames"}
    item = fixture("wikidata", "sarajevo")
    page = jsonlib.loads(item)["query"]["pages"][0]

    def pages(*found):
        return jsonlib.dumps({"query": {"pages": list(found)}}).encode()

    wikidata = {**geonames, "lat": 43.85638889, "lon": 18.41305556, "from": "wikidata"}
    for nominatim in (TimeoutError("slow"), (502, b"Bad Gateway"), b"[]", fixture("nominatim", "ljubljana")):
        assert await centre(Answers(wikidata=item, nominatim=nominatim), place) == wikidata
    far = dict(page, coordinates=[dict(page["coordinates"][0], lat=46.04, lon=14.51)])  # Ljubljana's point
    assert (await centre(Answers(wikidata=pages(far), nominatim=b"[]"), place)) == geonames
    assert (await centre(Answers(wikidata=pages(far), nominatim=fixture("nominatim", "sarajevo")), place))[
        "from"
    ] == "openstreetmap", "an item placed elsewhere still names the town's node"
    for wikidata_answer in (
        pages(page, dict(page, title="Q1")),
        b'{"batchcomplete": true}',
        b'{"error": {"code": "maxlag"}}',
        (502, b"<html>Bad Gateway</html>"),
        TimeoutError("slow"),
    ):
        net = Answers(wikidata=wikidata_answer, nominatim=fixture("nominatim", "sarajevo"))
        assert await centre(net, place) == geonames and [c[0] for c in net.calls] == ["wikidata"]
    no_id = Place("Sibenik", "Croatia", "HR", None, 43.735, 15.895)
    net = Answers()
    assert (await centre(net, no_id))["from"] == "geonames" and net.calls == []


async def test_an_answer_not_worth_reusing_is_asked_again(tmp_path):
    from travelops.net.client import Net, Response
    from travelops.net.limiter import Limiter, Rule

    sent = []

    class Counting(Net):
        async def _send(self, method, url, **kw):
            sent.append(url)
            return Response(200, b'{"error": {"code": "maxlag"}}' if len(sent) == 1 else b'{"ok": 1}')

    async def no_wait(seconds):
        return None

    net = Counting(tmp_path, limiter=Limiter(None, default=Rule(interval=0, jitter=0), sleep=no_wait))
    ask = dict(cache_ttl=3600, reuse_if=lambda r: b'"error"' not in r.body)
    assert b"maxlag" in (await net.request("wikidata", "GET", "https://example.test/w", **ask)).body
    assert (await net.request("wikidata", "GET", "https://example.test/w", **ask)).json() == {"ok": 1}
    assert (await net.request("wikidata", "GET", "https://example.test/w", **ask)).json() == {"ok": 1}
    assert len(sent) == 2, "the good answer is served from the cache"


# Hand-written answers in the shape of the geocoder's, Nominatim's and Wikidata's, about invented places in an
# invented country (Norland, XN): the city of Portvale with its district Eastbank and ten villages of that name,
# Greypeak City under the mountain Greypeak Scenic Area, a village Threepeaks far from Mount Threepeaks, Mirror Lake
# in Lakeford, Stonewood National Forest Park. `nothing` is the geocoder's answer for a name it does not know.
HARBOUR_TOWER = (31.2397, 176.4998)


async def test_ten_villages_called_eastbank_are_a_guess_and_the_district_of_portvale_is_named():
    import json as jsonlib

    from travelops.geo import find, is_clear

    villages = parse_places(jsonlib.loads(fixture("geocoder", "eastbank")))
    assert len(villages) == 10 and villages[0].region == "Ardmoor" and villages[0].kind == "village"
    assert not is_clear(villages, "Eastbank"), "the first of ten unpeopled namesakes won only by coming first"
    net = Answers(geocoder=fixture("geocoder", "eastbank"), nominatim=fixture("nominatim", "eastbank"))
    found = await find(net, "Eastbank")
    center = found.center
    assert found.place.name == "Eastbank District" and center["kind"] == "district"
    assert center["from"] == "openstreetmap" and "OpenStreetMap contributors" in center["credit"]
    assert distance_km(*HARBOUR_TOWER, center["lat"], center["lon"]) < 3
    assert "Eastbank is ambiguous" in center["ambiguous"] and "Ardmoor" in center["ambiguous"]
    assert '"Eastbank, Portvale"' in center["ambiguous"]
    ardmoor = next(c for c in center["other_candidates"] if c["within"] == "Ardmoor, Norland")
    assert 450 < ardmoor["km"] < 500 and ardmoor["kind"] == "village" and ardmoor["from"] == "geonames"
    assert all(c["kind"] != "station" for c in center["other_candidates"]), "a station is the district itself"
    assert [source for source, _, _ in net.calls] == ["geocoder", "nominatim"], "no Wikidata for an OSM point"
    asked = net.calls[1][2]["params"]
    assert asked["q"] == "Eastbank" and asked["countrycodes"] == "xn"
    assert "travel-ops" in net.calls[1][2]["headers"]["user-agent"] and net.calls[1][2]["cache_ttl"] >= 86400


async def test_a_district_with_its_city_is_found_without_a_guess():
    from travelops.geo import find

    net = Answers(geocoder=fixture("geocoder", "eastbank"), nominatim=fixture("nominatim", "eastbank-portvale"))
    found = await find(net, "Eastbank, Portvale")
    assert found.place.name == "Eastbank District" and found.place.region == "Portvale"
    assert "ambiguous" not in found.center and "other_candidates" not in found.center
    assert distance_km(*HARBOUR_TOWER, found.center["lat"], found.center["lon"]) < 3
    asked = net.calls[1][2]["params"]
    assert asked["q"] == "Eastbank, Portvale" and "countrycodes" not in asked, "the city stays in the words"
    import json as jsonlib

    villages = jsonlib.loads(fixture("geocoder", "eastbank"))
    assert [p.area for p in parse_places(villages, "Kestrel")] == ["Kestrel County"], "a city narrows them as a country"
    assert len(parse_places(villages, "Fallowmark")) == 6 and parse_places(villages, "Portvale") == []


async def test_parks_and_mountains_get_a_point_and_say_what_they_are():
    from travelops.geo import find

    for asked, kind, near in (
        ("Greypeak Scenic Area", "park", (30.1366, 173.1662)),  # its highest peak
        ("Mount Threepeaks", "mountain", (28.9151, 173.0624)),  # the summit
        ("Stonewood National Forest Park", "park", (29.3255, 165.4366)),  # the park's main gate
    ):
        named = asked.lower().replace(" ", "-")
        net = Answers(geocoder=fixture("geocoder", "nothing"), nominatim=fixture("nominatim", named))
        center = (await find(net, asked)).center
        assert center["kind"] == kind and center["from"] == "openstreetmap", asked
        assert distance_km(*near, center["lat"], center["lon"]) < 5, asked
        assert "ambiguous" not in center and "other_candidates" not in center, "the park holds its peak: one place"
    lost = Answers(geocoder=TimeoutError("slow"), nominatim=(502, b"Bad Gateway"))
    assert await find(lost, "Mount Threepeaks") is None


async def test_a_village_named_like_a_famous_mountain_gives_way_to_it():
    from travelops.geo import find

    net = Answers(geocoder=fixture("geocoder", "threepeaks"), nominatim=fixture("nominatim", "threepeaks"))
    center = (await find(net, "Threepeaks")).center
    assert center["kind"] == "mountain" and center["within"].endswith("Riverholt, Norland")
    assert "Thornvale" in center["ambiguous"], "the village of that name, 1800 km north, is named"
    assert [c["within"] for c in center["other_candidates"]] == ["Thornvale, Norland"], "two villages 4 km apart: one"


async def test_a_city_named_like_its_mountain_stays_the_city_and_names_the_mountain():
    from travelops.geo import find

    net = Answers(
        geocoder=fixture("geocoder", "greypeak"),
        nominatim=fixture("nominatim", "greypeak"),
        wikidata=fixture("wikidata", "greypeak"),
    )
    found = await find(net, "Greypeak")
    center = found.center
    assert found.place.name == "Greypeak City" and center["kind"] == "city" and center["from"] == "geonames"
    assert "ambiguous" not in center, "the city of 412 000 is what the sites search"
    (mountain,) = center["other_candidates"]
    assert mountain["name"] == "Greypeak Scenic Area" and mountain["kind"] == "park" and 40 < mountain["km"] < 55
    assert [source for source, _, _ in net.calls] == ["geocoder", "nominatim", "wikidata"]


def test_of_two_items_with_one_geonames_id_the_one_at_the_place_answers():
    import json as jsonlib

    from travelops.geo import parse_item

    portvale = parse_places(jsonlib.loads(fixture("geocoder", "portvale")))[0]
    item = parse_item(jsonlib.loads(fixture("wikidata", "portvale")), portvale)
    assert item == ("Q900000101", (31.2325, 176.46916667))
    greypeak = parse_places(jsonlib.loads(fixture("geocoder", "greypeak")))[0]
    assert parse_item(jsonlib.loads(fixture("wikidata", "greypeak")), greypeak) is None, "two items at the place"


async def test_a_town_the_geocoder_is_sure_of_keeps_its_centre():
    from travelops.geo import find

    net = Answers(
        geocoder=fixture("geocoder", "sarajevo"),
        nominatim=fixture("nominatim", "sarajevo"),
        wikidata=fixture("wikidata", "sarajevo"),
    )
    center = (await find(net, "Sarajevo")).center
    assert center["from"] == "openstreetmap" and center["kind"] == "city" and "other_candidates" not in center
    assert distance_km(*LANDMARKS["sarajevo"][1], center["lat"], center["lon"]) < 1.6
    assert net.calls[1][2]["params"]["countrycodes"] == "ba"


def stays_at(points, source="tripcom"):
    cards = [
        {
            "stay": {
                "source": source,
                "source_id": str(i),
                "name": f"Stay {i}",
                "kind": "hotel",
                "lat": lat,
                "lon": lon,
                "rating": 9.0,
                "reviews": 50,
                "photos": [],
                "amenities": [],
                "center_km": 0.4,
            },
            "rates": [],
        }
        for i, (lat, lon) in enumerate(points)
    ]
    return {"cards": cards, "currency": "EUR", "sources": [], "query": {}}


async def test_stays_are_measured_from_a_landmark_when_asked():
    from travelops.geo import find
    from travelops.views import stays_view

    net = Answers(geocoder=fixture("geocoder", "nothing"), nominatim=fixture("nominatim", "mirror-lake-lakeford"))
    lake = (await find(net, "Mirror Lake, Lakeford")).center
    assert lake["kind"] == "water" and lake["asked"] == "Mirror Lake, Lakeford"
    lakeford = {"name": "Lakeford, Norland", "lat": 30.2489634, "lon": 175.2052342, "from": "openstreetmap"}
    by_the_lake, across_town = (30.2590, 175.1520), (30.2930, 175.2130)
    result = dict(stays_at([by_the_lake, across_town, (None, None)]), center=lakeford)
    result["cards"][2]["stay"]["lat"] = result["cards"][2]["stay"]["lon"] = None
    view = stays_view(result, near=lake, sort="center")
    assert view["center"]["name"] == "Mirror Lake, Norland" and view["town_center"] == lakeford
    assert 5 < view["center"]["km_from_town"] < 7
    kms = [c["stay"]["center_km"] for c in view["cards"]]
    assert kms[0] < 2 < 6 < kms[1] and kms[2] is None, "a source's own distance is to the town, not to the lake"
    assert view["cards"][0]["stay"]["center_km_measured"] == "straight line from Mirror Lake, Norland"
    elsewhere = stays_view(dict(stays_at([by_the_lake]), center=lakeford), near=dict(lake, lat=30.13, lon=173.17))
    assert any("check that `near`" in line for line in elsewhere["report"]["limits"]), "a lake 200 km away is said"


async def test_the_mountain_of_a_city_is_offered_with_how_many_stays_lie_nearer_to_it():
    import json as jsonlib

    from travelops.geo import find
    from travelops.views import stays_view

    net = Answers(
        geocoder=fixture("geocoder", "greypeak"),
        nominatim=fixture("nominatim", "greypeak"),
        wikidata=fixture("wikidata", "greypeak"),
    )
    city = (await find(net, "Greypeak")).center
    # 115 stays where Trip.com places them for "Greypeak Scenic Area": some in the city, most up the mountain.
    points = jsonlib.loads((FIXTURES / "tripcom" / "greypeak-scenic-area-points.json").read_text())
    view = stays_view(dict(stays_at(points), center=city), max_center_km=15, limit=200)
    assert view["filtered"]["by"][-1]["hidden"] > 60, "measured from the city, the mountain's stays fall off the bar"
    (note,) = [line for line in view["report"]["limits"] if "also names" in line]
    assert "Greypeak Scenic Area (park" in note and "of 115 placed stays are nearer to it" in note
    assert 'near="Greypeak Scenic Area, Greypeak City"' in note
    in_town = {c["stay"]["source_id"] for c in view["cards"]}
    scenic = await find(
        Answers(geocoder=fixture("geocoder", "nothing"), nominatim=fixture("nominatim", "greypeak-scenic-area")),
        "Greypeak Scenic Area",
    )
    there = stays_view(dict(stays_at(points), center=city), max_center_km=15, near=scenic.center, limit=200)
    up_the_mountain = {c["stay"]["source_id"] for c in there["cards"]}
    assert len(up_the_mountain) > 40 and not in_town & up_the_mountain


async def test_near_is_found_once_for_a_search_and_again_for_a_view(tmp_path):
    from travelops import mcp as api
    from travelops.app import build
    from tests.fakes import fake_searches

    app = build(tmp_path, None)
    try:
        net = Answers(geocoder=fixture("geocoder", "nothing"), nominatim=fixture("nominatim", "mirror-lake-lakeford"))
        app.net.request = net.request
        tools = api.Tools(app, fake_searches(app))
        found = await tools.search_stays("Lakeford", "2027-03-13", "2027-03-15", near="Mirror Lake, Lakeford")
        assert found["center"]["name"] == "Mirror Lake, Norland" and found["center"]["kind"] == "water"
        assert [source for source, _, _ in net.calls] == ["geocoder", "nominatim"], "no travel site is asked"
        again = await tools.refine_stays(found["search_id"])
        assert again.get("center") is None, "a view measures from `near` only when asked, as every filter"
        assert (await tools.refine_stays(found["search_id"], near="Mirror Lake, Lakeford"))["center"]["kind"] == "water"
        app.net.request = Answers(geocoder=fixture("geocoder", "nothing"), nominatim=b"[]").request
        with pytest.raises(Exception, match="near: 'Nowhere Lake' was not found"):
            await tools.refine_stays(found["search_id"], near="Nowhere Lake")
    finally:
        await app.close()
