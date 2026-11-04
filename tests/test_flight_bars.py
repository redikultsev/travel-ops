"""The criteria a traveller sets on flights beyond price: when to be in the air, where to change planes, how many
tickets, what bags. Each is a view filter and, where it is a standing rule, a profile bar."""

import inspect

import pytest

from travelops.kinds import FLIGHTS
from travelops.mcp import Tools
from travelops.profile import load_profile
from travelops.views import flights_view
from travelops.watch import checked_arguments


def fare(amount, tickets=None, checked=None, carry_on=None, kg=None):
    return {
        "price": {"amount": str(amount), "currency": "EUR"},
        "converted": {"amount": str(amount), "currency": "EUR"},
        "seller": "s",
        "link": None,
        "seen_at": "2026-10-05T10:00:00+00:00",
        "baggage": {"checked": checked, "checked_kg": kg, "carry_on": carry_on},
        "tickets": tickets,
    }


def seg(flight, origin, destination, departs, arrives, offset="+02:00"):
    """`departs` and `arrives` as "2026-10-23 18:30": local times at each airport."""
    return {
        "carrier": flight[:2],
        "flight": flight,
        "origin": origin,
        "destination": destination,
        "departs": departs.replace(" ", "T") + f":00{offset}",
        "arrives": arrives.replace(" ", "T") + f":00{offset}",
        "operating": flight[:2],
    }


def card(out, back=(), fares=None, bag=False, changes=(), minutes=None):
    out, back = list(out), list(back)
    stops = max(len(out) - 1, len(back) - 1 if back else 0)
    return {
        "outbound": out,
        "inbound": back,
        "stops": stops,
        "airport_changes": [list(c) for c in changes],
        "duration_min": minutes or 60 * len(out),
        "return_duration_min": 60 * len(back) if back else None,
        "groups": [{"cabin": "economy", "checked_bag": bag, "fares": fares or [fare(100)]}],
    }


def result(*cards):
    return {"currency": "EUR", "cards": list(cards)}


def first_flights(view):
    return [c["outbound"][0]["flight"] for c in view["cards"]]


def entry(view, name):
    return next(e for e in view["filtered"]["by"] if e["filter"] == name)


def test_arrival_times_count_a_landing_the_next_day_as_later():
    found = result(
        card([seg("AA1", "AMS", "IST", "2026-10-23 10:00", "2026-10-23 12:30")], fares=[fare(100)]),
        card([seg("BB1", "AMS", "IST", "2026-10-23 19:00", "2026-10-23 21:30")], fares=[fare(110)]),
        card([seg("CC1", "AMS", "IST", "2026-10-23 22:30", "2026-10-24 01:00")], fares=[fare(120)]),
    )
    assert first_flights(flights_view(result(*found["cards"]), arrive_before="22:00")) == ["AA1", "BB1"]
    view = flights_view(found, arrive_after="13:00")
    assert first_flights(view) == ["BB1", "CC1"] and entry(view, "arrive_after")["hidden"] == 1
    with pytest.raises(ValueError, match="no return flights"):
        flights_view(
            result(card([seg("AA1", "AMS", "IST", "2026-10-23 10:00", "2026-10-23 12:30")])),
            return_arrive_before="22:00",
        )


def test_return_arrivals_are_filtered_apart_from_the_way_out():
    out = [seg("AA1", "AMS", "IST", "2026-10-23 10:00", "2026-10-23 12:30")]
    found = result(
        card(out, [seg("AA2", "IST", "AMS", "2026-10-25 20:00", "2026-10-25 21:00")], fares=[fare(100)]),
        card(out, [seg("AA4", "IST", "AMS", "2026-10-25 22:30", "2026-10-25 23:30")], fares=[fare(90)]),
    )
    view = flights_view(found, return_arrive_before="22:00")
    assert [c["inbound"][0]["flight"] for c in view["cards"]] == ["AA2"]


def test_no_night_drops_any_flight_that_leaves_or_lands_before_six():
    found = result(
        card([seg("AA1", "AMS", "IST", "2026-10-23 00:55", "2026-10-23 03:40")], fares=[fare(80)]),
        card(
            [
                seg("BB1", "AMS", "IST", "2026-10-23 20:00", "2026-10-23 22:00"),
                seg("BB2", "IST", "SPU", "2026-10-24 05:30", "2026-10-24 07:00"),
            ],
            fares=[fare(90)],
        ),
        card([seg("CC1", "AMS", "IST", "2026-10-23 06:00", "2026-10-23 08:00")], fares=[fare(100)]),
    )
    view = flights_view(found, no_night=True)
    assert first_flights(view) == ["CC1"] and entry(view, "no_night")["hidden"] == 2
    assert "filtered" not in flights_view(result(*view["cards"]), no_night=False), "false is off, not a filter"


def test_working_days_set_the_earliest_departure_and_the_latest_landing():
    # 2026-10-23 is a Friday, 10-24 Saturday, 10-25 Sunday, 10-26 Monday.
    found = result(
        card([seg("FR1", "AMS", "IST", "2026-10-23 12:00", "2026-10-23 14:00")], fares=[fare(80)]),
        card([seg("FR2", "AMS", "IST", "2026-10-23 19:00", "2026-10-23 21:00")], fares=[fare(90)]),
        card([seg("SA1", "AMS", "IST", "2026-10-24 09:00", "2026-10-24 11:00")], fares=[fare(95)]),
        card([seg("SU1", "AMS", "IST", "2026-10-25 21:00", "2026-10-25 23:00")], fares=[fare(70)]),
        card([seg("SU2", "AMS", "IST", "2026-10-25 23:30", "2026-10-26 01:30")], fares=[fare(60)]),
        card([seg("SU3", "AMS", "IST", "2026-10-25 19:00", "2026-10-25 21:30")], fares=[fare(100)]),
    )
    view = flights_view(result(*[dict(c) for c in found["cards"]]), workday_depart_after="18:00")
    assert first_flights(view) == ["SU2", "SU1", "FR2", "SA1", "SU3"], "a Friday noon flight leaves during work"
    view = flights_view(found, arrive_before_workday="22:00")
    assert first_flights(view) == ["FR1", "FR2", "SA1", "SU3"], "Sunday 23:00 and Monday 01:30 are too late"
    assert entry(view, "arrive_before_workday") == {"filter": "arrive_before_workday", "value": "22:00", "hidden": 2}


def test_not_in_the_air_at_new_year():
    found = result(
        card([seg("NY1", "AMS", "IST", "2030-12-31 22:30", "2031-01-01 00:30")], fares=[fare(50)]),
        card([seg("NY2", "AMS", "IST", "2030-12-31 18:00", "2030-12-31 20:00")], fares=[fare(60)]),
        card([seg("NY3", "AMS", "IST", "2031-01-01 01:30", "2031-01-01 03:00")], fares=[fare(70)]),
    )
    view = flights_view(found, not_in_air=["2030-12-31T23:00/2031-01-01T01:00"])
    assert first_flights(view) == ["NY2", "NY3"]
    with pytest.raises(ValueError, match="not_in_air"):
        flights_view(result(), not_in_air=["2031-01-01T01:00/2030-12-31T23:00"])


def test_same_airport_drops_a_change_of_airport():
    found = result(
        card(
            [
                seg("W61", "AMS", "FMM", "2026-10-23 10:00", "2026-10-23 11:30"),
                seg("XQ1", "STR", "AYT", "2026-10-23 19:00", "2026-10-23 23:00"),
            ],
            changes=[("FMM", "STR")],
            fares=[fare(40)],
        ),
        card([seg("TK1", "AMS", "AYT", "2026-10-23 10:00", "2026-10-23 13:00")], fares=[fare(150)]),
    )
    view = flights_view(found, same_airport=True)
    assert first_flights(view) == ["TK1"] and entry(view, "same_airport")["hidden"] == 1


def test_one_ticket_keeps_through_fares_and_counts_the_unknown_apart():
    two = [
        seg("JP1", "AMS", "IST", "2026-10-23 10:00", "2026-10-23 12:00"),
        seg("4O1", "IST", "SPU", "2026-10-23 14:00", "2026-10-23 15:00"),
    ]
    found = result(
        card(two, fares=[fare(80, tickets=2), fare(120, tickets=1)]),
        card(two, fares=[fare(70, tickets=2)]),
        card(two, fares=[fare(75)]),
        card([seg("JP9", "AMS", "SPU", "2026-10-23 09:00", "2026-10-23 10:00")], fares=[fare(130)]),
    )
    view = flights_view(found, one_ticket=True)
    kept = view["cards"]
    assert [c["groups"][0]["fares"][0]["price"]["amount"] for c in kept] == ["120", "130"]
    assert entry(view, "one_ticket") == {"filter": "one_ticket", "value": True, "hidden": 1, "hidden_unknown": 1}


def test_transit_bars_hide_connections_and_say_where():
    via_vienna = [
        seg("OS1", "AMS", "VIE", "2026-10-23 10:00", "2026-10-23 11:00"),
        seg("OS2", "VIE", "LCA", "2026-10-23 13:00", "2026-10-23 17:00"),
    ]
    via_istanbul = [
        seg("TK1", "AMS", "IST", "2026-10-23 10:00", "2026-10-23 12:00"),
        seg("TK2", "IST", "LCA", "2026-10-23 14:00", "2026-10-23 15:30"),
    ]
    found = result(card(via_vienna, fares=[fare(90)]), card(via_istanbul, fares=[fare(140)]))
    view = flights_view(result(*[dict(c) for c in found["cards"]]), avoid_transit=["schengen"])
    assert first_flights(view) == ["TK1"]
    assert entry(view, "avoid_transit") == {
        "filter": "avoid_transit",
        "value": ["schengen"],
        "hidden": 1,
        "where": {"schengen": ["VIE"]},
    }
    assert first_flights(flights_view(found, avoid_transit="TR,LCA")) == ["OS1"], "a destination is not a transit"
    with pytest.raises(ValueError, match="avoid_transit"):
        flights_view(result(), avoid_transit=["Europe"])


def test_the_point_of_entry_into_the_destination_country():
    found = result(
        card(
            [
                seg("AZ1", "ATH", "BRI", "2026-10-23 10:00", "2026-10-23 18:00"),
                seg("AZ2", "BRI", "MXP", "2026-10-23 20:00", "2026-10-24 02:00"),
            ]
        )
    )
    shown = flights_view(found)["cards"][0]
    assert shown["entry_point"] == {"airport": "BRI", "city": "Bari", "country": "IT"}
    assert "return_entry_point" not in shown


def test_bag_labels_and_a_card_without_a_fare_without_a_bag():
    one = [seg("KL1", "AMS", "MXP", "2026-10-23 10:00", "2026-10-24 06:00")]
    found = result(card(one, fares=[fare(500, checked=1, kg=23)], bag=True))
    found["cards"].append(card([seg("JP1", "AMS", "IST", "2026-10-23 10:00", "2026-10-23 12:00")]))
    found["cards"][1]["groups"] = [
        {"cabin": "economy", "checked_bag": False, "fares": [fare(60, checked=0, carry_on=True)]},
        {"cabin": "economy", "checked_bag": False, "fares": [fare(55, checked=0)]},
        {"cabin": "economy", "checked_bag": None, "fares": [fare(70)]},
    ]
    view = flights_view(found)
    istanbul, milan = sorted(view["cards"], key=lambda c: c["outbound"][0]["flight"])
    assert milan["groups"][0]["bags"] == "checked" and milan["bags_note"] == "no fare without a checked bag here"
    assert sorted(g["bags"] for g in istanbul["groups"]) == ["carry_on_only", "no_checked_bag", "not_stated"]
    assert "bags_note" not in istanbul


def test_comfort_puts_direct_and_whole_journeys_before_cheap_chains():
    found = result(
        card(
            [
                seg("W61", "AMS", "FMM", "2026-10-23 06:00", "2026-10-23 07:30"),
                seg("XQ1", "STR", "AYT", "2026-10-23 19:00", "2026-10-23 23:00"),
            ],
            changes=[("FMM", "STR")],
            fares=[fare(40)],
            minutes=1020,
        ),
        card(
            [
                seg("TK1", "AMS", "IST", "2026-10-23 10:00", "2026-10-23 12:00"),
                seg("TK2", "IST", "AYT", "2026-10-23 14:00", "2026-10-23 15:30"),
            ],
            fares=[fare(120, tickets=1)],
            minutes=330,
        ),
        card(
            [
                seg("JP1", "AMS", "IST", "2026-10-23 10:00", "2026-10-23 12:00"),
                seg("PC1", "IST", "AYT", "2026-10-23 13:00", "2026-10-23 14:30"),
            ],
            fares=[fare(90, tickets=2)],
            minutes=270,
        ),
        card([seg("TK9", "AMS", "AYT", "2026-10-23 10:00", "2026-10-23 13:00")], fares=[fare(200)], minutes=180),
    )
    view = flights_view(found, sort="comfort", max_stops=1)
    assert first_flights(view) == ["TK9", "TK1", "JP1", "W61"]
    assert view["shown"]["sorted_by"] == "comfort"


def test_profile_bars_reach_every_view_and_the_refine_tool_takes_them(tmp_path):
    (tmp_path / "profile.yml").write_text(
        "passport: de\n"
        "avoid_transit: [schengen, IST]\n"
        "same_airport: true\n"
        "no_night: true\n"
        "workday_depart_after: 18:00\n"
        'arrive_before_workday: "22:00"\n'
        'not_in_air: ["2030-12-31T23:00/2031-01-01T01:00"]\n'
    )
    profile = load_profile(tmp_path)
    assert profile.passport == "DE" and profile.avoid_transit == ("schengen", "IST")
    assert profile.workday_depart_after == "18:00", "YAML reads an unquoted 18:00 as minutes"
    bars = FLIGHTS.bars(profile)
    assert bars["same_airport"] and bars["no_night"] and bars["not_in_air"] == ("2030-12-31T23:00/2031-01-01T01:00",)
    view = flights_view(result(), **bars)
    assert [e["filter"] for e in view["filtered"]["by"]] == [
        "max_stops",
        "max_leg_hours",
        "no_night",
        "workday_depart_after",
        "arrive_before_workday",
        "not_in_air",
        "same_airport",
        "avoid_transit",
    ]
    names = set(inspect.signature(Tools.refine_flights).parameters)
    assert set(bars) - {"avoid_airlines"} <= names and {"one_ticket", "arrive_after", "return_arrive_before"} <= names
    filters = {"one_ticket": True, "avoid_transit": ["schengen"], "no_night": True}
    assert checked_arguments(Tools.refine_flights, filters, "filters", partial=True) == filters
    for bad in ("passport: Germany\n", "same_airport: yes please\n", "workday_depart_after: '25:00'\n"):
        (tmp_path / "profile.yml").write_text(bad)
        with pytest.raises(ValueError):
            load_profile(tmp_path)


def test_a_flight_inside_one_country_has_no_point_of_entry():
    from travelops.views import _entry

    domestic = [{"origin": "PMO", "destination": "FCO"}, {"origin": "FCO", "destination": "LIN"}]
    abroad = [{"origin": "ATH", "destination": "BRI"}, {"origin": "BRI", "destination": "LIN"}]
    assert _entry(domestic) is None
    assert _entry(abroad)["airport"] == "BRI"


def test_landing_the_day_before_over_the_date_line_is_the_same_day():
    from travelops.views import _landing

    leg = [{"departs": "2027-06-01T22:00:00+13:00", "arrives": "2027-05-31T23:45:00-10:00"}]
    assert _landing(leg) == (0, "23:45")
