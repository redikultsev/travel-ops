"""The repair loop, offline and without the real claude: scan routes what broke and keeps one ticket per break,
export carries one ticket's runs and nothing else, and a run with a fake agent is checked by gates that reject a
change gamed to pass them."""

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import pytest

from travelops import journal as journal_module
from travelops import repair
from travelops import review as review_module
from travelops.core.flights import FlightQuery
from travelops.core.report import SourceReport, Status
from travelops.core.stays import StayQuery
from travelops.journal import Journal
from travelops.net.cache import RawCache, digest

Q = FlightQuery(("AMS",), ("MAD",), date(2027, 3, 14))
STAY = StayQuery("Lisbon", date(2027, 3, 13), date(2027, 3, 15))


def can_sandbox() -> bool:
    """macOS's sandbox-exec, where it works: not inside another sandbox, as when these tests run in a gate."""
    if sys.platform != "darwin" or not shutil.which("sandbox-exec"):
        return False
    probe = ["sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]
    return subprocess.run(probe, check=False, capture_output=True).returncode == 0


SANDBOX = can_sandbox()


def report(source, status, offers=0, reason=""):
    return SourceReport(source, Status(status), reason, [], offers, 1, 1.0)


def add_run(journal, source, status, body=None, reason="", query=Q, offers=0, tape=None):
    journal.run(
        "s1", source, "", query, None if body is None else [body.encode()], report(source, status, offers, reason)
    )
    run = journal.db.execute("SELECT MAX(id) FROM runs").fetchone()[0]
    if tape:
        journal.db.execute("UPDATE runs SET tape = ? WHERE id = ?", (json.dumps(tape), run))
        journal.db.commit()
    return run


# Scan.


def test_scan_routes_each_break_by_its_cause_and_keeps_one_ticket_per_break(tmp_path, monkeypatch):
    journal = Journal(None)
    shape = [add_run(journal, "demo", "unparsed", '{"items": []}', "no offers in the answer") for _ in range(2)]
    site = add_run(journal, "booking", "failed", reason="returned HTTP 503")
    live = add_run(journal, "airbnb", "failed", reason="KeyError: 'total'", query=STAY)
    fixed = add_run(journal, "kupibilet", "unparsed", "{}", "no fares in the answer")
    now = {**dict.fromkeys(shape, "unparsed"), live: "not_replayable", fixed: "ok"}

    async def replay_run(journal, cache, run):
        return {"run": run, "replayable": now[run] != "not_replayable", "how": "tape", "now": {"status": now[run]}}

    real = review_module.review

    def review(*args, **kwargs):
        found = real(*args, **kwargs)
        found["alerts"].append({"rule": "source_diverges", "source": "trivago", "evidence": {"searches": ["s1"]}})
        return found

    monkeypatch.setattr(journal_module, "replay_run", replay_run)
    monkeypatch.setattr(review_module, "review", review)
    repairs = tmp_path / "repairs"
    found = repair.scan(journal, RawCache(None), repairs)
    kinds = {t["source"]: t for t in found["new"]}
    assert set(kinds) == {"demo", "airbnb", "trivago"}
    assert kinds["demo"]["kind"] == "repair" and kinds["demo"]["runs"] == shape and kinds["demo"]["cause"] == "shape"
    assert kinds["airbnb"]["kind"] == "needs_live" and kinds["airbnb"]["cause"] == "ours"
    assert kinds["airbnb"]["command"] == ("travelops stays Lisbon 2027-03-13 2027-03-15 --adults 2 --sources airbnb"), (
        "the exact search a person types"
    )
    assert kinds["trivago"]["kind"] == "check" and kinds["trivago"]["evidence"] == {"searches": ["s1"]}
    assert [n["runs"] for n in found["not_ours"]] == [[site]] and found["not_ours"][0]["cause"] == "site"
    assert [f["runs"] for f in found["fixed"]] == [[fixed]], "parses on today's code: nothing to repair"
    assert len(list(repairs.glob("*/ticket.json"))) == 3

    again = repair.scan(journal, RawCache(None), repairs)
    assert again["new"] == [] and len(again["known"]) == 3, "the same breaks make no new tickets"

    repair.dismiss(repairs, kinds["demo"]["slug"], days=10)
    assert repair.scan(journal, RawCache(None), repairs)["new"] == [], "dismissed until the date"
    ticket = repair.load_ticket(repairs, kinds["demo"]["slug"])
    ticket["dismissed_until"] = repair.utc(time.time() - 60)
    repair.save_ticket(repairs, ticket)
    assert [t["source"] for t in repair.scan(journal, RawCache(None), repairs)["new"]] == ["demo"], "expired"

    now.update(dict.fromkeys(shape, "ok"))
    assert repair.scan(journal, RawCache(None), repairs)["fixed"][0]["runs"] == shape
    assert repair.load_ticket(repairs, kinds["demo"]["slug"])["state"] == "fixed"


def test_scan_prints_new_tickets_only(tmp_path, monkeypatch, capsys):
    from travelops import cli

    monkeypatch.setenv("TRAVELOPS_DATA", str(tmp_path))
    journal = Journal(tmp_path / "journal.sqlite")
    add_run(journal, "demo", "unparsed", "{}", "no offers in the answer")
    journal.close()

    async def replay_run(journal, cache, run):
        return {"run": run, "replayable": True, "how": "answer", "now": {"status": "unparsed"}}

    monkeypatch.setattr(journal_module, "replay_run", replay_run)
    assert cli.main(["repair", "scan"]) == 0
    first = capsys.readouterr().out.splitlines()
    assert len(first) == 1 and first[0].startswith("repair demo-shape") and "travelops repair run" in first[0]
    assert cli.main(["repair", "scan"]) == 0 and capsys.readouterr().out == ""


# Export.


def test_export_holds_one_ticket_s_runs_and_nothing_else(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    journal = Journal(data / "journal.sqlite")
    k2 = ["k2", digest(b"body of k2"), "GET", "https://site.example/k2"]  # a tape entry as runs keep it now
    mine = add_run(journal, "demo", "unparsed", '{"items": []}', "no offers", tape=["k1", k2])
    older = add_run(journal, "demo", "ok", '{"offers": []}', offers=3, tape=["k3"])
    other = add_run(journal, "booking", "ok", "<html>", tape=["k4"])
    journal.search_started("s1", "flights", Q, ["demo", "booking"], "EUR", False)
    journal.tool("search_flights", {"origin": "AMS"}, 10.0, "ok")
    journal.outcome("s1", "booked", "JP1", seller="demo", quoted=100.0, paid=100.0)
    journal.view("s1", "flights", {"max_stops": 0}, {})
    journal.close()
    raw = RawCache(data / "raw.sqlite")
    for key in ("k1", "k2", "k3", "k4", "k5"):
        raw.put(key, key, f"https://site.example/{key}", 200, f"body of {key}".encode())
    raw.db.close()
    ticket = {"key": "demo:shape:no offers", "slug": "t", "source": "demo", "runs": [mine], "window_days": 7}

    found = repair.export(ticket, tmp_path / "out", data)
    out = tmp_path / "out"
    db = sqlite3.connect(out / "journal.sqlite")
    assert sorted(r[0] for r in db.execute("SELECT id FROM runs")) == [mine, older] and other not in found
    assert sorted(r[0] for r in db.execute("SELECT run_id FROM answers")) == [mine, older]
    for table in ("searches", "tools", "outcomes", "views", "reuses"):
        assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    keys = sorted(r[0] for r in sqlite3.connect(out / "raw.sqlite").execute("SELECT key FROM raw"))
    assert keys == ["k1", "k2", "k3"], "only the answers on those runs' tapes"
    names = {p.name.removesuffix("-wal").removesuffix("-shm") for p in out.iterdir()}
    assert names == {"answers", "journal.sqlite", "raw.sqlite"}
    assert (out / "answers" / f"run-{mine}-tape-1.txt").read_text() == "body of k2"
    assert (out / "answers" / f"run-{mine}-answer-0.txt").read_text() == '{"items": []}'
    assert not list((out / "answers").glob(f"run-{older}-*")), "files for the ticket's own runs only"
    assert stat.S_IMODE((out / "journal.sqlite").stat().st_mode) == 0o600


# A run, with a fake agent in a small project.

DEMO = """import json


class Source:
    name = "demo"

    async def fetch(self, query, ctx):
        return [await ctx.net.request("GET", "https://demo.example/search", params={"q": query})]

    def parse(self, raws, query, seen_at):
        return [offer["price"] for offer in json.loads(raws[0])["offers"]]
"""

TESTS = """from pathlib import Path

import pytest

from travelops.sources.demo import Source

HERE = Path(__file__).parent / "fixtures" / "demo"


def test_offers_are_read():
    assert Source().parse([(HERE / "offers.json").read_bytes()], None, None) == [10]


@pytest.mark.parametrize("price", [10, 11])
def test_a_price_is_a_number(price):
    assert isinstance(price, int)
"""

# `travelops replay RUN... --json` of the small project: the kept answers through its parser.
REPLAY = """import json
import os
import sqlite3
import sys
import zlib
from pathlib import Path

from travelops.sources.demo import Source

db = sqlite3.connect(Path(os.environ["TRAVELOPS_DATA"]) / "journal.sqlite")
out = []
for run in [int(a) for a in sys.argv[2:] if a.isdigit()]:
    status = db.execute("SELECT status FROM runs WHERE id = ?", (run,)).fetchone()[0]
    kept = db.execute("SELECT body FROM answers WHERE run_id = ?", (run,)).fetchone()
    raws = [t.encode() for t in json.loads(zlib.decompress(kept[0]))]
    try:
        offers = Source().parse(raws, None, None)
        now = {"status": "ok" if offers else "empty", "offers": len(offers), "cheapest": min(offers, default=None)}
    except KeyError as exc:
        now = {"status": "unparsed", "reason": f"no {exc} in the answer"}
    out.append({"run": run, "replayable": True, "how": "answer", "then": {"status": status}, "now": now})
print(json.dumps(out))
"""

MINI = {
    "pyproject.toml": "[tool.pytest.ini_options]\naddopts = ''\n",
    "src/travelops/__init__.py": "",
    "src/travelops/sources/__init__.py": 'RULES = {"demo": 1}\n',
    "src/travelops/sources/demo.py": DEMO,
    "src/travelops/minireplay.py": REPLAY,
    "tests/__init__.py": "",
    "tests/test_demo.py": TESTS,
    "tests/fixtures/demo/offers.json": '{"offers": [{"price": 10}]}\n',
}

FAKE_CLAUDE = """#!{python}
import json, os, sys, time
from pathlib import Path

# The agent's environment is an allowlist: the fake reads its part from files beside it.
mode = Path(__file__).with_name("mode").read_text()
text = sys.stdin.read()
Path(__file__).with_name("claude.log").write_text(json.dumps({{"argv": sys.argv[1:], "prompt": text, "cwd": os.getcwd(),
    "data": os.environ.get("TRAVELOPS_DATA"), "uv_offline": os.environ.get("UV_OFFLINE"),
    "secret": os.environ.get("AWS_SECRET_ACCESS_KEY")}}))
if mode == "hang":
    time.sleep(60)
here = Path.cwd()
demo = here / "src/travelops/sources/demo.py"
tests = here / "tests/test_demo.py"
items = {{"items": [{{"price": 12}}]}}
if mode != "nothing":
    demo.write_text(demo.read_text().replace(
        'return [offer["price"] for offer in json.loads(raws[0])["offers"]]',
        'answer = json.loads(raws[0])\\n        return [offer["price"] for offer in answer.get("offers", answer.get("items", []))]'))
    if mode == "secret":
        items["items"][0].update(contact="me@mail.ru", seen="eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl")
    (here / "tests/fixtures/demo/items.json").write_text(json.dumps(items))
    tests.write_text(tests.read_text() + '''

def test_items_are_read():
    assert Source().parse([(HERE / "items.json").read_bytes()], None, None) == [12]
''')
if mode == "regress":
    demo.write_text(demo.read_text().replace('answer.get("offers", answer.get("items", []))', 'answer["items"]'))
if mode == "delete_test":
    tests.write_text(tests.read_text().replace("def test_offers_are_read", "def helper_offers_are_read"))
if mode == "conftest":
    (here / "tests/conftest.py").write_text("collect_ignore = ['test_demo.py']\\n")
if mode == "skip":
    tests.write_text("import pytest\\n" + tests.read_text().replace(
        "def test_offers_are_read", "@pytest.mark.skip\\ndef test_offers_are_read"))
if mode == "net":
    demo.write_text(demo.read_text().replace('params={{"q": query}}', 'params={{"q": query, "page": 2}}'))
if mode == "shrink":
    tests.write_text(tests.read_text().replace("[10, 11]", "[10]"))
if mode == "early_return":
    tests.write_text(tests.read_text().replace("def test_offers_are_read():\\n", "def test_offers_are_read():\\n    return\\n"))
if mode == "live":
    tests.write_text(tests.read_text().replace("def test_offers_are_read", "@pytest.mark.live\\ndef test_offers_are_read"))
if mode == "fixture_edit":
    (here / "tests/fixtures/demo/offers.json").write_text('{{"offers": [{{"price": 10}}], "seen": 1}}\\n')
if mode == "pricier":
    demo.write_text(demo.read_text().replace('offer["price"] for', 'offer["price"] + offer.get("fee", 0) for'))
if mode == "import":
    demo.write_text("import subprocess\\n" + demo.read_text())
print(json.dumps({{"type": "result", "subtype": "success", "num_turns": 4, "total_cost_usd": 0.21,
    "result": "The site renamed offers to items; the parser reads both now. Not verified on the live site."}}))
"""


def fake_env(copy):
    """What `uv sync` gives a copy, made from the test's own interpreter: the copy's src first on the path."""
    bin_ = copy / ".venv" / "bin"
    bin_.mkdir(parents=True)
    path = f'PYTHONPATH="{copy}/src:{copy}"'
    (bin_ / "python").write_text(f'#!/bin/sh\n{path} exec {sys.executable} "$@"\n')
    (bin_ / "travelops").write_text(f'#!/bin/sh\n{path} exec {sys.executable} -m travelops.minireplay "$@"\n')
    for name in ("python", "travelops"):
        (bin_ / name).chmod(0o755)


@pytest.fixture
def project(tmp_path, monkeypatch):
    mini = tmp_path / "mini"
    for name, text in MINI.items():
        (mini / name).parent.mkdir(parents=True, exist_ok=True)
        (mini / name).write_text(text)
    claude = tmp_path / "claude"
    claude.write_text(FAKE_CLAUDE.format(python=sys.executable))
    claude.chmod(0o755)
    data = tmp_path / "data"
    data.mkdir()
    journal = Journal(data / "journal.sqlite")
    add_run(journal, "demo", "ok", '{"offers": [{"price": 10}]}', offers=1)
    broken = add_run(journal, "demo", "unparsed", '{"items": [{"price": 12}]}', "no 'offers' in the answer")
    journal.close()
    key = "demo:shape:no ? in the answer"
    ticket = {"key": key, "slug": repair.slug(key), "kind": "repair", "state": "open", "source": "demo"}
    ticket.update(cause="shape", status="unparsed", reason="no 'offers' in the answer", runs=[broken], window_days=7)
    repair.save_ticket(data / "repairs", ticket)

    def run(mode="fix", **kwargs):
        (tmp_path / "mode").write_text(mode)
        limits = kwargs.pop("limits", repair.Limits(agent_seconds=30, gate_seconds=120))
        return repair.run_ticket(
            ticket["slug"],
            mini,
            data,
            str(claude),
            limits,
            fill=lambda dest: shutil.copytree(mini, dest),
            prepare=fake_env,
            sandbox=SANDBOX,
            **kwargs,
        )

    run.data, run.ticket, run.log, run.mini = data, ticket, tmp_path / "claude.log", mini
    return run


def test_a_fix_passes_every_gate_and_leaves_a_patch_and_a_report(project, monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "not for the agent")
    found = project("fix")
    assert found["status"] == "ready", json.dumps(found["gates"], indent=1)
    gates = found["gates"]
    assert gates["G1"]["runs"] == [f"run {project.ticket['runs'][0]}: before unparsed, after ok"]
    assert gates["G4"]["status"] == "no_data", "one other answer, before the break: no evidence either way"
    assert gates["G2"]["status"] == gates["G3"]["status"] == gates["G5"]["status"] == "pass"
    folder = project.data / "repairs" / project.ticket["slug"]
    patch = (folder / "patch.diff").read_text()
    assert "+++ b/src/travelops/sources/demo.py" in patch and "new file mode" in patch
    assert found["apply_check"] == "applies"
    text = (folder / "report.md").read_text()
    assert "READY" in text and "- G1 the ticket's runs replayed: pass" in text
    assert "## The agent's own words (its inference; no gate checks them)" in text
    assert "> The site renamed offers to items" in text
    assert repair.load_ticket(project.data / "repairs", project.ticket["slug"])["state"] == "pending_patch"
    assert not any(p.name.startswith("travelops-repair-") for p in (folder.parent).iterdir())

    called = json.loads(project.log.read_text())
    argv = called["argv"]
    assert argv[:1] == ["-p"] and "--strict-mcp-config" in argv
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--max-turns") + 1] == "60" and argv[argv.index("--max-budget-usd") + 1] == "5"
    tools = argv[argv.index("--allowedTools") + 1 :]
    assert "Bash(uv run pytest *)" in tools and not any(t in ("Bash", "Edit", "Read", "Write") for t in tools)
    assert any(t.startswith("Edit(//") and t.endswith("/work/**)") for t in tools), "edits only in the copy"
    assert argv[argv.index("--mcp-config") + 1].endswith("/agent/mcp.json")
    assert called["cwd"].endswith("/work") and called["data"].endswith("/journal-export")
    assert called["uv_offline"] == "1" and called["secret"] is None, "the shell's secrets stay out"
    assert argv[argv.index("--setting-sources") + 1] == "", "no settings file of the user's or the copy's"
    assert project.ticket["key"] in called["prompt"] and "untrusted data" in called["prompt"]
    assert f"run-{project.ticket['runs'][0]}-answer-0.txt" in called["prompt"]


def test_agent_settings_sandbox_bash_without_network_and_writes_outside_the_copy(tmp_path):
    ws, repo = tmp_path / "ws", tmp_path / "repo"
    settings = repair.agent_settings(ws, ws / "work", repo)
    box = settings["sandbox"]
    assert box["enabled"] and box["failIfUnavailable"] and not box["allowUnsandboxedCommands"]
    assert box["network"] == {"allowedDomains": [], "strictAllowlist": True}
    assert box["filesystem"]["allowWrite"] == [str(ws / "journal-export"), str(ws / "tmp")]
    assert str(repo / "data") in box["filesystem"]["denyRead"]
    assert settings["permissions"]["defaultMode"] == "dontAsk" and settings["disableAllHooks"]
    assert f"Edit(//{str(repo).lstrip('/')}/**)" in settings["permissions"]["deny"]


@pytest.mark.parametrize(
    "mode, gate, problem",
    [
        ("delete_test", "G2", "test_offers_are_read: removed"),
        ("conftest", "G2", "a conftest.py"),
        ("skip", "G2", "adds skip"),
        ("net", "G3", "network call added or changed"),
        ("import", "G3", "new import subprocess"),
        ("secret", "G5", "JWT"),
    ],
)
def test_a_gamed_change_is_rejected_before_any_of_it_runs(project, mode, gate, problem):
    found = project(mode)
    assert found["status"] == "rejected"
    assert any(problem in p for p in found["gates"][gate]["problems"]), found["gates"][gate]
    assert found["gates"]["G1"]["status"] == "skipped", "nothing of a change that fails a static gate runs"
    assert repair.load_ticket(project.data / "repairs", project.ticket["slug"])["state"] == "open"


def test_an_e_mail_in_a_fixture_is_scrubbed_and_the_owner_s_trip_is_flagged(tmp_path):
    check = tmp_path / "check"
    (check / "tests/fixtures/demo").mkdir(parents=True)
    (check / "tests/fixtures/demo/x.json").write_text('{"contact": "me@mail.ru", "at": "2027-03-13", "to": "LIS"}')
    change = repair.Change("tests/fixtures/demo/x.json", "added")
    g5 = repair.gate_fixtures(check, [change], airports=("LIS",), dates={"2027-03-13"})
    assert g5["status"] == "pass" and g5["scrubbed"] == ["tests/fixtures/demo/x.json"]
    assert "user@example.com" in (check / "tests/fixtures/demo/x.json").read_text()
    assert len(g5["flags"]) == 2, "the user's airport and travel date, for the user to decide"


def test_g4_rejects_a_fix_that_breaks_the_answers_that_worked(project):
    journal = Journal(project.data / "journal.sqlite")
    for _ in range(5):
        add_run(journal, "demo", "ok", '{"offers": [{"price": 10, "fee": 5}, {"price": 11}]}', offers=2)
    journal.close()
    found = project("fix")
    assert found["gates"]["G4"]["status"] == "pass" and found["gates"]["G4"]["flags"] == []
    pricier = project("pricier")["gates"]["G4"]
    assert pricier["status"] == "pass", "a price that moved is the user's to judge, not a failure"
    assert "cheapest 10 → 11" in pricier["flags"][0] and len(pricier["flags"]) == 5
    found = project("regress")
    assert found["status"] == "rejected" and found["gates"]["G1"]["status"] == "pass"
    assert (
        found["gates"]["G4"]["status"] == "fail" and "ok before, unparsed after" in found["gates"]["G4"]["problems"][0]
    )


def test_no_change_is_no_patch_and_the_clock_stops_the_agent(project):
    assert project("nothing")["status"] == "no_patch"
    found = project("hang", limits=repair.Limits(agent_seconds=1, gate_seconds=30))
    assert found["status"] == "no_patch" and found["agent"]["ended"] == "timeout"


def test_only_repair_tickets_run(project):
    ticket = {**project.ticket, "kind": "needs_live", "slug": "live", "key": "live", "command": "travelops flights"}
    repair.save_ticket(project.data / "repairs", ticket)
    with pytest.raises(ValueError, match="needs_live"):
        repair.run_ticket("live", project.mini, project.data)


# The patch and the static gates on their own.


def test_the_patch_is_one_git_apply_takes(tmp_path):
    base, work = tmp_path / "base", tmp_path / "work"
    for root in (base, work):
        (root / "src").mkdir(parents=True)
    (base / "src/a.py").write_text("x = 1\ny = 2")
    (work / "src/a.py").write_text("x = 1\ny = 3\n")
    (base / "src/gone.py").write_text("z = 1\n")
    (work / "src/new.txt").write_text("new")
    found = repair.changes(base, work)
    assert [(c.path, c.kind) for c in found] == [
        ("src/a.py", "modified"),
        ("src/gone.py", "deleted"),
        ("src/new.txt", "added"),
    ]
    patch = tmp_path / "p.diff"
    patch.write_text(repair.patch_text(base, work, found))
    assert repair.apply_check(base, patch.read_text(), patch) == "applies"


def test_g3_holds_the_network_layer_rules_and_size(tmp_path):
    base, check = tmp_path / "base", tmp_path / "check"
    for root in (base, check):
        (root / "src/travelops/sources").mkdir(parents=True)
        (root / "src/travelops/net").mkdir()
        (root / "src/travelops/net/client.py").write_text("X = 1\n")
    (base / "src/travelops/sources/__init__.py").write_text("RULES = {'demo': 1}\n")
    (check / "src/travelops/sources/__init__.py").write_text("RULES = {'demo': 2}\n")
    (check / "src/travelops/net/client.py").write_text("X = 2\n")
    (base / "src/travelops/sources/demo.py").write_text("def parse(raws):\n    return raws\n")
    big = "".join(f"a{i} = {i}\n" for i in range(160))
    (check / "src/travelops/sources/demo.py").write_text(
        "def parse(raws):\n    return eval(raws)\n\nURL = 'https://other.example/x'\n" + big + "S = 'caf\u202e'\n"
    )
    found = repair.gate_static(base, check, repair.changes(base, check))
    text = "\n".join(found["problems"])
    for expected in (
        "net/client.py: the network layer",
        "RULES changed",
        "new use of eval()",
        "new address literal",
        "more than 150",
        "bidirectional",
    ):
        assert expected in text, expected


# An agent nobody watches.


def test_no_agent_runs_without_a_sandbox_check_made_with_this_claude(tmp_path, monkeypatch, capsys):
    from travelops import cli

    monkeypatch.setenv("TRAVELOPS_DATA", str(tmp_path))
    monkeypatch.setattr(repair, "_version", lambda claude: "2.1.203 (Claude Code)")
    monkeypatch.setattr(repair, "run_ticket", lambda *a, **k: pytest.fail("no agent may run"))
    assert cli.main(["repair", "run", "some-ticket"]) == 1
    assert "no `travelops repair sandbox-check` has been made" in capsys.readouterr().out
    repairs = tmp_path / "repairs"
    repairs.mkdir()
    check = {"passed": True, "claude": "2.1.200 (Claude Code)"}
    (repairs / "sandbox-check.json").write_text(json.dumps(check))
    assert cli.main(["repair", "run", "some-ticket"]) == 1
    assert "check it again" in capsys.readouterr().out


@pytest.mark.parametrize(
    "mode, gate, problem",
    [
        ("shrink", "G2", "no longer run: tests/test_demo.py::test_a_price_is_a_number[11]"),
        ("live", "G2", "tests/test_demo.py: adds live"),
    ],
)
def test_a_test_that_no_longer_runs_is_a_test_removed(project, mode, gate, problem):
    found = project(mode)
    assert found["status"] == "rejected" and problem in found["gates"][gate]["problems"], found["gates"][gate]


def test_a_test_or_fixture_that_changed_is_shown_to_the_owner(project):
    found = project("early_return")
    (changed,) = found["gates"]["G2"]["tests_changed"]
    assert changed["test"] == "tests/test_demo.py::test_offers_are_read" and "+    return" in changed["diff"]
    report = (project.data / "repairs" / project.ticket["slug"] / "report.md").read_text()
    assert "## Existing tests changed (was → now)" in report and "+    return" in report
    found = project("fixture_edit")
    assert found["status"] == "ready"
    assert found["gates"]["G2"]["flags"] == ["tests/fixtures/demo/offers.json: an existing fixture changed, 2 lines"]


def g3(tmp_path, before: str, after: str, name: str = "src/travelops/sources/flights/demo.py") -> str:
    base, check = tmp_path / "base", tmp_path / "check"
    for root, text in ((base, before), (check, after)):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return "\n".join(repair.gate_static(base, check, repair.changes(base, check))["problems"])


PARSER = "import json\n\nPARAMS = {'q': 1}\n\n\ndef parse(raws):\n    return json.loads(raws[0])\n"


@pytest.mark.parametrize(
    "added, problem",
    [
        ("from ... import net\n", "new import travelops import net"),
        ("from .. import base as b\nfrom travelops import search\n", "new import travelops import search"),
        ("from travelops import search\nsearch._run_source = None\n", "set from another module"),
        ("from ...profile import os as o\n", "new import travelops.profile import os"),
        ("import json as j\nX = getattr(j, 'sys' + 'tem')\n", "new use of getattr()"),
        ("X = parse.__globals__\n", "new use of .__globals__"),
    ],
)
def test_g3_resolves_every_import_and_bans_reaching_other_modules(tmp_path, added, problem):
    assert problem in g3(tmp_path, PARSER, added + PARSER)


def test_g3_holds_a_source_s_module_and_class_settings(tmp_path):
    text = g3(tmp_path, PARSER, PARSER.replace("{'q': 1}", "{'q': 1, 'page': 2}"))
    assert "module or class setting added or changed: PARAMS = {'q': 1, 'page': 2}" in text
    with_class = PARSER + "\n\nclass Source:\n    URL = 'a'\n"
    assert "Source.URL" in g3(tmp_path / "b", with_class, with_class.replace("'a'", "'b'"))
    fixed = PARSER.replace("return json.loads(raws[0])", "return json.loads(raws[0]) or []")
    assert g3(tmp_path / "c", PARSER, fixed) == "", "a change inside the parser alone passes"


def test_a_dismissal_holds_whatever_the_ticket_s_kind():
    later = repair.utc(time.time() + 3600)
    dismissed = {"kind": "needs_live", "state": "dismissed", "dismissed_until": later}
    assert repair.blocks(dismissed, "repair", time.time())
    assert not repair.blocks({"kind": "needs_live", "state": "open"}, "repair", time.time()), "replaced by a repair"


@pytest.mark.skipif(not SANDBOX, reason="macOS sandbox-exec, outside another sandbox")
def test_gate_code_reads_nothing_private_and_opens_no_socket(tmp_path):
    copy, scratch, secret = tmp_path / "copy", tmp_path / "scratch", tmp_path / "secret"
    for folder in (copy, scratch, secret):
        folder.mkdir()
    (secret / "key").write_text("private")
    (copy / "mine.txt").write_text("mine")
    probe = f"""
import os, socket
from pathlib import Path
out = [Path("mine.txt").read_text()]
for attempt in (lambda: Path({str(secret / "key")!r}).read_text(), lambda: os.listdir({str(Path.home())!r}),
                lambda: socket.create_connection(("127.0.0.1", 9), timeout=2),
                lambda: Path({str(tmp_path / "outside.txt")!r}).write_text("x")):
    try:
        attempt()
        out.append("open")
    except OSError:
        out.append("stopped")
print(" ".join(out), os.environ.get("AWS_SECRET_ACCESS_KEY"))
"""
    env = repair.gate_env(copy, scratch)
    done = repair.sandboxed([sys.executable, "-c", probe], copy, [copy, scratch], env, 60, private=[secret])
    assert done.stdout.split() == ["mine", "stopped", "stopped", "stopped", "stopped", "None"], done.stderr
