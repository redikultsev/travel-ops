"""The review's reading of a failure (whose it is, and which break it belongs to) and its rules for silent breaks:
runs that end ok with prices that look plausible and are wrong. Reasons are the ones the sources and the search
actually write."""

import json
from datetime import date

import pytest

from travelops.core.flights import FlightQuery
from travelops.core.report import SourceReport, Status
from travelops.journal import Journal, quality
from travelops.review import break_key, cause, review

Q = FlightQuery(("AMS",), ("LIS",), date(2027, 3, 14))


class Clock:
    def __init__(self, at=1_800_000_000.0):
        self.at = at

    def __call__(self):
        return self.at


def report(source, status, offers=0, reason="", notes=()):
    return SourceReport(source, Status(status), reason, list(notes), offers, 1, 1.0)


@pytest.mark.parametrize(
    "status, reason, expected",
    [
        ("unparsed", "answer not understood: Booking search returned HTTP 403", "site"),
        ("unparsed", "answer not understood: Airbnb search returned HTTP 503", "site"),
        ("unparsed", "answer not understood: Google answered HTTP 302", "site"),
        ("unparsed", "answer not understood: Google showed its cookie consent page instead of results", "site"),
        ("unparsed", "answer not understood: Google answered with its unusual-traffic page", "site"),
        ("failed", "Booking answered with HTTP 502", "site"),
        ("failed", "trivago answered HTTP 503", "site"),
        ("failed", "Airbnb listing page returned HTTP 404", "site"),
        ("blocked", "the site refused our address", "site"),
        ("blocked", "Aviasales returned an anti-bot page instead of results", "site"),
        ("blocked", "browser navigation refused with HTTP 403", "site"),
        ("blocked", "resting after a block until 14:05", "site"),
        ("throttled", "our own request budget for booking (20 per 10 min) is spent; it frees in 4 min", "budget"),
        ("unreachable", "no connection: Could not resolve host: www.booking.com (curl 6)", "network"),
        ("timeout", "no answer in 90 s", "network"),
        ("not_configured", "Skiplagged takes airports, not city codes: ask for the airports themselves", "config"),
        ("failed", "our bug: trivago rejected our arguments: arrival must be after departure", "ours"),
        ("failed", "KeyError: 'price'", "ours"),
        ("failed", "ValueError: unsupported cabin: first", "ours"),
        ("failed", "Offline: the replay holds no answer for GET https://www.booking.com/searchresults.html", "ours"),
        ("unparsed", "answer not understood: invalid Kiwi result: 'price'", "shape"),
        ("unparsed", "answer not understood: the Aviasales results page received no results", "shape"),
        ("unparsed", "answer not understood: Google's result block is not in the shape we know", "shape"),
        (
            "unparsed",
            (
                "answer not understood: 3 round-trip fares found, but the return flights they are priced with were "
                "not read: their prices are unknown, not absent; the results link shows them"
            ),
            "shape",
        ),
        ("ok", "", ""),
        ("empty", "", ""),
    ],
)
def test_a_failure_is_put_down_to_the_site_our_budget_the_network_our_code_or_an_unknown_shape(
    status, reason, expected
):
    assert cause(status, reason) == expected


def test_one_break_has_one_key_across_dates_routes_ids_and_values():
    one = break_key("kiwi", "shape", "answer not understood: invalid Kiwi result: 'price'")
    assert one == break_key("kiwi", "shape", "answer not understood: invalid Kiwi result: 'route'")
    assert one != break_key("kiwi", "ours", "answer not understood: invalid Kiwi result: 'price'")
    assert break_key("booking", "site", "Booking search returned HTTP 403") == break_key(
        "booking", "site", "Booking search returned HTTP 503"
    )
    a = "Offline: the replay holds no answer for GET https://www.booking.com/x?id=1 on AMS-LIS, session 9f3a2c7d1e"
    b = "Offline: the replay holds no answer for GET https://www.booking.com/y?id=2 on BUD-OPO, session 0b1c2d3e4f"
    assert break_key("booking", "ours", a) == break_key("booking", "ours", b)
    assert len(break_key("tutu", "shape", "x" * 300)) <= len("tutu:shape:") + 80


def test_each_failure_says_its_cause_and_its_key():
    clock = Clock()
    journal = Journal(None, clock=clock)
    for ident, status in (("f1", 403), ("f2", 503)):
        reason = f"answer not understood: Booking search returned HTTP {status}"
        journal.run(ident, "booking", "", Q, None, report("booking", "unparsed", reason=reason))
    journal.run("f3", "kiwi", "", Q, None, report("kiwi", "unparsed", reason="answer not understood: invalid Kiwi"))
    clock.at += 60
    failures = review(journal)["failures"]
    assert [f["cause"] for f in failures] == ["site", "site", "shape"]
    assert failures[0]["key"] == failures[1]["key"] != failures[2]["key"]


def fare(source, amount):
    money = {"amount": str(amount), "currency": "EUR"}
    return {"source": source, "price": money, "converted": money, "link": None, "baggage": None}


def card(flight, fares, business=()):
    segment = {"flight": flight, "departs": "2027-03-14T10:00:00+01:00", "arrives": "2027-03-14T13:00:00+00:00"}
    groups = [{"cabin": "economy", "checked_bag": None, "fares": fares}]
    if business:
        groups.append({"cabin": "business", "checked_bag": True, "fares": list(business)})
    return {"outbound": [segment], "inbound": [], "groups": groups}


def stay(ident, rates):
    """A stay card: `rates` are (source, amount, price_basis)."""
    out = []
    for source, value, basis in rates:
        money = {"amount": str(value), "currency": "EUR"}
        out.append({"source": source, "total": money, "converted": money, "price_basis": basis})
    return {"stay": {"source": "booking", "source_id": ident}, "rates": out}


def searched(journal, clock, ident, cards, kind="flights"):
    journal.search_started(ident, kind, {"origin": "AMS", "n": ident}, [], "EUR", False)
    journal.search_finished(ident, {"currency": "EUR", "cards": cards, "sources": []})
    clock.at += 600


def rules(journal, rule):
    return [a for a in review(journal)["alerts"] if a["rule"] == rule]


def test_a_price_far_over_the_same_product_elsewhere_is_counted_and_kept_with_the_card():
    q = quality({"currency": "EUR", "cards": [card("JP1", [fare("a", 100), fare("b", 110), fare("c", 400)])]})
    assert q["by_source"]["c"]["outliers_high"] == 1 and q["by_source"]["c"]["outliers"] == 0
    assert q["far_off"] == [
        {"card": "JP1@2027-03-14", "part": "economy/None", "source": "c", "price": 400.0, "middle": 110.0}
    ]


def test_only_like_is_set_against_like_a_dearer_room_another_basis_or_another_cabin_is_not_far_off():
    total, before, unstated = "total_with_taxes", "before_taxes", "not_stated"
    rooms = stay(
        "1",
        [
            ("booking", 100, total),
            ("booking", 500, total),  # a private room beside a bed in a dormitory: the source's cheapest counts
            ("agoda", 105, total),
            ("hostelworld", 110, total),
            ("airbnb", 20, before),
            ("trivago", 30, unstated),
        ],
    )
    cabins = card("JP1", [fare("a", 100), fare("b", 110), fare("c", 105)], business=[fare("c", 900)])
    q = quality({"currency": "EUR", "cards": [rooms, cabins]})
    assert q["far_off"] == []
    assert q["prices_alike"]["booking:1"] == {
        total: {"booking": 100.0, "agoda": 105.0, "hostelworld": 110.0},
        before: {"airbnb": 20.0},
        unstated: {"trivago": 30.0},
    }
    assert q["prices_alike"]["JP1@2027-03-14"]["business/True"] == {"c": 900.0}


def test_prices_far_from_the_same_product_s_middle_in_two_searches_raise_an_alert_with_the_cards():
    clock = Clock()
    journal = Journal(None, clock=clock)
    searched(journal, clock, "f1", [card("JP1", [fare("a", 100), fare("b", 110), fare("tripcom", 400)])])
    searched(journal, clock, "f2", [card("JP2", [fare("a", 90), fare("b", 95), fare("tripcom", 25)])])
    (alert,) = rules(journal, "prices_far_off")
    assert alert["source"] == "tripcom" and alert["evidence"]["searches"] == ["f1", "f2"]
    assert {(o["search"], o["card"], o["price"]) for o in alert["evidence"]["offers"]} == {
        ("f1", "JP1@2027-03-14", 400.0),
        ("f2", "JP2@2027-03-14", 25.0),
    }


def test_one_far_off_price_in_one_search_is_not_an_alert():
    clock = Clock()
    journal = Journal(None, clock=clock)
    searched(journal, clock, "f1", [card("JP1", [fare("a", 100), fare("b", 110), fare("tripcom", 400)])])
    assert not rules(journal, "prices_far_off")


def test_a_source_whose_prices_sit_apart_from_the_others_in_three_searches_diverges():
    clock = Clock()
    journal = Journal(None, clock=clock)
    for i in range(3):
        cards = [
            card(f"JP{i}{n}", [fare("kiwi", 100 + n), fare("aviasales", 102 + n), fare("tripcom", 125 + n)])
            for n in range(2)
        ]
        searched(journal, clock, f"f{i}", cards)
    alerts = rules(journal, "source_diverges")
    assert [a["source"] for a in alerts] == ["tripcom"]
    seen = alerts[0]["evidence"]["searches"]
    assert [s["search"] for s in seen] == ["f0", "f1", "f2"] and all(s["ratio"] > 1.15 for s in seen)
    assert seen[0]["cards"][0] == {
        "card": "JP00@2027-03-14",
        "part": "economy/None",
        "price": 125.0,
        "others_middle": 101.0,
    }


def test_two_searches_apart_are_not_yet_a_divergence_nor_is_a_card_only_two_sources_sell():
    clock = Clock()
    journal = Journal(None, clock=clock)
    for i in range(2):
        searched(journal, clock, f"f{i}", [card("JP1", [fare("kiwi", 100), fare("b", 100), fare("tripcom", 130)])])
    for i in range(2, 5):
        searched(journal, clock, f"f{i}", [card("JP1", [fare("kiwi", 100), fare("tripcom", 130)])])
    assert not rules(journal, "source_diverges")


def test_a_price_before_taxes_or_not_stated_is_never_set_against_totals():
    clock = Clock()
    journal = Journal(None, clock=clock)
    for i in range(4):
        rates = [
            ("booking", 100, "total_with_taxes"),
            ("agoda", 101, "total_with_taxes"),
            ("tripcom", 99, "total_with_taxes"),
            ("airbnb", 70, "before_taxes"),
            ("trivago", 60, "not_stated"),
            ("googlehotels", 62, "not_stated"),
        ]
        searched(journal, clock, f"s{i}", [stay(str(i), rates)], kind="stays")
    assert not rules(journal, "source_diverges") and not rules(journal, "prices_far_off")


def test_searches_kept_before_the_like_for_like_prices_neither_break_the_review_nor_raise_an_alert():
    clock = Clock()
    journal = Journal(None, clock=clock)
    old = {
        "cards": 1,
        "by_source": {"tripcom": {"offers": 3, "invalid": 0, "outliers": 2, "unknown_share": {}}},
        "prices": {"JP1@2027-03-14": {"kiwi": 100.0, "aviasales": 101.0, "tripcom": 400.0}},
        "statuses": {"kiwi": "ok"},
    }
    for i in range(4):
        journal.db.execute(
            "INSERT INTO searches (id, kind, at, query, currency, summary) VALUES (?, 'flights', ?, '{}', 'EUR', ?)",
            (f"old{i}", clock.at, json.dumps(old)),
        )
        # Runs kept before their query was: where a source was asked cannot be told.
        for source, status, offers in (("kiwi", "ok", 30), ("aviasales", "ok", 9), ("tutu", "empty", 0)):
            journal.db.execute(
                "INSERT INTO runs (search_id, at, source, label, status, notes, offers) VALUES (?, ?, ?, '', ?, ?, ?)",
                (f"old{i}", clock.at, source, status, None, offers),
            )
        clock.at += 600
    found = review(journal)
    silent = {"prices_far_off", "source_diverges", "answers_dropped", "empty_where_others_found"}
    assert not [a for a in found["alerts"] if a["rule"] in silent]
    assert found["quality"]["by_source"]["tripcom"]["outliers_high"] == 0


LEFT = "2027-03-14: 12 round-trip fares without their return flights left out"


def test_runs_that_dropped_all_they_could_not_read_twice_are_an_alert_with_their_notes():
    clock = Clock()
    journal = Journal(None, clock=clock)
    for ident in ("f1", "f2"):
        journal.run(ident, "tripcom", "2027-03-14", Q, None, report("tripcom", "empty", notes=[LEFT]))
        journal.run(ident, "kiwi", "2027-03-14", Q, None, report("kiwi", "empty", notes=["2027-03-14: no offers"]))
    clock.at += 60
    alerts = rules(journal, "answers_dropped")
    assert [a["source"] for a in alerts] == ["tripcom"]
    runs = alerts[0]["evidence"]["runs"]
    assert [r["search"] for r in runs] == ["f1", "f2"] and runs[0]["notes"] == [LEFT]


def test_one_such_run_or_offers_rightly_left_out_are_not_an_alert():
    clock = Clock()
    journal = Journal(None, clock=clock)
    journal.run("f1", "tripcom", "", Q, None, report("tripcom", "empty", notes=[LEFT]))
    harmless = {
        "flixbus": "3 sold-out trips left out",
        "twelvego": "rides to stops short of Sibenik left out: Trogir",
        "skiplagged": "4 hidden-city fares were left out: they end before the ticketed destination",
        "aviasales": "tickets with a train leg left out: 2; this is a flight search",
        "booking": "5 properties shown as unavailable at these dates left out",
    }
    for ident in ("f1", "f2", "f3"):
        for source, note in harmless.items():
            journal.run(ident, source, "", Q, None, report(source, "empty", notes=[note]))
    clock.at += 60
    assert not rules(journal, "answers_dropped")


def test_google_pages_with_no_results_and_places_taken_for_others_are_drops():
    clock = Clock()
    journal = Journal(None, clock=clock)
    pages = "2 of 2 search pages carried no results: Google may have changed the page"
    elsewhere = "6 offers fly elsewhere than asked (LIS) and were left out: the source took the place for another"
    for ident in ("f1", "f2"):
        journal.run(ident, "google", "", Q, None, report("google", "empty", notes=[pages]))
        journal.run(ident, "kiwi", "", Q, None, report("kiwi", "empty", notes=[elsewhere]))
    clock.at += 60
    assert [a["source"] for a in rules(journal, "answers_dropped")] == ["google", "kiwi"]


def test_a_source_empty_on_a_route_it_sold_before_where_two_others_found_offers_twice_is_an_alert():
    clock = Clock()
    journal = Journal(None, clock=clock)
    journal.run("f0", "skiplagged", "", Q, None, report("skiplagged", "ok", offers=8))
    for ident in ("f1", "f2"):
        journal.run(ident, "kiwi", "", Q, None, report("kiwi", "ok", offers=30))
        journal.run(ident, "aviasales", "", Q, None, report("aviasales", "ok", offers=12))
        journal.run(ident, "skiplagged", "", Q, None, report("skiplagged", "empty"))
        # Tutu has never found this route: it may not sell it at all.
        journal.run(ident, "tutu", "", Q, None, report("tutu", "empty"))
    clock.at += 60
    alerts = rules(journal, "empty_where_others_found")
    assert [a["source"] for a in alerts] == ["skiplagged"]
    first = alerts[0]["evidence"]["searches"][0]
    assert first["search"] == "f1" and first["found"] == ["aviasales", "kiwi"] and first["ok_in"] == ["f0"]


def test_a_source_that_sold_another_route_or_was_empty_once_is_not_an_alert():
    clock = Clock()
    journal = Journal(None, clock=clock)
    elsewhere = FlightQuery(("AMS",), ("OPO",), date(2027, 3, 14))
    journal.run("f0", "skiplagged", "", elsewhere, None, report("skiplagged", "ok", offers=8))
    journal.run("f0", "tutu", "", Q, None, report("tutu", "ok", offers=3))
    for ident in ("f1", "f2"):
        journal.run(ident, "kiwi", "", Q, None, report("kiwi", "ok", offers=30))
        journal.run(ident, "aviasales", "", Q, None, report("aviasales", "ok", offers=12))
        journal.run(ident, "skiplagged", "", Q, None, report("skiplagged", "empty"))
    journal.run("f1", "tutu", "", Q, None, report("tutu", "empty"))
    clock.at += 60
    assert not rules(journal, "empty_where_others_found")


def test_the_review_text_shows_causes_breaks_and_evidence():
    from travelops.cli import review_text

    clock = Clock()
    journal = Journal(None, clock=clock)
    reason = "answer not understood: Google showed its cookie consent page instead of results"
    journal.run("f1", "google", "", Q, None, report("google", "unparsed", reason=reason))
    searched(journal, clock, "f2", [card("JP1", [fare("a", 100), fare("b", 110), fare("tripcom", 400)])])
    searched(journal, clock, "f3", [card("JP2", [fare("a", 100), fare("b", 110), fare("tripcom", 400)])])
    text = review_text(review(journal))
    assert "[site]" in text and "break google:site:" in text
    assert "prices_far_off tripcom" in text and "evidence:" in text and "JP1@2027-03-14" in text
