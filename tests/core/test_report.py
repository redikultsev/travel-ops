from travelops.core.report import SourceReport, Status, combine


def test_combine_keeps_success_and_lists_failed_dates():
    a = SourceReport("tutu", Status.OK, offers=10, requests=3, seconds=2.0)
    b = SourceReport("tutu", Status.TIMEOUT, reason="no answer in 120 s", notes=["2026-11-16"], requests=1)
    merged = combine([a, b])
    assert merged.status is Status.OK and merged.offers == 10 and merged.requests == 4
    assert "failed for 2026-11-16: no answer in 120 s" in merged.notes


def test_combine_all_failed_keeps_first_reason():
    a = SourceReport("x", Status.BLOCKED, reason="anti-bot did not let us in")
    b = SourceReport("x", Status.BLOCKED, reason="anti-bot did not let us in")
    assert combine([a, b]).reason == "anti-bot did not let us in"


def test_the_brief_says_who_answered_who_did_not_and_where_the_answer_is_narrow():
    from travelops.core.report import brief

    reports = [
        {
            "source": "tutu",
            "status": "ok",
            "reason": "",
            "notes": ["LJU-SPU: results truncated: 30 of 62 itineraries", "resolved from: LJU to Любляна"],
        },
        {
            "source": "onetwotrip",
            "status": "ok",
            "reason": "",
            "notes": ["requested cabin: economy", "failed for LJU-ZAD: a request got no answer in 30 s"],
        },
        {"source": "kupibilet", "status": "empty", "reason": "", "notes": []},
        {"source": "booking", "status": "blocked", "reason": "Booking WAF refused the address", "notes": []},
    ]
    assert brief(reports) == {
        "ok": ["tutu", "onetwotrip"],
        "empty": ["kupibilet"],
        "problems": [{"source": "booking", "status": "blocked", "reason": "Booking WAF refused the address"}],
        "limits": [
            "tutu: LJU-SPU: results truncated: 30 of 62 itineraries",
            "onetwotrip: failed for LJU-ZAD: a request got no answer in 30 s",
        ],
    }


def test_a_limit_repeated_for_every_date_is_said_once():
    from travelops.core.report import brief

    notes = [
        f"{day} LJU-SPU: results truncated: 30 of {n} itineraries"
        for day, n in (("2026-10-21", 64), ("2026-10-22", 57))
    ]
    notes += ["2026-10-21 LJU-ZAD: results truncated: 30 of 112 itineraries", "resolved from: LJU to Любляна"]
    out = brief([{"source": "tutu", "status": "ok", "reason": "", "notes": notes}])
    assert out["limits"] == [
        "tutu: 2026-10-21 LJU-SPU: results truncated: 30 of 64 itineraries (and 2 more dates or routes like it)"
    ]


def test_a_refusal_repeated_for_every_route_is_said_once():
    from travelops.core.report import brief

    notes = [f"failed for LJU-{code}: party pricing is verified only for one adult" for code in ("LIS", "CAT")]
    out = brief([{"source": "kupibilet", "status": "not_configured", "reason": "x", "notes": notes}])
    assert out["limits"] == [
        "kupibilet: failed for LJU-LIS: party pricing is verified only for one adult (and 1 more dates or routes like it)"
    ]


def test_nothing_found_where_a_run_failed_is_that_failure_not_an_empty_answer():
    empty = SourceReport("tutu", Status.EMPTY, "", ["LJU-VRL: no offers"], 0, 1, 1.0)
    hung = SourceReport("tutu", Status.TIMEOUT, "a request got no answer in 30 s", ["LJU-OPO"], 0, 1, 30.0)
    out = combine([empty, hung])
    assert out.status is Status.TIMEOUT and out.reason == "a request got no answer in 30 s"
    assert out.notes == ["LJU-VRL: no offers", "failed for LJU-OPO: a request got no answer in 30 s"]
    found = SourceReport("tutu", Status.OK, "", [], 5, 1, 1.0)
    assert combine([found, hung]).status is Status.OK


def test_a_network_that_is_down_is_said_once_and_retry_times_are_kept():
    from travelops.core.report import brief

    lost = [{"source": n, "status": "unreachable", "reason": "no connection", "notes": []} for n in ("a", "b", "c")]
    resting = {"source": "d", "status": "blocked", "reason": "resting", "notes": [], "retry_after": "2026-10-26T12:00:00+00:00"}
    out = brief([*lost, resting])
    assert out["network"].startswith("3 of 4 sources could not connect (a, b, c)")
    assert out["problems"][-1]["retry_after"] == "2026-10-26T12:00:00+00:00"
    assert "network" not in brief([lost[0], resting, {"source": "e", "status": "ok", "reason": "", "notes": []}])


def test_combined_runs_can_be_retried_once_the_last_of_them_can():
    a = SourceReport("x", Status.THROTTLED, "budget", retry_after="2026-10-26T10:00:00+00:00")
    b = SourceReport("x", Status.THROTTLED, "budget", retry_after="2026-10-26T10:20:00+00:00")
    assert combine([a, b]).retry_after == "2026-10-26T10:20:00+00:00"


def test_a_stay_source_that_read_only_the_start_of_its_list_says_so():
    from travelops.core.report import brief

    # Notes as kept with searches already made (tests/fixtures/searches/lakeford-2027-06-05.json).
    kept = {
        "trivago": "101 stays from 6 lists of up to 25 (as ranked, then one per star class); trivago gives no total "
        "and no further pages",
        "tripcom": "122 stays from 10 pages of the list as Trip.com ranks it (it gives no total); a search scrolls 12 "
        "times at most",
        "googlehotels": "81 hotels from 5 answers of about 18 (by price, then one per hotel class from 2 to 5 stars); "
        "Google gives no further pages",
    }
    out = brief([{"source": s, "status": "ok", "reason": "", "notes": [n]} for s, n in kept.items()])
    assert out["limits"] == [f"{s}: {n}" for s, n in kept.items()]
