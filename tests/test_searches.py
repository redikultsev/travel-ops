"""Searching as every kind goes through it, and trains and buses through the tools an agent calls."""

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from travelops.app import build
from travelops.core.common import Link
from travelops.core.ground import GroundOffer, Ride
from travelops.core.money import Money
from travelops.core.report import SourceReport, Status
from travelops.evals import SEARCHES
from travelops.kinds import KINDS
from travelops.mcp import Tools
from travelops.search import GroundSearch
from travelops.searches import NeedsConfirmation
from travelops.watch import Watches, check
from tests.fakes import fake_searches

SEEN = datetime(2026, 10, 7, tzinfo=timezone.utc)
ARGUMENTS = {
    "flights": {"origin": "LJU", "destination": "LIS", "depart": "2026-11-14"},
    "stays": {"place": "Lisbon", "checkin": "2026-11-14", "checkout": "2026-11-16"},
    "ground": {"origin": "Ljubljana", "destination": "Vienna", "depart": "2026-11-14"},
}


@pytest.fixture
async def app(tmp_path):
    value = build(tmp_path, None)
    yield value
    await value.close()


def ride(mode, departs, arrives, price, currency, source):
    return GroundOffer(
        (Ride(mode, "Ljubljana", "Vienna", datetime.fromisoformat(departs), datetime.fromisoformat(arrives)),),
        Money(price, currency),
        source,
        source,
        Link(f"https://{source}.example/{departs}", "results"),
        SEEN,
    )


async def rides(query, sources, ctx, rates, currency, **kwargs):
    offers = [
        ride("bus", "2026-11-14T22:00:00+01:00", "2026-11-15T07:00:00+01:00", 45, "EUR", "12go"),
        ride("train", "2026-11-14T07:00:00+01:00", "2026-11-14T17:00:00+01:00", 60, "EUR", "tutu"),
        ride("bus", "2026-11-14T08:00:00+01:00", "2026-11-14T16:30:00+01:00", 30, "EUR", "12go"),
        # No rate into EUR: cheapest by its own number, but not comparable, so it goes last.
        ride("bus", "2026-11-14T09:00:00+01:00", "2026-11-14T18:00:00+01:00", 5, "XXX", "tutu"),
    ]
    reports = [SourceReport("tutu", Status.OK, "", [], 2, 2, 1.0), SourceReport("12go", Status.OK, "", [], 2, 1, 1.0)]
    return GroundSearch(query, currency, offers, reports)


@pytest.mark.parametrize("kind", list(KINDS))
async def test_every_kind_is_searched_once_then_viewed_from_memory(app, kind):
    searches = fake_searches(app)
    query = KINDS[kind].read(app.profile, ARGUMENTS[kind])
    (first,) = await searches.run(kind, [query], sources=list(KINDS[kind].registry)[:1], currency="eur")
    assert first.fresh and first.kind == kind and first.id.startswith(kind[0])
    picked = list(KINDS[kind].registry)[:1]
    assert first.result["source_selection"] == picked
    assert not any("source selection" in n for r in first.result["sources"] for n in r["notes"]), "said once"
    assert searches.estimate(kind, [query], list(KINDS[kind].registry)[:1], "EUR") == 0, "memory answers"
    (again,) = await searches.run(kind, [query], sources=list(KINDS[kind].registry)[:1], currency="EUR")
    assert again.id == first.id and not again.fresh
    view = searches.refine(kind, first.id, 5)
    assert view["search_id"] == first.id and view["from_memory"] is True and view["shown"]["sorted_by"] == "price"
    assert "sources" not in view and "ok" in view["report"], "a follow-up carries the short report only"
    applied = {f["filter"] for f in view.get("filtered", {}).get("by", [])}
    assert {bar for bar, value in KINDS[kind].bars(app.profile).items() if value} <= applied, "the profile's bars"
    other = next(name for name in KINDS if name != kind)
    with pytest.raises(ValueError, match=f"is a {kind} search"):
        searches.refine(other, first.id)


@pytest.mark.parametrize("kind", list(KINDS))
async def test_a_long_wait_asks_first_and_sends_nothing(app, kind):
    async def unexpected(*args, **kwargs):
        pytest.fail("an unconfirmed search must not load rates or search")

    searches = fake_searches(app, estimate=lambda *args: 400.0, load=unexpected, **{kind: unexpected})
    query = KINDS[kind].read(app.profile, ARGUMENTS[kind])
    with pytest.raises(NeedsConfirmation) as asked:
        await searches.run(kind, [query])
    assert asked.value.json()["estimate_seconds"] == 400.0


def test_every_kind_is_a_search_the_checks_count():
    assert set(SEARCHES) == {"search_trip", "search_flights", "search_stays", "search_ground"}


async def test_trains_and_buses_through_the_tools(app):
    tools = Tools(app, fake_searches(app, ground=rides))
    found = await tools.search_ground("Ljubljana", "Vienna", "2026-11-14", limit=2)
    assert found["search_id"].startswith("g") and found["shown"] == {
        "cards": 2,
        "rest": 2,
        "of": 4,
        "offers_per_group_at_most": 5,
        "sorted_by": "price",
    }
    assert [c["fares"][0]["price"]["amount"] for c in found["cards"]] == ["30", "45"]
    everything = await tools.refine_ground(found["search_id"], limit=10)
    assert [c["fares"][0]["price"]["amount"] for c in everything["cards"]] == ["30", "45", "60", "5"]
    assert found["report"]["ok"] == ["tutu", "12go"]
    view = await tools.refine_ground(found["search_id"], modes=["bus"], depart_after="07:30", max_price=40)
    assert [c["rides"][0]["departs"][11:16] for c in view["cards"]] == ["08:00"]
    assert view["filtered"]["by"][-1] == {"filter": "max_price", "value": 40, "hidden": 1, "hidden_unknown": 1}
    later = await tools.refine_ground(found["search_id"], sort="departure")
    assert [c["rides"][0]["departs"][11:16] for c in later["cards"]][:2] == ["07:00", "08:00"]


async def test_a_ground_watch_alerts_with_the_offer_it_priced(app):
    tools = Tools(app, fake_searches(app, ground=rides))
    watches = Watches(None, lambda: SEEN.timestamp())
    watch = watches.add("ground", ARGUMENTS["ground"], {"modes": ["bus"]}, "EUR", below=40)
    alert, line = await check(tools, watches, watch)
    assert alert["price"] == 30 and alert["link"] == "https://12go.example/2026-11-14T08:00:00+01:00"
    assert "Ljubljana→Vienna 2026-11-14 by train/bus: 30 EUR" in line


async def test_a_stay_search_gives_its_sources_the_place_centre_but_does_not_key_on_it(app):
    seen = []

    async def stays(query, sources, ctx, rates, currency, **kwargs):
        seen.append(query.center)
        from travelops.search import StaySearch

        return StaySearch(query, currency, [], [])

    searches = fake_searches(app, stays=stays)
    query = KINDS["stays"].read(app.profile, ARGUMENTS["stays"])
    centre = {"center": {"name": "Lisbon, Portugal", "lat": 38.72, "lon": -9.14}}
    (first,) = await searches.run("stays", [query], context=centre)
    assert seen == [(38.72, -9.14)] and first.result["center"]["lat"] == 38.72
    assert searches.remembered("stays", query, KINDS["stays"].sources(None), "EUR").id == first.id


class Killed(BaseException):
    """The process going away under a search: a signal, a restart."""


def arriving(answers):
    """A ground search that tells of each source as it answers, as the real one does: `answers` maps a source to
    its offers and report, or to an exception that stops the search there."""

    async def search(query, sources, ctx, rates, currency, arrived=None, **kwargs):
        found = []
        for source in sources:
            answer = answers[source.name]
            if isinstance(answer, BaseException):
                raise answer
            arrived(source.name, *answer)
            found.append(answer)
        return GroundSearch(query, currency, [o for offers, _ in found for o in offers], [r for _, r in found])

    return search


def answered(source, *offers):
    return [*offers], SourceReport(source, Status.OK if offers else Status.EMPTY, "", [], len(offers), 1, 1.0)


async def test_a_search_cut_short_keeps_what_arrived_and_is_not_the_answer_to_a_repeat(app):
    bus = ride("bus", "2027-03-13T08:00:00+01:00", "2027-03-13T16:30:00+01:00", 30, "EUR", "tutu")
    searches = fake_searches(app, ground=arriving({"tutu": answered("tutu", bus), "12go": Killed(), "flixbus": None}))
    query = KINDS["ground"].read(app.profile, ARGUMENTS["ground"])
    with pytest.raises(Killed):
        await searches.run("ground", [query], refresh=True)
    ((ident, kind),) = searches.underway.items()
    kept = app.results.get(ident)
    assert kind == "ground" and kept.result["unfinished"] == ["12go", "flixbus"] and "interrupted" in kept.result
    assert [r["status"] for r in kept.result["sources"]] == ["ok", "unfinished", "unfinished"]
    assert kept.result["sources"][0]["searched_at"] and len(kept.result["cards"]) == 1
    assert searches.remembered("ground", query, KINDS["ground"].sources(None), "EUR") is None, "searched again"
    plan = searches.resumption(ident)
    assert plan.again == ["12go", "flixbus"] and plan.wait == 0


async def test_resume_asks_only_who_did_not_answer_and_merges_into_the_same_search(app):
    from travelops.core.report import Status as S

    early = ride("bus", "2027-03-13T08:00:00+01:00", "2027-03-13T16:30:00+01:00", 30, "EUR", "tutu")
    late = ride("bus", "2027-03-13T22:00:00+01:00", "2027-03-14T07:00:00+01:00", 45, "EUR", "12go")
    refused = [], SourceReport("12go", S.BLOCKED, "refused", [], 0, 1, 1.0, retry_after="2026-01-01T00:00:00+00:00")
    first = arriving({"tutu": answered("tutu", early), "12go": refused})
    asked = []

    async def second(query, sources, ctx, rates, currency, arrived=None, **kwargs):
        asked.extend(s.name for s in sources)
        return await arriving({"12go": answered("12go", late)})(query, sources, ctx, rates, currency, arrived)

    searches = fake_searches(app, ground=first)
    tools = Tools(app, searches)
    found = await tools.search_ground("Prague", "Vienna", "2027-03-13", sources=["tutu", "12go"])
    before = found["sources"][0]["searched_at"]
    searches.kinds["ground"] = replace(searches.kinds["ground"], search=second)
    again = await tools.resume_search(found["search_id"])
    assert asked == ["12go"], "only the source that did not answer"
    assert again["search_id"] == found["search_id"] and again["resumed"]["asked_again"] == ["12go"]
    assert [r["status"] for r in again["sources"]] == ["ok", "ok"] and again["shown"]["of"] == 2
    assert again["sources"][0]["searched_at"] == before, "a source not asked again keeps its age"
    assert [n for n in again["report"]["limits"] if "source selection" in n] == ["source selection: tutu, 12go"]
    assert app.results.get(found["search_id"]).result["sources"][1]["status"] == "ok", "kept under the same id"
    nothing = await tools.resume_search(found["search_id"])
    assert nothing["resumed"]["asked_again"] == []


async def test_resume_waits_for_retry_after_and_asks_first_when_that_is_long(app):
    from datetime import timedelta

    ahead = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds")
    throttled = [], SourceReport("12go", Status.THROTTLED, "budget spent", [], 0, 0, 0.0, retry_after=ahead)
    searches = fake_searches(app, ground=arriving({"tutu": answered("tutu"), "12go": throttled}))
    tools = Tools(app, searches)
    found = await tools.search_ground("Prague", "Vienna", "2027-03-13", sources=["tutu", "12go"])
    plan = searches.resumption(found["search_id"])
    assert plan.again == ["12go"] and 3500 < plan.wait <= 3600
    asked = await tools.resume_search(found["search_id"])
    assert asked["needs_confirmation"] is True and asked["estimate_minutes"] == 60
    assert "12go may be asked again only from" in asked["message"]


async def test_resume_counts_the_wait_against_the_time_the_call_has(app, monkeypatch):
    from datetime import timedelta

    slept, given = [], []

    async def sleep(seconds):
        slept.append(seconds)

    async def answering(query, sources, ctx, rates, currency, arrived=None, within=None, **kwargs):
        given.append(within)
        return await arriving({"12go": answered("12go")})(query, sources, ctx, rates, currency, arrived)

    async def resumed(seconds, **kwargs):
        ahead = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
        rests = [], SourceReport("12go", Status.THROTTLED, "budget spent", [], 0, 0, 0.0, retry_after=ahead)
        searches = fake_searches(app, ground=arriving({"tutu": answered("tutu"), "12go": rests}))
        searches.within = 500.0
        found = await Tools(app, searches).search_ground(
            "Prague", "Vienna", "2027-03-13", sources=["tutu", "12go"], refresh=True
        )
        searches.kinds["ground"] = replace(searches.kinds["ground"], search=answering)
        return await Tools(app, searches).resume_search(found["search_id"], **kwargs)

    monkeypatch.setattr("travelops.searches.asyncio.sleep", sleep)
    for confirm in (False, True):
        late = await resumed(3600, confirm=confirm)
        assert late["resumed"]["asked_again"] == [] and list(late["resumed"]["not_yet"]) == ["12go"]
        assert "longer than this call may wait" in late["resumed"]["note"] and not slept and not given
    soon = await resumed(200)
    assert soon["resumed"]["asked_again"] == ["12go"]
    assert 195 < slept[0] <= 200 and given[0] == pytest.approx(500 - slept[0], abs=1)


async def test_another_process_searching_on_the_same_data_shares_the_budgets(app, tmp_path):
    import json
    import os

    running = tmp_path / "data" / "running"
    running.mkdir(parents=True)
    (running / "other.json").write_text(json.dumps({"pid": os.getppid(), "started": "now", "what": "flights search"}))
    (running / "gone.json").write_text(json.dumps({"pid": 2**22 + 12345, "started": "then", "what": "stays search"}))
    tools = Tools(app, fake_searches(app, ground=rides))
    found = await tools.search_ground("Prague", "Vienna", "2027-03-13")
    assert "shared" in found["shared_budgets"] and f"pid {os.getppid()}" in found["shared_budgets"]
    assert not (running / "gone.json").exists(), "a dead process's file is cleared"
    assert [p.name for p in running.iterdir()] == ["other.json"], "this search's own file is gone when it ends"


def test_a_resumed_stay_search_keeps_what_compare_stays_found():
    from travelops.searches import kept_lookups

    def rate(source, amount):
        return {"source": source, "seller": source, "total": {"amount": str(amount), "currency": "EUR"}}

    stay = {"source": "booking", "source_id": "1"}
    before = {
        "cards": [
            {
                "stay": stay,
                "listed_on": [
                    {"source": "booking", "source_id": "1"},
                    {"source": "airbnb", "source_id": "9", "matched": "name"},
                ],
                "rates": [rate("booking", 300), rate("airbnb", 250)],
            }
        ]
    }
    after = {
        "cards": [
            {
                "stay": dict(stay),
                "listed_on": [{"source": "booking", "source_id": "1"}],
                "rates": [rate("booking", 290)],
            }
        ]
    }
    kept_lookups(before, after, "EUR")
    (card,) = after["cards"]
    assert [r["source"] for r in card["rates"]] == ["airbnb", "booking"] and card["rates"][1]["total"][
        "amount"
    ] == "290"
    assert {e["source"] for e in card["listed_on"]} == {"booking", "airbnb"}


def hotel(ident, total, source="booking"):
    from travelops.core.stays import Rate, Stay, StayOffer

    link = Link(f"https://{source}.example/{ident}", "property")
    return StayOffer(
        Stay(source, ident, f"Hotel {ident}", "hotel", None, None, 9.0, 100),
        Rate(Money(total, "EUR"), source, source, link, SEEN),
    )


async def test_resume_reads_on_from_the_price_a_source_stopped_at_and_adds_to_what_it_had(app):
    from travelops.search import assemble_stays

    def part(offers, **coverage):
        cover = {"read": len(offers), "counted": None, "ceiling_eur": 300.0, "complete": False, "why": None, **coverage}
        return offers, SourceReport("booking", Status.OK, "", [], len(offers), 3, 1.0, coverage=cover)

    parts = [
        part([hotel("a", 100), hotel("b", 150)], counted=4, why="budget", reached_eur=147.0),
        ([], SourceReport("booking", Status.FAILED, "HTTP 502", [], 0, 1, 1.0)),
        part([hotel("b", 149), hotel("c", 200), hotel("d", 250)], counted=3, complete=True),
    ]
    asked = []

    async def search(query, sources, ctx, rates, currency, arrived=None, **kwargs):
        asked.append(query.starts)
        found = [parts[len(asked) - 1]]
        arrived("booking", *found[0])
        return assemble_stays(query, found, rates, currency)

    tools = Tools(app, fake_searches(app, stays=search))
    found = await tools.search_stays("Lisbon", "2027-03-13", "2027-03-15", sources=["booking"], max_total=300)
    assert found["coverage"][0]["everything_under_eur"] == 147
    failed = await tools.resume_search(found["search_id"])
    assert failed["shown"]["of"] == 2 and failed["coverage"][0]["everything_under_eur"] == 147, "nothing is lost"
    assert any("reading on from 147 EUR failed" in limit for limit in failed["report"]["limits"])
    whole = await tools.resume_search(found["search_id"])
    assert asked == [(), (("booking", 147.0),), (("booking", 147.0),)]
    assert whole["resumed"]["went_on_from_eur"] == {"booking": 147.0}
    line = whole["coverage"][0]
    assert line["everything_read"] and (line["read"], line["site_counts"]) == (4, 4) and whole["shown"]["of"] == 4
    assert [c["rates"][0]["total"]["amount"] for c in whole["cards"]][:2] == ["100", "149"], "the newer price stands"
    done = await tools.resume_search(found["search_id"])
    assert done["resumed"]["asked_again"] == [] and len(asked) == 3


async def test_a_rest_the_human_ended_is_not_waited_out(app):
    from travelops.search import assemble_stays

    answers = [
        ([], SourceReport("tripcom", Status.BLOCKED, "resting", [], 0, 0, 0.0, retry_after="2999-01-01T00:00:00+00:00")),
        ([hotel("a", 100, "tripcom")], SourceReport("tripcom", Status.OK, "", [], 1, 1, 1.0)),
    ]

    async def search(query, sources, ctx, rates, currency, arrived=None, **kwargs):
        found = [answers.pop(0)]
        arrived("tripcom", *found[0])
        return assemble_stays(query, found, rates, currency)

    tools = Tools(app, fake_searches(app, stays=search))
    found = await tools.search_stays("Lisbon", "2027-03-13", "2027-03-15", sources=["tripcom"])
    again = await tools.resume_search(found["search_id"])
    assert again["sources"][0]["status"] == "ok" and again["shown"]["of"] == 1
