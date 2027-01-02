import pytest

from travelops.memory import Results
from travelops.views import flights_view, stays_view


def fare(amount, seller="s", currency="EUR", converted=True):
    money = {"amount": str(amount), "currency": currency}
    return {
        "price": money,
        "converted": {"amount": str(amount), "currency": "EUR"} if converted else None,
        "seller": seller,
        "link": None,
        "seen_at": "2026-10-05T10:00:00+00:00",
    }


def seg(flight, origin, destination, departs):
    return {
        "carrier": flight[:2],
        "flight": flight,
        "origin": origin,
        "destination": destination,
        "departs": f"2026-10-22T{departs}:00+02:00",
        "arrives": f"2026-10-22T{departs}:00+02:00",
        "operating": flight[:2],
    }


def card(out, back, groups, stops=0, minutes=60):
    return {
        "outbound": out,
        "inbound": back,
        "stops": stops,
        "duration_min": minutes,
        "return_duration_min": minutes if back else None,
        "groups": [{"cabin": "economy", "checked_bag": bag, "fares": fares} for bag, fares in groups],
    }


def flights():
    return {
        "currency": "EUR",
        "cards": [
            card([seg("JP170", "LJU", "SPU", "07:10")], [seg("JP171", "SPU", "LJU", "07:30")], [(False, [fare(100)])]),
            card(
                [seg("JP172", "LJU", "SPU", "18:40")],
                [seg("JP173", "SPU", "LJU", "20:05")],
                [(False, [fare(120)]), (True, [fare(150), fare(170)])],
            ),
            card(
                [seg("4O100", "LJU", "ZAD", "12:00")],
                [seg("4O101", "ZAD", "LJU", "21:00")],
                [(None, [fare(130)])],
                minutes=45,
            ),
            card(
                [seg("TK1", "LJU", "IST", "06:00"), seg("TK2", "IST", "ZAD", "12:00")],
                [seg("TK3", "ZAD", "LJU", "09:00")],
                [(True, [fare(90)])],
                stops=1,
                minutes=400,
            ),
        ],
    }


def test_each_filter_says_what_it_hid():
    view = flights_view(flights(), max_stops=0, depart_after="12:00", return_after="20:00")
    assert [c["outbound"][0]["flight"] for c in view["cards"]] == ["JP172", "4O100"]
    assert view["filtered"] == {
        "hidden_cards": 2,
        "by": [
            {"filter": "max_stops", "value": 0, "hidden": 1},
            {"filter": "depart_after", "value": "12:00", "hidden": 1},
            {"filter": "return_after", "value": "20:00", "hidden": 0},
        ],
    }
    assert view["shown"]["of"] == 2 and view["shown"]["sorted_by"] == "price"


def test_a_journey_that_waits_for_days_is_hidden_with_a_count():
    view = flights_view(flights(), max_leg_hours=6)
    assert [c["outbound"][0]["flight"] for c in view["cards"]] == ["JP170", "JP172", "4O100"]
    assert view["filtered"]["by"] == [{"filter": "max_leg_hours", "value": 6, "hidden": 1}]


def test_airline_and_airport_filters():
    assert len(flights_view(flights(), airlines=["jp"])["cards"]) == 2
    assert len(flights_view(flights(), avoid_airlines="JP,TK")["cards"]) == 1
    only_tgd = flights_view(flights(), destination="ZAD")
    assert {c["outbound"][-1]["destination"] for c in only_tgd["cards"]} == {"ZAD"}


def test_a_bag_filter_keeps_the_fares_with_a_bag_and_counts_the_unknown_apart():
    view = flights_view(flights(), checked_bag=True)
    assert [c["groups"][0]["fares"][0]["price"]["amount"] for c in view["cards"]] == ["90", "150"]
    assert all(len(c["groups"]) == 1 for c in view["cards"])
    assert view["filtered"]["by"] == [{"filter": "checked_bag", "value": True, "hidden": 1, "hidden_unknown": 1}]


def test_a_price_ceiling_drops_dearer_fares_and_does_not_guess_other_currencies():
    data = flights()
    data["cards"].append(
        card(
            [seg("SU1", "LJU", "SPU", "10:00")],
            [seg("SU2", "SPU", "LJU", "11:00")],
            [(False, [fare(50, "ru", "RUB", False)])],
        )
    )
    view = flights_view(data, max_price=125)
    assert [c["groups"][0]["fares"][0]["price"]["amount"] for c in view["cards"]] == ["90", "100", "120"]
    assert len(view["cards"][2]["groups"]) == 1, "the dearer fare with a bag is gone, the card stays"
    assert view["filtered"]["by"] == [{"filter": "max_price", "value": 125, "hidden": 1, "hidden_unknown": 1}]


def test_other_orders_and_leg_options_follow_the_filters():
    quick = flights_view(flights(), sort="duration")
    assert quick["cards"][0]["outbound"][0]["flight"] == "4O100" and quick["shown"]["sorted_by"] == "duration"
    early = flights_view(flights(), sort="departure", limit=1)
    assert early["cards"][0]["outbound"][0]["flight"] == "TK1" and early["shown"] == {
        "cards": 1,
        "rest": 3,
        "of": 4,
        "offers_per_group_at_most": 5,
        "sorted_by": "departure",
    }
    evening = flights_view(flights(), return_after="20:00")
    assert [o["flights"] for o in evening["return_options"]] == [["JP173"], ["4O101"]]


def test_bad_filters_are_refused():
    for bad in ({"depart_after": "7"}, {"sort": "best"}, {"max_price": -1}, {"checked_bag": False}, {"airlines": []}):
        with pytest.raises(ValueError):
            flights_view(flights(), **bad)
    one_way = flights()
    for c in one_way["cards"]:
        c["inbound"] = []
    with pytest.raises(ValueError, match="no return"):
        flights_view(one_way, return_after="10:00")


def stays():
    def stay(name, kind, rating, total, source="booking", reviews=10):
        return {
            "stay": {
                "source": source,
                "source_id": name,
                "name": name,
                "kind": kind,
                "rating": rating,
                "reviews": reviews,
                "photos": [],
                "amenities": [],
            },
            "rates": [{"total": {"amount": str(total), "currency": "EUR"}, "converted": None}],
        }

    return {
        "currency": "EUR",
        "cards": [
            stay("dorm", "shared_room", 9.0, 16),
            stay("room", "other", 8.4, 29, reviews=300),
            stay("flat", "apartment", None, 35, source="airbnb"),
            stay("hotel", "hotel", 9.6, 80),
        ],
    }


def test_stay_filters_and_orders():
    private = stays_view(stays(), exclude_kinds=["shared_room"], min_rating=8.0, max_total=50)
    assert [c["stay"]["name"] for c in private["cards"]] == ["room"]
    assert private["filtered"] == {
        "hidden_cards": 3,
        "by": [
            {"filter": "min_rating", "value": 8.0, "hidden": 0, "hidden_unknown": 1},
            {"filter": "exclude_kinds", "value": ["shared_room"], "hidden": 1},
            {"filter": "max_total", "value": 50, "hidden": 1, "kept_without_stated_taxes": 1},
        ],
    }
    assert [c["stay"]["name"] for c in stays_view(stays(), sort="rating")["cards"]] == ["hotel", "dorm", "room", "flat"]
    assert stays_view(stays(), sort="reviews")["cards"][0]["stay"]["name"] == "room"
    trusted = stays_view(stays(), min_reviews=100, sort="rating")
    assert [c["stay"]["name"] for c in trusted["cards"]] == ["room"]
    assert trusted["filtered"]["by"] == [{"filter": "min_reviews", "value": 100, "hidden": 3}]
    assert [c["stay"]["name"] for c in stays_view(stays(), sources=["airbnb"])["cards"]] == ["flat"]
    with pytest.raises(ValueError, match="kinds"):
        stays_view(stays(), kinds=["castle"])
    named = stays()
    named["cards"][1]["stay"]["kind"] = "room"  # Booking names the room, the others the house
    for asked in ("hotel", "room"):
        rooms = stays_view(named, kinds=[asked])["cards"]
        assert [c["stay"]["name"] for c in rooms] == ["room", "hotel"], "a private room either way"
    data = stays()
    data["cards"][1]["stay"]["name"] = "Old Town Hostel"  # a private room, in a hostel
    homes = stays_view(data, no_hostels=True, exclude_kinds=["shared_room"])
    assert [c["stay"]["name"] for c in homes["cards"]] == ["flat", "hotel"]
    assert {"filter": "no_hostels", "value": True, "hidden": 1} in homes["filtered"]["by"]


def test_memory_keeps_the_whole_result_and_forgets_after_a_week():
    now = [1_000.0]
    memory = Results(None, clock=lambda: now[0])
    key = memory.key("flights", {"origins": ["LJU"]}, ["tutu", "aviasales"], "EUR")
    assert key == memory.key("flights", {"origins": ["LJU"]}, ["aviasales", "tutu"], "EUR")
    stored = memory.put("flights", key, {"cards": [1, 2, 3]})
    assert stored.id.startswith("f") and len(stored.id) == 8 and stored.fresh
    stored.result["cards"].clear()
    assert memory.get(stored.id.upper()).result == {"cards": [1, 2, 3]}, "a view cannot damage what is kept"
    other = memory.key("flights", {"origins": ["LJU"]}, ["tutu", "aviasales", "kiwi"], "EUR")
    assert memory.recent(other) is None and memory.recent(other, any_sources=True).id == stored.id
    now[0] += 31 * 60
    assert memory.recent(key) is None and memory.recent(key, None).id == stored.id
    now[0] += 8 * 86400
    memory.put("stays", "other", {})
    assert memory.get(stored.id) is None


def test_the_shortlist_shows_the_cheapest_way_into_every_airport():
    cards = [
        card(
            [seg(f"4O{i}", "LJU", "ZAD", "10:00")], [seg(f"4O9{i}", "ZAD", "LJU", "20:00")], [(False, [fare(100 + i)])]
        )
        for i in range(6)
    ] + [card([seg("JP1", "LJU", "SPU", "10:00")], [seg("JP2", "SPU", "LJU", "07:30")], [(False, [fare(180)])])]
    view = flights_view({"currency": "EUR", "cards": cards}, limit=3)
    assert [c["outbound"][-1]["destination"] for c in view["cards"]] == ["ZAD", "ZAD", "SPU"]
    assert view["shown"]["of"] == 7


def test_the_next_town_is_hidden_and_a_stay_of_unknown_place_is_kept():
    data = stays()
    data["cards"][0]["stay"]["center_km"] = 21.9  # filed under the city, in the next town
    data["cards"][1]["stay"]["center_km"] = 0.6
    view = stays_view(data, max_center_km=15)
    assert [c["stay"]["name"] for c in view["cards"]] == ["room", "flat", "hotel"]
    assert view["filtered"]["by"] == [{"filter": "max_center_km", "value": 15, "hidden": 1, "kept_without_distance": 2}]


def test_a_distance_to_another_towns_centre_is_measured_again():
    data = stays()
    data["center"] = {"name": "Maribor", "lat": 45.25167, "lon": 19.83694}
    vrdnik, near = data["cards"][0]["stay"], data["cards"][1]["stay"]
    vrdnik.update(lat=45.13294, lon=19.79046, center_km=0.32)  # trivago: "0.3 km to City center", of Vrdnik
    near.update(lat=45.2551, lon=19.8451, center_km=0.9)  # the source's own walk, close to the line: kept
    view = stays_view(data)
    by_name = {c["stay"]["name"]: c["stay"] for c in view["cards"]}
    assert 13 < by_name["dorm"]["center_km"] < 14 and by_name["dorm"]["center_km_measured"]
    assert by_name["room"]["center_km"] == 0.9 and "center_km_measured" not in by_name["room"]


def test_a_long_wait_between_flights_is_hidden_with_a_count():
    view = flights_view(flights(), max_connection_hours=4)
    assert "TK1" not in [c["outbound"][0]["flight"] for c in view["cards"]], "06:00 to 12:00 in Istanbul is six hours"
    assert view["filtered"]["by"] == [{"filter": "max_connection_hours", "value": 4, "hidden": 1}]


def test_a_fare_of_another_cabin_is_not_shown_as_this_one():
    data = flights()
    data["query"] = {"cabin": "economy"}
    data["cards"][0]["groups"].append({"cabin": "business", "checked_bag": True, "fares": [fare(90)]})
    data["cards"].append(card([seg("LH1", "LJU", "SPU", "10:00")], [seg("LH2", "SPU", "LJU", "20:00")], []))
    data["cards"][-1]["groups"] = [{"cabin": "business", "checked_bag": True, "fares": [fare(80)]}]
    view = flights_view(data)
    assert all(g["cabin"] != "business" for c in view["cards"] for g in c["groups"])
    assert view["filtered"]["by"][0] == {"filter": "cabin", "value": "economy", "hidden": 1}


def test_bedrooms_are_read_from_the_room_name():
    from travelops.core.stays import bedrooms_of

    assert [
        bedrooms_of(r)
        for r in (
            "Two-Bedroom Apartment",
            "Apartment in Lisbon, 2 bedrooms, 3 beds",
            "Studio",
            "1 bedroom",
            "Double Room",
            None,
        )
    ] == [2, 2, 0, 1, None, None]
    data = stays()
    for card, room in zip(
        data["cards"], ("Bunk Bed in Dormitory", "Two-Bedroom Apartment", "Apartment, 1 bedroom", None)
    ):
        card["rates"][0]["room"] = room
    view = stays_view(data, min_bedrooms=2)
    assert [c["stay"]["name"] for c in view["cards"]] == ["room"]
    assert view["filtered"]["by"] == [{"filter": "min_bedrooms", "value": 2, "hidden": 1, "hidden_unknown": 2}]


def test_cards_past_the_detailed_ones_come_as_short_rows():
    shown = stays_view(stays(), limit=1)
    assert shown["shown"]["cards"] == 1 and shown["shown"]["rest"] == len(shown["rest"]) >= 2
    row = shown["rest"][0]
    assert set(row) == {"name", "sources", "price", "rating", "reviews", "km", "kind"}
    assert row["price"][1] == "EUR"
    flight = flights_view(flights(), limit=1)["rest"][0]
    assert {"flights", "departs", "stops", "hours", "price"} <= set(flight)


def test_a_view_looser_than_what_the_sources_were_asked_says_so():
    result = stays()
    result["query"] = dict(result.get("query", {}), min_rating=8.5, max_total=None)
    assert "searched_with" in stays_view(result, min_rating=7.0)
    assert "searched_with" not in stays_view(stays(), min_rating=7.0)


def test_a_source_that_answered_for_another_place_is_named():
    result = stays()
    far = [dict(c, stay=dict(c["stay"], source="airbnb", center_km=8400.0 + n)) for n, c in enumerate(result["cards"])]
    result["cards"] = far
    shown = stays_view(result, max_center_km=15)
    assert shown["cards"] == [] and any(l.startswith("airbnb: all") for l in shown["report"]["limits"])


def priced(name, rates, source="booking"):
    return {
        "stay": {"source": source, "source_id": name, "name": name, "kind": "hotel", "rating": 9.0, "reviews": 50,
                 "photos": [], "amenities": []},
        "rates": [
            {"total": {"amount": str(total), "currency": "EUR"}, "converted": None, "source": source, "room": room,
             "price_basis": basis, **({"all_in": {"amount": str(total), "currency": "EUR"}} if basis ==
                                      "total_with_taxes" else {})}
            for total, room, basis in rates
        ],
    }


def test_room_names_are_searched_for_any_word_and_a_card_keeps_the_rooms_that_have_it():
    """Booking names a room "Double Room with Mountain View"; trivago names none."""
    data = {
        "currency": "EUR",
        "cards": [
            priced("Ridge Inn", [(60, "Double Room", "total_with_taxes"),
                                  (76, "Double Room with Mountain View", "total_with_taxes")]),
            priced("Summit", [(147, "Standard Twin with MOUNTAIN VIEW", "total_with_taxes")]),
            priced("Plain", [(40, "Twin Room", "total_with_taxes")]),
            priced("Unnamed", [(30, None, "not_stated")], source="trivago"),
            priced("Tower", [(90, "Deluxe King, High Floor", "total_with_taxes")]),
        ],
    }
    shown = stays_view(data, room_contains=["Mountain View", "high floor"])
    assert [c["stay"]["name"] for c in shown["cards"]] == ["Ridge Inn", "Tower", "Summit"], "cheapest matching room"
    assert [r["room"] for r in shown["cards"][0]["rates"]] == ["Double Room with Mountain View"]
    assert shown["filtered"]["by"] == [
        {"filter": "room_contains", "value": ["mountain view", "high floor"], "hidden": 1, "hidden_unknown": 1}
    ]
    with pytest.raises(ValueError, match="room_contains"):
        stays_view(data, room_contains=[" "])


def test_prices_on_different_bases_are_counted_and_one_basis_can_be_kept():
    def data():
        return {
            "currency": "EUR",
            "cards": [
                priced("Airbnb flat", [(70, "Flat", "before_taxes")], source="airbnb"),
                priced("Google hotel", [(75, None, "not_stated")], source="googlehotels"),
                priced("Booking hotel", [(80, "Double Room", "total_with_taxes")]),
            ],
        }

    shown = stays_view(data())
    assert {k: v for k, v in shown["price_basis"].items() if k != "note"} == {
        "total_with_taxes": 1, "before_taxes": 1, "not_stated": 1
    }
    assert "ranked together" in shown["price_basis"]["note"]
    all_in = stays_view(data(), price_basis=["total_with_taxes"])
    assert [c["stay"]["name"] for c in all_in["cards"]] == ["Booking hotel"] and "price_basis" not in all_in
    old = {"currency": "EUR", "cards": [priced("Kept before", [(50, None, None)])]}
    old["cards"][0]["rates"][0].pop("price_basis")
    assert stays_view(old, price_basis="not_stated")["cards"], "a result kept before rates said so"
    with pytest.raises(ValueError, match="price_basis"):
        stays_view(data(), price_basis=["with_breakfast"])


def test_value_sets_each_stay_against_the_median_of_stays_alike_in_the_same_search():
    def hotel(name, total, stars=4, rating=8.4, basis="not_stated"):
        return {
            "stay": {"source": "trivago", "source_id": name, "name": name, "kind": "hotel", "rating": rating,
                     "reviews": 500, "photos": [], "amenities": [], "stars": stars},
            "rates": [{"total": {"amount": str(total), "currency": "EUR"}, "converted": None, "price_basis": basis}],
        }

    result = {
        "currency": "EUR",
        "cards": [hotel("a", 130), hotel("b", 110), hotel("c", 60), hotel("d", 120), hotel("e", 100),
                  hotel("cheap 3-star", 50, stars=3), hotel("taxed", 70, basis="total_with_taxes")],
    }
    shown = stays_view(result, sort="value")
    names = [c["stay"]["name"] for c in shown["cards"]]
    assert names == ["c", "e", "b", "d", "a", "cheap 3-star", "taxed"], "set against peers first, the rest by price"
    first = shown["cards"][0]["value"]
    assert first == {
        "percent_below_peers": 45,
        "peer_median": {"amount": "110", "currency": "EUR"},
        "peers": 5,
        "alike": {"stars": 4, "rating_band": 8, "price_basis": "not_stated"},
    }
    assert shown["cards"][3]["value"]["percent_below_peers"] == -9, "dearer than its peers says so"
    assert "value" not in shown["cards"][5], "one 3-star stay has no peers to be set against"
    assert "value" not in shown["cards"][6], "a price with taxes is not set against prices without"
    assert "median" in shown["value_rule"] and "5" in shown["value_rule"]


def test_value_sets_no_hotel_without_a_star_class_against_others_and_gives_the_median_in_cents():
    def stay(name, total, kind="hotel", stars=None):
        return {
            "stay": {"source": "tripcom", "source_id": name, "name": name, "kind": kind, "rating": 9.1,
                     "reviews": 500, "photos": [], "amenities": [], "stars": stars},
            "rates": [{"total": {"amount": str(total), "currency": "EUR"}, "converted": None,
                       "price_basis": "total_with_taxes"}],
        }

    hostel_or_palace = [stay(f"hotel {i}", total) for i, total in enumerate([90, 300, 650, 1200, 2400])]
    flats = [stay(f"flat {i}", total, kind="apartment") for i, total in enumerate([100.1, 100.2, 100.3, 100.4])]
    flats.append(stay("flat 4", 100.205, kind="apartment"))
    shown = stays_view({"currency": "EUR", "cards": hostel_or_palace + flats}, sort="value")
    by_name = {c["stay"]["name"]: c for c in shown["cards"]}
    assert not any("value" in by_name[f"hotel {i}"] for i in range(5)), "a hotel's class unknown, no peers"
    assert by_name["flat 0"]["value"]["peer_median"] == {"amount": "100.21", "currency": "EUR"}
    assert by_name["flat 0"]["value"]["alike"]["kind"] == "apartment"
    assert "without a star class" in shown["value_rule"]


def test_every_source_has_its_funnel_from_what_was_read_to_what_is_left():
    data = stays()
    data["cards"][0]["listed_on"] = [{"source": "booking", "source_id": "dorm"}, {"source": "trivago", "source_id": "1"}]
    cover = {"read": 5, "counted": 9, "ceiling_eur": 100.0, "complete": False, "why": "pages", "reached_eur": 82.4,
             "applied": ["max_total"]}
    data["sources"] = [
        {"source": "booking", "status": "ok", "reason": "", "notes": [], "coverage": cover},
        {"source": "trivago", "status": "ok", "reason": "", "notes": [],
         "coverage": {"read": 1, "counted": None, "complete": True, "why": None}},
        {"source": "airbnb", "status": "ok", "reason": "", "notes": []},
        {"source": "tripcom", "status": "blocked", "reason": "the site asks", "notes": []},
    ]
    booking, trivago, airbnb, tripcom = stays_view(data, min_rating=8.5, max_total=50)["coverage"]
    assert (booking["read"], booking["site_counts"], booking["with_price"], booking["left"]) == (5, 9, 3, 1)
    assert booking["hidden_by"] == {"min_rating": {"hidden": 1, "unknown": 0}, "max_total": {"hidden": 1, "unknown": 0}}
    assert booking["site_filtered_by"] == ["max_total"] and booking["why"] == "one search may read no more pages"
    assert booking["everything_under_eur"] == 82 and "resume_search" in booking["goes_on"]
    assert trivago["everything_read"] and trivago["left"] == 1 and "why" not in trivago
    assert airbnb["hidden_by"] == {"min_rating": {"hidden": 0, "unknown": 1}} and "ceiling" in airbnb["why"]
    assert tripcom["status"] == "blocked" and tripcom["why"] == "the site asks" and tripcom["read"] == 0
