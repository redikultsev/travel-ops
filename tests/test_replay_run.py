"""A run played again from its tape: its fetch against the answers it was served, then today's parser."""

import time
from datetime import date, datetime

from travelops.core.flights import FlightQuery
from travelops.core.money import Rates
from travelops.journal import RECORD, Journal, recorder, replay_run
from travelops.kinds import KINDS
from travelops.net.browser import BrowserSessions
from travelops.net.cache import KEEP_RAW, RawCache
from travelops.net.client import Response
from travelops.search import search_flights
from travelops.sources.base import Context, Parsed, ParseError
from tests.net.test_client import FakeNet
from tests.test_search import an_offer

Q = FlightQuery(("AMS",), ("MAD",), date(2027, 3, 14))


class Asking:
    """A source that asks twice, the second time with a fresh id, and reads the second answer."""

    name = "asking"
    fixed = False

    def max_requests(self, q):
        return 2

    async def fetch(self, q, ctx):
        await ctx.net.request(self.name, "GET", "https://site/session")
        page = await ctx.net.request(self.name, "GET", "https://site/search", params={"id": time.time_ns()})
        if page.body.startswith(b"<html>"):
            raise ParseError("the search returned a page, not a list")
        return [page.body]

    def parse(self, raws, q, seen_at):
        if not self.fixed and b"fares" in raws[0]:
            raise ParseError("no 'tickets' field")
        return Parsed([an_offer(self.name)])


class Paging(Asking):
    name = "paging"

    async def fetch(self, q, ctx):
        return await ctx.browser.search(self.name, "https://site/list", "api/list")


async def search_once(tmp_path, source, net, browser=None):
    journal = Journal(None, version="old")
    token = RECORD.set(recorder(journal, "f1"))
    try:
        ctx = Context(net=net, browser=browser, now=lambda: datetime.now().astimezone())
        await search_flights(Q, [source], ctx, Rates("EUR", {}, "d"), "EUR", timeout=5)
    finally:
        RECORD.reset(token)
    (run,) = [row[0] for row in journal.db.execute("SELECT id FROM runs")]
    return journal, run


async def test_a_broken_run_is_played_again_from_its_tape_with_a_fresh_id_in_its_request(tmp_path, monkeypatch):
    net = FakeNet(tmp_path, [Response(200, b"ok", {}, "s"), Response(200, b'{"fares": []}', {}, "q")])
    journal, run = await search_once(tmp_path, Asking(), net)
    assert journal.db.execute("SELECT status FROM runs").fetchone() == ("unparsed",)
    monkeypatch.setitem(KINDS["flights"].registry, "asking", Asking)
    again = await replay_run(journal, net.cache, run)
    assert again["how"] == "tape" and again["now"]["status"] == "unparsed" and not again["fixed"]
    monkeypatch.setattr(Asking, "fixed", True)
    again = await replay_run(journal, net.cache, run)
    assert again["now"]["status"] == "ok" and again["now"]["offers"] == 1 and again["fixed"]
    assert again["now"]["cheapest"] is not None and "link" in again["now"]["fields"]


async def test_a_run_that_broke_inside_its_fetch_is_replayable_too(tmp_path, monkeypatch):
    net = FakeNet(tmp_path, [Response(200, b"ok", {}, "s"), Response(200, b"<html>consent</html>", {}, "q")])
    journal, run = await search_once(tmp_path, Asking(), net)
    assert journal.db.execute("SELECT COUNT(*) FROM answers").fetchone() == (0,), "fetch raised: no answer kept"
    monkeypatch.setitem(KINDS["flights"].registry, "asking", Asking)
    again = await replay_run(journal, net.cache, run)
    assert again["replayable"] and again["now"]["status"] == "unparsed"
    assert "returned a page" in again["now"]["reason"]


async def test_a_browser_page_is_kept_and_played_back(tmp_path, monkeypatch):
    net = FakeNet(tmp_path, [])

    async def capture(engine, url, pattern, proxy, headless, **kw):
        return [b'{"fares": [1]}']

    browser = BrowserSessions(tmp_path, exit_="", proxy=None, capturer=capture, cache=net.cache)
    journal, run = await search_once(tmp_path, Paging(), net, browser)
    monkeypatch.setitem(KINDS["flights"].registry, "paging", Paging)
    monkeypatch.setattr(Paging, "fixed", True)
    again = await replay_run(journal, net.cache, run)
    assert again["how"] == "tape" and again["now"]["status"] == "ok" and again["fixed"]


async def test_a_tape_whose_answers_are_gone_falls_back_to_the_kept_answer_or_is_not_replayable(tmp_path, monkeypatch):
    monkeypatch.setitem(KINDS["flights"].registry, "asking", Asking)
    net = FakeNet(tmp_path, [Response(200, b"ok", {}, "s"), Response(200, b'{"fares": []}', {}, "q")])
    journal, run = await search_once(tmp_path, Asking(), net)
    net.cache.db.execute("DELETE FROM raw")
    net.cache.db.execute("DELETE FROM bodies")
    again = await replay_run(journal, net.cache, run)
    assert again["how"] == "answer" and again["now"]["status"] == "unparsed"
    net = FakeNet(tmp_path, [Response(200, b"ok", {}, "s"), Response(200, b"<html>consent</html>", {}, "q")])
    journal, run = await search_once(tmp_path, Asking(), net)
    net.cache.db.execute("DELETE FROM bodies")
    again = await replay_run(journal, net.cache, run)
    assert not again["replayable"] and again["now"]["status"] == "not_replayable"


def test_the_raw_cache_keeps_a_month_and_only_for_its_owner(tmp_path):
    now = [1_800_000_000.0]
    cache = RawCache(tmp_path / "raw.sqlite", clock=lambda: now[0])
    cache.put("old", "s", "u", 200, b"a")
    now[0] += KEEP_RAW + 1
    cache.put("new", "s", "u", 200, b"b")
    cache = RawCache(tmp_path / "raw.sqlite", clock=lambda: now[0])
    assert cache.get("old", float("inf")) is None and cache.get("new", float("inf")) is not None
    assert (tmp_path / "raw.sqlite").stat().st_mode & 0o777 == 0o600


async def test_a_tape_finds_the_answer_it_was_served_after_the_same_request_was_answered_anew(tmp_path, monkeypatch):
    net = FakeNet(tmp_path, [Response(200, b"ok", {}, "s"), Response(200, b'{"fares": []}', {}, "q")])
    journal, run = await search_once(tmp_path, Asking(), net)
    net.cache.put(RawCache.key("GET", "https://site/session", None, None), "asking", "https://site/session", 200, b"x")
    monkeypatch.setitem(KINDS["flights"].registry, "asking", Asking)
    again = await replay_run(journal, net.cache, run)
    assert again["now"]["status"] == "unparsed" and again["inexact"] == 1, "the search's fresh id: by address"


async def test_a_miss_a_source_swallowed_still_makes_the_run_not_replayable(tmp_path, monkeypatch):
    class Lenient(Asking):
        name = "lenient"

        async def fetch(self, q, ctx):
            try:
                await ctx.net.request(self.name, "GET", "https://site/extra")
            except ValueError:
                pass
            return await super().fetch(q, ctx)

    replies = [
        Response(200, b"extra", {}, "e"),
        Response(200, b"ok", {}, "s"),
        Response(200, b"<html>x</html>", {}, "q"),
    ]
    net = FakeNet(tmp_path, replies)
    journal, run = await search_once(tmp_path, Lenient(), net)
    net.cache.db.execute("DELETE FROM bodies WHERE sha IN (SELECT sha FROM raw WHERE url = 'https://site/extra')")
    net.cache.db.execute("DELETE FROM raw WHERE url = 'https://site/extra'")
    monkeypatch.setitem(KINDS["flights"].registry, "lenient", Lenient)
    again = await replay_run(journal, net.cache, run)
    assert not again["replayable"] and "off the tape" in again["now"]["reason"]
