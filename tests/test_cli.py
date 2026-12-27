import json
from datetime import date
import pytest
from travelops import cli
from travelops.app import build
from travelops.kinds import KINDS
from travelops.search import FlightSearch
from tests.fakes import fake_searches


def test_arguments_and_sources_validation():
    args = cli.parser().parse_args(["flights", "LJU", "MOW", "2026-11-14", "--sources", "tutu,onetwotrip"])
    assert args.depart == date(2026, 11, 14) and args.sources == ["tutu", "onetwotrip"]
    with pytest.raises(ValueError, match="known sources"):
        KINDS["flights"].sources(["missing"])
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["flights", "LJU", "MOW", "bad-date"])


async def test_json_yes_and_profile_defaults(tmp_path, monkeypatch, capsys):
    (tmp_path / "profile.yml").write_text("travellers: {adults: 2}\ncabin: business\n")
    app = build(tmp_path, None)
    monkeypatch.setattr(cli, "build", lambda *args: app)

    async def search(query, sources, ctx, rates, currency, **kwargs):
        assert query.adults == 2 and query.cabin == "business"
        return FlightSearch(query, currency, [], [])

    monkeypatch.setattr(cli, "Searches", lambda app: fake_searches(app, flights=search, estimate=lambda *a: 400))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *args: pytest.fail("must not prompt with --yes"))
    args = cli.parser().parse_args(["flights", "LJU", "MOW", "2026-11-14", "--json", "--yes"])
    assert await cli.execute(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["query"]["adults"] == 2 and payload["sources"] == []
    assert payload["search_id"].startswith("f"), "kept in memory, so an agent can refine it"


async def test_sources_reset_calls_limiter(tmp_path, monkeypatch, capsys):
    app = build(tmp_path, None)
    app.limiter.blocked("tutu")
    monkeypatch.setattr(cli, "build", lambda *args: app)
    args = cli.parser().parse_args(["sources", "--reset", "tutu"])
    assert await cli.execute(args) == 0
    assert "Reset tutu" in capsys.readouterr().out


async def test_invalid_return_rejected_before_search(tmp_path, monkeypatch):
    app = build(tmp_path, None)
    monkeypatch.setattr(cli, "build", lambda *args: app)
    args = cli.parser().parse_args(["flights", "LJU", "MOW", "2026-11-14", "--return", "2026-11-01"])
    with pytest.raises(ValueError, match="return"):
        await cli.execute(args)


async def test_declining_long_search_does_not_load_rates_or_search(tmp_path, monkeypatch):
    app = build(tmp_path, None)
    monkeypatch.setattr(cli, "build", lambda *args: app)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *args: "no")

    async def unexpected(*args, **kwargs):
        pytest.fail("declined search must not run")

    monkeypatch.setattr(
        cli, "Searches", lambda app: fake_searches(app, flights=unexpected, load=unexpected, estimate=lambda *a: 400)
    )
    args = cli.parser().parse_args(["flights", "LJU", "MOW", "2026-11-14"])
    assert await cli.execute(args) == 0 and app.closed


def test_mcp_over_http_is_asked_for():
    assert cli.parser().parse_args(["mcp"]).http is False, "standard input and output stay the default"
    args = cli.parser().parse_args(["mcp", "--http", "--host", "0.0.0.0"])
    assert (args.http, args.host, args.port) == (True, "0.0.0.0", 8765)
    assert args.answer_within == cli.ANSWER_WITHIN < 600, "inside the ten minutes a client gives one call"


def ground_args(*more):
    return cli.parser().parse_args(["ground", "Prague", "Vienna", "2027-03-13", "--yes", *more])


@pytest.fixture
def ground(tmp_path, monkeypatch):
    """An app whose ground searches answer with four rides, as tests/test_searches.py has them."""
    from tests.test_searches import rides

    # Every command closes its app: the next one opens the same data directory again.
    monkeypatch.setattr(cli, "build", lambda *args: build(tmp_path, None))
    monkeypatch.setattr(cli, "Searches", lambda app: fake_searches(app, ground=rides))


def test_an_empty_date_or_two_in_one_word_is_said_loudly(capsys):
    for bad in ("", "2027-03-13 2027-03-15"):
        with pytest.raises(SystemExit):
            cli.parser().parse_args(["flights", "AMS", "MAD", "2027-03-13", "--return", bad])
        assert "is not a date: write YYYY-MM-DD" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["stays", "Lisbon", "2027-03-13", "2027-03-15", "--out", " "])


async def test_out_writes_the_whole_json_and_json_shows_a_limit(ground, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "JSON_LIMIT", 2)
    target = tmp_path / "results" / "ground.json"
    assert await cli.execute(ground_args("--out", str(target))) == 0
    written = json.loads(target.read_text())
    assert written["shown"]["cards"] == 2 and written["shown"]["of"] == 4, "a limit by default"
    line = capsys.readouterr().out
    assert line.startswith(written["search_id"]) and "4 cards, cheapest 30.0 EUR (12go)" in line and str(target) in line
    assert [p.name for p in target.parent.iterdir()] == ["ground.json"], "no temporary file left"
    assert await cli.execute(ground_args("--json", "--limit", "all")) == 0
    assert json.loads(capsys.readouterr().out)["shown"]["cards"] == 4


def test_a_failed_write_leaves_the_old_file_whole(tmp_path):
    target = tmp_path / "out.json"
    cli.write_atomic(target, {"kept": True})
    with pytest.raises(TypeError):
        cli.write_atomic(target, {"broken": object()})
    assert json.loads(target.read_text()) == {"kept": True} and [p.name for p in tmp_path.iterdir()] == ["out.json"]


def test_the_wait_is_said_in_minutes_with_a_clock_time_and_its_source():
    line = cli.wait_line(6785, {"google": 6785, "aviasales": 300, "tutu": 0})
    assert "about 114 min of request spacing" in line and "done by about" in line and "UTC" in line
    assert "google sets it (114 min); next is aviasales (5 min)" in line
    assert "no request spacing" in cli.wait_line(0, {})


async def test_refine_from_the_command_line_with_flags_or_json(ground, capsys):
    assert await cli.execute(ground_args("--json")) == 0
    ident = json.loads(capsys.readouterr().out)["search_id"]
    args, extra = cli.parser().parse_known_args(["refine", ident, "--modes", "bus", "--max-price=40", "--limit", "5"])
    args.extra = extra
    assert await cli.execute(args) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["search_id"] == ident and [c["rides"][0]["departs"][11:16] for c in view["cards"]] == ["08:00"]
    args, extra = cli.parser().parse_known_args(["refine", ident, "--filters", '{"sort": "departure"}'])
    args.extra = extra
    assert await cli.execute(args) == 0
    assert json.loads(capsys.readouterr().out)["shown"]["sorted_by"] == "departure"
    args, extra = cli.parser().parse_known_args(["refine", ident, "--max-stops", "0"])
    args.extra = extra
    with pytest.raises(ValueError, match="not a filter"):
        await cli.execute(args)


def test_refine_flags_are_read_by_the_tool_types():
    from travelops.mcp import Tools

    words = ["--max-stops", "0", "--checked-bag", "--airlines", "TK,PC", "--sort=duration", "--max-price", "120.5"]
    assert cli.flag_filters(Tools.refine_flights, words) == {
        "max_stops": 0,
        "checked_bag": True,
        "airlines": ["TK", "PC"],
        "sort": "duration",
        "max_price": 120.5,
    }
    with pytest.raises(ValueError, match="not a int"):
        cli.flag_filters(Tools.refine_flights, ["--max-stops", "none"])


async def test_a_signal_mid_search_writes_what_arrived_marked_partial(tmp_path, monkeypatch, capsys):
    import asyncio
    import os
    import signal

    from tests.test_searches import answered, ride

    app = build(tmp_path, None)
    monkeypatch.setattr(cli, "build", lambda *args: app)
    bus = ride("bus", "2027-03-13T08:00:00+01:00", "2027-03-13T16:30:00+01:00", 30, "EUR", "tutu")

    async def slow(query, sources, ctx, rates, currency, arrived=None, **kwargs):
        arrived("tutu", *answered("tutu", bus))
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(30)

    monkeypatch.setattr(cli, "Searches", lambda app: fake_searches(app, ground=slow))
    target = tmp_path / "partial.json"
    code = await cli.execute(ground_args("--sources", "tutu,12go", "--out", str(target)))
    assert code == 143
    written = json.loads(target.read_text())
    assert written["partial"].startswith("PARTIAL: stopped by SIGTERM") and written["unfinished"] == ["12go"]
    assert [r["status"] for r in written["sources"]] == ["ok", "unfinished"] and written["shown"]["of"] == 1
    assert "PARTIAL" in capsys.readouterr().out
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL, "the handlers are taken away again"


async def test_batch_checks_every_entry_before_the_first_search(ground, tmp_path, monkeypatch):
    async def unexpected(*args, **kwargs):
        pytest.fail("nothing is searched when an entry is wrong")

    monkeypatch.setattr(cli, "Searches", lambda app: fake_searches(app, ground=unexpected))
    plan = tmp_path / "batch.yml"
    plan.write_text(
        "- {kind: ground, arguments: {origin: Prague, destination: Vienna, depart: 2027-03-13}, out: a.json}\n"
        "- {kind: ground, arguments: {origin: Prague, destination: Vienna, depart: ''}, out: b.json}\n"
    )
    with pytest.raises(ValueError, match="batch.yml, search 2: depart: '' is not a date"):
        await cli.execute(cli.parser().parse_args(["batch", str(plan), "--yes"]))
    plan.write_text(
        '[{"kind": "ground", "arguments": {"origin": "Prague", "destination": "Vienna", "depart": "2027-03-13"},'
        ' "out": "a.json"}, {"kind": "ground", "arguments": {"origin": "Prague", "destination": "Vienna",'
        ' "depart": "2027-03-14"}, "out": "a.json"}]'
    )
    with pytest.raises(ValueError, match="search 2: .*out file of an earlier search"):
        await cli.execute(cli.parser().parse_args(["batch", str(plan), "--yes"]))


async def test_batch_runs_one_after_another_and_writes_each(ground, tmp_path, capsys):
    plan = tmp_path / "batch.yml"
    plan.write_text(
        "- kind: ground\n  arguments: {origin: Prague, destination: Vienna, depart: 2027-03-13}\n"
        "  out: out/first.json\n  limit: 1\n"
        "- kind: ground\n  arguments: {origin: Prague, destination: Vienna, depart: 2027-03-14, modes: [bus]}\n"
        "  out: out/second.json\n"
    )
    assert await cli.execute(cli.parser().parse_args(["batch", str(plan), "--yes"])) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("[1/2] ground → ") and "first.json: g" in lines[0] and "4 cards" in lines[0]
    assert lines[1].startswith("[2/2] ground → ")
    first = json.loads((tmp_path / "out" / "first.json").read_text())
    assert first["shown"]["cards"] == 1 and first["query"]["depart"] == "2027-03-13"
    assert json.loads((tmp_path / "out" / "second.json").read_text())["query"]["depart"] == "2027-03-14"


async def test_resume_from_the_command_line(tmp_path, monkeypatch, capsys):
    from travelops.core.report import SourceReport, Status
    from tests.test_searches import answered, arriving, ride

    monkeypatch.setattr(cli, "build", lambda *args: build(tmp_path, None))
    late = ride("bus", "2027-03-13T22:00:00+01:00", "2027-03-14T07:00:00+01:00", 45, "EUR", "12go")
    timed_out = [], SourceReport("12go", Status.TIMEOUT, "no answer in 120 s", [], 0, 1, 120.0)
    answers = {"tutu": answered("tutu"), "12go": timed_out}
    monkeypatch.setattr(cli, "Searches", lambda app: fake_searches(app, ground=arriving(answers)))
    assert await cli.execute(ground_args("--sources", "tutu,12go", "--json")) == 0
    ident = json.loads(capsys.readouterr().out)["search_id"]
    answers["12go"] = answered("12go", late)
    assert await cli.execute(cli.parser().parse_args(["resume", ident, "--json", "--yes"])) == 0
    out = capsys.readouterr()
    resumed = json.loads(out.out)
    assert "Asking again: 12go" in out.err and resumed["search_id"] == ident
    assert resumed["resumed"]["asked_again"] == ["12go"] and resumed["shown"]["of"] == 1


def test_commands_find_their_home_from_any_folder_and_refuse_stray_arguments(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRAVELOPS_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["refine", "fmissing1"]) == 2 and "no search 'fmissing1'" in capsys.readouterr().err
    assert (tmp_path / "home" / "data" / "results.sqlite").exists() and not (tmp_path / "data").exists()
    with pytest.raises(SystemExit):
        cli.main(["flights", "AMS", "MAD", "2027-03-13", "--max-stops", "0"])
