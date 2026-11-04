"""The journal: what a search keeps of each source run, what a review reads from it, and a kept answer parsed again."""

import json
from datetime import date, datetime, timezone
from pathlib import Path

from travelops.core.flights import FlightQuery
from travelops.core.money import Rates
from travelops.core.report import SourceReport, Status
from travelops.journal import RECORD, Journal, code_version, quality, recorder, reparse
from travelops.review import review
from travelops.search import search_flights
from travelops.sources.base import Context
from tests.test_search import Broken, Good

NOW = datetime(2026, 10, 27, tzinfo=timezone.utc)
Q = FlightQuery(("LJU",), ("SVO",), date(2026, 11, 15))  # the route of tests/test_search.py's offers
KUPIBILET = Path(__file__).parent / "fixtures" / "kupibilet" / "lju-mow-2026-11-14-0.json"


class Clock:
    def __init__(self, at=1_800_000_000.0):
        self.at = at

    def __call__(self):
        return self.at


def report(source, status, offers=0, reason="", requests=1, seconds=1.0):
    return SourceReport(source, Status(status), reason, [], offers, requests, seconds)


async def test_every_source_run_is_kept_with_what_it_fetched():
    journal = Journal(None, version="abc")
    token = RECORD.set(recorder(journal, "f1"))
    try:
        ctx = Context(net=None, browser=None, now=lambda: NOW)
        await search_flights(Q, [Good(), Broken()], ctx, Rates("EUR", {}, "d"), "EUR", timeout=1)
    finally:
        RECORD.reset(token)
    rows = {r[0]: r[1:] for r in journal.db.execute("SELECT source, status, version, search_id FROM runs")}
    assert rows == {"good": ("ok", "abc", "f1"), "broken": ("unparsed", "abc", "f1")}
    assert journal.db.execute("SELECT COUNT(*) FROM answers").fetchone()[0] == 2, "both kept what they fetched"


def test_a_kept_answer_is_parsed_again_by_today_s_parser():
    journal = Journal(None)
    query = FlightQuery(("LJU",), ("MOW",), date(2026, 11, 14))
    journal.run("f1", "kupibilet", "", query, [KUPIBILET.read_bytes()], report("kupibilet", "unparsed"))
    (run,) = [row[0] for row in journal.db.execute("SELECT id FROM runs")]
    found = reparse(journal, run)
    assert found["then"]["status"] == "unparsed" and found["now"] == {**found["now"], "status": "ok", "offers": 535}
    assert found["fixed"] is True


def test_quality_says_what_offers_leave_unknown_and_what_cannot_be():
    def fare(source, amount, link=True, checked=1):
        return {
            "source": source,
            "price": {"amount": str(amount), "currency": "EUR"},
            "converted": {"amount": str(amount), "currency": "EUR"},
            "link": {"url": "https://x", "kind": "results"} if link else None,
            "baggage": {"checked": checked, "checked_kg": None, "carry_on": True},
        }

    segment = {"flight": "JP1", "departs": "2027-03-14T10:00:00+01:00", "arrives": "2027-03-14T12:00:00+01:00"}
    cards = [
        {"outbound": [segment], "inbound": [], "groups": [{"fares": [fare("a", 100), fare("b", 120), fare("c", 110)]}]},
        {"outbound": [dict(segment, flight="JP2")], "inbound": [], "groups": [{"fares": [fare("a", 0, link=False)]}]},
        {
            "outbound": [dict(segment, flight="JP3")],
            "inbound": [],
            "groups": [{"fares": [fare("a", 30, checked=None), fare("b", 120), fare("c", 110)]}],
        },
    ]
    q = quality({"currency": "EUR", "cards": cards})
    a = q["by_source"]["a"]
    assert a["offers"] == 3 and a["invalid"] == 1 and a["outliers"] == 1
    assert a["unknown_share"]["link"] == round(1 / 3, 4) and a["unknown_share"]["baggage.checked_kg"] == 1.0
    assert q["cards_on_several_sources"] == 2 and q["spread_median"] is not None
    assert q["prices"]["JP1@2027-03-14"] == {"a": 100.0, "b": 120.0, "c": 110.0}


def test_the_review_raises_the_alerts_its_rules_name():
    clock = Clock()
    journal = Journal(None, clock=clock, version="v1")
    query = FlightQuery(("LJU",), ("MOW",), date(2026, 11, 14))
    clock.at -= 20 * 86400
    for _ in range(5):
        journal.run("f0", "kupibilet", "", query, None, report("kupibilet", "ok", offers=400))
        journal.run("f0", "booking", "", query, None, report("booking", "ok", offers=50))
    clock.at += 18 * 86400
    journal.run("f1", "kupibilet", "", query, [KUPIBILET.read_bytes()], report("kupibilet", "unparsed", reason="x"))
    journal.run("f1", "booking", "", query, None, report("booking", "blocked", reason="anti-bot"))
    journal.run("f2", "booking", "", query, None, report("booking", "blocked", reason="anti-bot"))
    journal.run("f3", "booking", "", query, None, report("booking", "ok", offers=4))
    journal.run("f4", "booking", "", query, None, report("booking", "ok", offers=5))
    journal.outcome(
        None, "booked", "a hotel", seller="agoda", quoted=18, quoted_currency="EUR", paid=435, paid_currency="EUR"
    )
    clock.at += 86400
    found = review(journal)
    rules = {(a["rule"], a.get("source")) for a in found["alerts"]}
    assert ("parser_broke", "kupibilet") in rules
    assert ("refused_twice", "booking") in rules
    assert ("answers_shrank", "booking") in rules
    assert ("paid_above_quote", None) in rules
    (failure,) = found["failures"]
    assert failure["source"] == "kupibilet" and failure["replay"] == f"travelops reparse {failure['run']}"
    assert found["sources"]["booking"]["refused_rate"] == 0.5


def test_a_search_made_again_says_how_its_prices_moved():
    clock = Clock()
    journal = Journal(None, clock=clock)
    result = {
        "currency": "EUR",
        "cards": [
            {
                "stay": {"source": "booking", "source_id": "1"},
                "rates": [
                    {
                        "source": "booking",
                        "total": {"amount": "100", "currency": "EUR"},
                        "converted": {"amount": "100", "currency": "EUR"},
                    }
                ],
            }
        ],
        "sources": [],
    }
    for ident, price in (("s1", "100"), ("s2", "130")):
        journal.search_started(ident, "stays", {"place": "Sibenik"}, ["booking"], "EUR", False)
        result["cards"][0]["rates"][0]["converted"]["amount"] = price
        journal.search_finished(ident, json.loads(json.dumps(result)))
        clock.at += 3600
    accuracy = review(journal)["accuracy"]
    assert accuracy["seen_again"] == 1 and accuracy["rose_share"] == 1.0 and accuracy["change_median"] == 0.3


async def test_a_tool_call_is_journaled_with_its_outcome(tmp_path):
    from travelops.app import build
    from travelops.mcp import Tools, traced

    app = build(tmp_path, None)
    try:
        tools = Tools(app)
        await traced(tools.sources, None)()
        (row,) = app.journal.db.execute("SELECT tool, outcome, caller FROM tools").fetchall()
        assert row == ("sources", "ok", "")
        await traced(tools.record_outcome, None)(status="booked", choice="JP890", paid=21450, paid_currency="rub")
        assert app.journal.db.execute("SELECT status, paid_currency FROM outcomes").fetchone() == ("booked", "RUB")
    finally:
        await app.close()


def test_the_code_version_is_read_from_git_without_running_it():
    assert code_version() != "unknown"
    assert code_version(Path("/nonexistent")) == "unknown"


def test_a_rest_after_a_block_is_not_a_second_refusal_and_our_budget_is_not_the_site_s():
    clock = Clock()
    journal = Journal(None, clock=clock)
    query = FlightQuery(("AMS",), ("MAD",), date(2027, 3, 13))
    journal.run("f1", "tutu", "", query, None, report("tutu", "blocked", reason="403", requests=1))
    journal.run("f1", "tutu", "", query, None, report("tutu", "blocked", reason="resting after a block", requests=0))
    journal.run("f2", "kiwi", "", query, None, report("kiwi", "throttled", reason="budget", requests=0))
    journal.run("f3", "kiwi", "", query, None, report("kiwi", "throttled", reason="budget", requests=0))
    clock.at += 60
    found = review(journal)
    rules = {(a["rule"], a.get("source")) for a in found["alerts"]}
    assert ("refused_twice", "tutu") not in rules and ("throttled_twice", "kiwi") in rules
    assert found["sources"]["tutu"]["refused_rate"] == 1.0 and found["sources"]["tutu"]["resting_runs"] == 1
    assert found["sources"]["kiwi"]["asked"] == 0 and found["sources"]["kiwi"]["throttled_runs"] == 2


def test_each_line_of_a_source_is_held_to_its_own_budget():
    from travelops.net.limiter import Rule

    clock = Clock()
    journal = Journal(None, clock=clock)
    query = FlightQuery(("AMS",), ("MAD",), date(2027, 3, 13))
    for _ in range(4):
        seen = {"bucket:tutu": 3, "bucket:tutu/handshake": 1}
        journal.run("f1", "tutu", "", query, None, report("tutu", "ok", offers=5, requests=4), seen)
        clock.at += 10
    budget = review(journal, rules={"tutu": Rule(window=12, per=600)})["sources"]["tutu"]["budget"]
    assert budget["tutu"]["most"] == 12 and budget["tutu"]["share"] == 1.0
    assert budget["tutu/handshake"]["most"] == 4, "the handshake line has the default rule's window"


def test_the_same_question_asked_anew_counts_within_its_own_kind_and_not_when_new_prices_were_wanted():
    clock = Clock()
    journal = Journal(None, clock=clock)
    for ident, kind, refresh in (
        ("f1", "flights", False),
        ("s1", "stays", False),
        ("f2", "flights", False),
        ("f3", "flights", True),
    ):
        journal.search_started(ident, kind, {"place": kind}, [], "EUR", refresh)
        clock.at += 60
    assert review(journal)["usage"]["searched_again_within_30_min"] == 1


def test_a_watch_never_checked_is_overdue_from_when_it_was_saved(tmp_path):
    from travelops.watch import Watches

    clock = Clock()
    watches = Watches(tmp_path / "w.sqlite", clock=clock)
    watches.add("flights", {"origin": "AMS", "destination": "LIS", "depart": "2027-02-01"}, {}, "EUR", every_hours=6)
    clock.at += 13 * 3600
    found = review(Journal(None, clock=clock), watches=watches)
    assert found["watches"]["overdue"] and any(a["rule"] == "watches_not_running" for a in found["alerts"])


async def test_a_broken_journal_file_does_not_stop_travelops(tmp_path):
    from travelops.app import build

    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "journal.sqlite").write_bytes(b"not a database at all, not at all" * 10)
    app = build(tmp_path, None)
    try:
        assert app.journal is None
    finally:
        await app.close()
