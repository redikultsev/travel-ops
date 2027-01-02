"""A search as every caller needs it: the tools, the command line, a whole trip. The same question asked again
within half an hour is answered from memory, so a follow-up costs no request and spends none of a source's
patience; a search that would wait long asks for a confirmation before anything is sent; and what comes back is a
view that starts from the profile's bars and says how old its prices are. `refresh` always searches."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timezone
from pathlib import Path

from .core.report import SourceReport, Status
from .journal import RECORD, recorder
from .kinds import KINDS, Kind
from .memory import REUSE_SECONDS, Stored
from .net.limiter import Limiter
from .rates import load_rates
from .sources.base import goes_on_from
from .search import until


# Fields added after recordings were made: left out of the key while unset, so the recordings still answer.
UNSET_IF_NONE = frozenset({"min_rating", "max_total", "max_night_eur", "within_km", "near"})
# Fields the search derives for its sources from what was asked: never part of the question.
DERIVED = frozenset({"max_night_eur", "center", "starts"})


log = logging.getLogger("travelops.searches")
# What a search cut short says of a source it did not hear from.
UNFINISHED = "the search stopped before this source answered; resume the search to ask it again"


def minutes(seconds: float) -> str:
    """A wait as a person says it."""
    if seconds < 60:
        return "under a minute"
    whole = math.ceil(seconds / 60)
    return f"{whole} min" if whole < 120 else f"{whole // 60} h {whole % 60} min"


def stamp_iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec="seconds")


class NeedsConfirmation(Exception):
    """The search would wait longer than the profile allows without asking. Nothing has been sent. `why` says
    what the wait is besides request spacing."""

    def __init__(self, seconds: float, why: str = ""):
        super().__init__(f"about {minutes(seconds)} of waiting")
        self.seconds, self.why = seconds, why

    def json(self) -> dict:
        return {
            "needs_confirmation": True,
            "estimate_seconds": round(self.seconds, 1),
            "estimate_minutes": math.ceil(self.seconds / 60),
            "done_by": until(time.time() + self.seconds),
            "message": f"This search needs about {self.seconds:.0f} seconds ({minutes(self.seconds)}) of "
            + (f"waiting: {self.why}, then request spacing" if self.why else "request spacing")
            + ", plus response time. Ask the human to approve before passing confirm=True.",
        }


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class Running:
    """Searches under way on one data directory, a file each in `running/`. The sources' request budgets are kept
    in the same directory, so two processes searching at once spend each other's: each is told."""

    def __init__(self, data: Path | None):
        self.directory = None if data is None else Path(data) / "running"

    def others(self) -> list[dict]:
        """Searches of other processes that are still alive, oldest first; the files of dead ones are removed."""
        if self.directory is None or not self.directory.is_dir():
            return []
        found = []
        for path in self.directory.glob("*.json"):
            try:
                entry = json.loads(path.read_text())
                pid = int(entry["pid"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if pid == os.getpid():
                continue
            if not alive(pid):
                path.unlink(missing_ok=True)
                continue
            found.append(entry)
        return sorted(found, key=lambda entry: str(entry.get("started")))

    @contextmanager
    def entry(self, what: str):
        if self.directory is None:
            yield
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
        path.write_text(json.dumps({"pid": os.getpid(), "started": stamp_iso(time.time()), "what": what}))
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


def shared_budgets(others: list[dict]) -> str | None:
    """A warning when other processes search on the same data directory, or None."""
    if not others:
        return None
    named = "; ".join(f"{e.get('what') or 'a search'} (pid {e['pid']}, since {e.get('started')})" for e in others[:3])
    return (
        f"{len(others)} other travelops search(es) run on the same data directory: {named}. The request budgets of "
        "the sources are shared, so each search waits longer and may run out of budget (throttled or timeout)."
    )


@dataclass
class Resumption:
    """What asking a search's missing sources again would do, before anything is sent."""

    stored: Stored
    plan: dict  # what the search asked: query, sources, currency, context, selection
    arrivals: dict  # source → (when, (offers, report)) of what each brought last time
    again: list[str]  # the sources asked again
    later: dict[str, float]  # sources that may be asked only from then (epoch seconds), left as they were
    wait: float  # seconds before the first of `again` may be asked: none of them can be now
    seconds: float  # the whole wait: `wait` and request spacing
    onward: dict[str, float]  # of `again`, those that go on from a price (EUR, the whole stay), not from the start

    def why(self) -> str:
        if not self.wait:
            return ""
        return f"{', '.join(self.again)} may be asked again only from {until(time.time() + self.wait)}"


class Searches:
    """`kinds` and `rates` are where a test puts its own searches and exchange rates. `within` is how many seconds
    a search may take, for a caller that gives up waiting: a source still reading then hands over what it has, or
    is a `timeout` that `resume` asks again."""

    def __init__(self, app, kinds: dict[str, Kind] = KINDS, rates=load_rates, within: float | None = None):
        self.app, self.kinds, self.rates, self.within = app, kinds, rates, within
        self.running = Running(getattr(app, "data", None))
        # Searches this object started and that have not finished: id → kind. One cut short stays here.
        self.underway: dict[str, str] = {}

    def kind(self, name: str) -> Kind:
        if name not in self.kinds:
            raise ValueError(f"kind must be one of {', '.join(self.kinds)}")
        return self.kinds[name]

    def currency(self, value: str | None = None) -> str:
        value = self.app.profile.currency if value is None else value
        if not isinstance(value, str) or len(value) != 3 or not value.isalpha():
            raise ValueError("currency must be a three-letter code")
        return value.upper()

    def key(self, kind: str, query, sources: list, currency: str, bare: bool = False) -> str:
        """Empty optional fields are left out, so a query written before a field existed still finds its answer.
        `bare` leaves out the bars a source may apply as well: a recording made before them answers with all it
        has, and the view applies the bars."""
        asked = {
            name: value
            for name, value in asdict(query).items()
            if value != () and not (name in UNSET_IF_NONE and (value is None or bare)) and name not in DERIVED
        }
        return self.app.results.key(kind, asked, [s.name for s in sources], currency)

    def remembered(self, kind: str, query, sources: list, currency: str) -> Stored | None:
        key = self.key(kind, query, sources, currency, bare=self.app.replay)
        # A recording has no age: it is the only answer a replay can give.
        if self.app.replay:
            return self.app.results.recent(key, None, any_sources=True)
        stored = self.app.results.recent(key)
        # A search cut short is kept for its own id, not given as the answer to the same question.
        if stored and any(r["status"] == Status.UNFINISHED for r in stored.result["sources"]):
            return None
        # A search that brought nothing because its sources failed is not an answer worth repeating: ask again.
        if (
            stored
            and not stored.result["cards"]
            and any(r["status"] not in ("ok", "empty") for r in stored.result["sources"])
        ):
            return None
        return stored

    def estimate(self, kind: str, queries: list, sources=None, currency=None, refresh: bool = False) -> float:
        """Seconds of request spacing ahead. A query memory answers costs nothing; the queries of one call wait in
        the same queues, so their times add up."""
        searching, currency = self.kind(kind), self.currency(currency)
        chosen = searching.sources(sources)
        return sum(
            searching.estimate(query, chosen, self.app.limiter, self.app.net.exit)
            for query in queries
            if refresh or not self.remembered(kind, query, chosen, currency)
        )

    def estimate_by_source(
        self, kind: str, queries: list, sources=None, currency=None, refresh: bool = False
    ) -> dict[str, float]:
        """The same wait, source by source: the slowest of them decides the whole."""
        searching, currency = self.kind(kind), self.currency(currency)
        chosen = searching.sources(sources)
        asked = [q for q in queries if refresh or not self.remembered(kind, q, chosen, currency)]
        return {
            s.name: sum(searching.estimate(q, [s], self.app.limiter, self.app.net.exit) for q in asked) for s in chosen
        }

    async def run(
        self,
        kind: str,
        queries: list,
        *,
        sources=None,
        currency=None,
        refresh: bool = False,
        confirm: bool = False,
        context: dict | None = None,
    ) -> list[Stored]:
        """Every query searched side by side, or taken from memory. Raises `NeedsConfirmation` before sending
        anything when the wait is over the profile's bar and `confirm` is not set. `sources` are names;
        `context` is kept with a new result in place of what the kind would find itself."""
        searching, currency = self.kind(kind), self.currency(currency)
        # One list of sources for every query of the call: a source can then keep one session for all of them.
        chosen = searching.sources(sources)
        seconds = self.estimate(kind, queries, sources, currency, refresh)
        if seconds > self.app.profile.confirm_over_seconds and not confirm:
            raise NeedsConfirmation(seconds)
        rates = await self.rates(self.app.net)
        return list(
            await asyncio.gather(
                *(
                    self._recall(searching, q, chosen, rates, currency, refresh, sources, len(queries), context)
                    for q in queries
                )
            )
        )

    async def _recall(self, kind: Kind, query, sources, rates, currency, refresh, selection, sharing, context):
        app = self.app
        stored = None if refresh and not app.replay else self.remembered(kind.name, query, sources, currency)
        if stored is not None and (journal := getattr(app, "journal", None)) is not None:
            journal.reused(stored.id)
        if stored is not None:
            if app.replay:
                # The recording stands for the search that was asked for. Asked again when the first is too old to
                # reuse, or with `refresh`, it is a search made now.
                stored.fresh = True
                if refresh or app.results.clock() - stored.at > REUSE_SECONDS:
                    stored.at = app.results.clock()
                    app.results.touch(stored.id, stored.at)
            return stored
        if app.replay:
            raise ValueError(f"the replay has no {kind.name} search for {asdict(query)}")
        if context is None and kind.context is not None:
            context = await kind.context(app, query)
        center = (context or {}).get("center")
        if center and any(f.name == "center" for f in fields(query)):
            query = replace(query, center=(center["lat"], center["lon"]))
        key = self.key(kind.name, query, sources, currency)
        plan = {
            "query": query,
            "sources": [s.name for s in sources],
            "currency": currency,
            "context": context,
            "selection": selection,
        }
        found: dict[str, tuple] = {}
        stamps: dict[str, float] = {}
        warning = shared_budgets(self.running.others())
        stored = app.results.put(kind.name, key, self._assembled(kind, plan, found, stamps, rates, warning))
        app.results.arrive(stored.id, "", plan)
        if (journal := getattr(app, "journal", None)) is not None:
            journal.search_started(stored.id, kind.name, query, plan["sources"], currency, refresh)
        self.underway[stored.id] = kind.name
        # `sharing`: searches of one call wait in the same queues, so each gets that much more time.
        search = await self._kept(
            kind, stored.id, plan, found, stamps, rates, warning, sources, sharing, within=self.within
        )
        result = self._finished(kind.to_json(search, rates), plan, stamps, warning)
        at = app.results.clock()
        app.results.rewrite(stored.id, result)
        app.results.touch(stored.id, at)
        self.underway.pop(stored.id, None)
        if (journal := getattr(app, "journal", None)) is not None:
            journal.search_finished(stored.id, result)
        return Stored(stored.id, kind.name, at, json.loads(json.dumps(result, default=str)), fresh=True)

    async def _kept(self, kind: Kind, ident: str, plan, found, stamps, rates, warning, sources, sharing=1, *, within, before=None):
        """Search `sources`, keeping each one's offers and the result so far the moment it answers: a search cut
        short (a signal, a closed browser, a restart) leaves what arrived, the others `unfinished`. `before` is what
        a source that goes on had brought: what it brings now is added to it."""
        app = self.app

        def arrived(name, offers, report):
            if before and name in before:
                offers, report = gone_on(before[name], (offers, report))
            found[name] = (offers, report)
            stamps[name] = app.results.clock()
            # Keeping is a safeguard: a failure to keep must not cost the search itself.
            try:
                stamps[name] = app.results.arrive(ident, name, (offers, report))
                app.results.rewrite(ident, self._assembled(kind, plan, found, stamps, rates, warning))
            except Exception:
                log.exception("could not keep what %s brought to search %s", name, ident)

        journal = getattr(app, "journal", None)
        # Every run of every source reports to the journal, with what it fetched; the runs are tasks of this one.
        recording = RECORD.set(recorder(journal, ident))
        try:
            with self.running.entry(f"{kind.name} search {ident}"):
                return await kind.search(
                    plan["query"],
                    sources,
                    app.ctx,
                    rates,
                    plan["currency"],
                    sharing=sharing,
                    arrived=arrived,
                    within=within,
                )
        except BaseException as exc:
            stored = app.results.get(ident)
            what = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            if stored is not None:
                stored.result["interrupted"] = (
                    f"the search stopped ({what}) before every source answered: what arrived is kept, and the "
                    "`unfinished` sources were not heard from; resume the search to ask them again"
                )
                app.results.rewrite(ident, stored.result)
                if journal is not None:
                    journal.search_finished(ident, stored.result, stopped=what)
            raise
        finally:
            RECORD.reset(recording)

    def _assembled(self, kind: Kind, plan: dict, found: dict, stamps: dict, rates, warning) -> dict:
        """The result from what arrived so far; a source not heard from is `unfinished`."""
        pending = {
            name: ([], SourceReport(name, Status.UNFINISHED, UNFINISHED))
            for name in plan["sources"]
            if name not in found
        }
        parts = [found.get(name) or pending[name] for name in plan["sources"]]
        search = kind.assemble(plan["query"], parts, rates, plan["currency"])
        return self._finished(kind.to_json(search, rates), plan, stamps, warning)

    def _finished(self, result: dict, plan: dict, stamps: dict, warning: str | None) -> dict:
        """What every stored result carries besides the search: its context, the source selection, when each source
        answered, which did not, and whether another process shared the request budgets."""
        result.update(plan["context"] or {})
        if warning:
            result["shared_budgets"] = warning
        if plan["selection"] is not None:
            result["source_selection"] = plan["selection"]
        now = self.app.results.clock()
        for report in result["sources"]:
            if report["status"] != Status.UNFINISHED:
                report["searched_at"] = stamp_iso(stamps.get(report["source"], now))
        unfinished = [r["source"] for r in result["sources"] if r["status"] == Status.UNFINISHED]
        if unfinished:
            result["unfinished"] = unfinished
        return result

    def resumption(self, search_id: str) -> Resumption:
        """Which sources of a search would be asked again and how long that would wait, without sending anything.
        A source is asked again when it did not answer `ok` or `empty`; one with `retry_after` still ahead waits
        for it, and when every one does, the wait is until the earliest of them."""
        stored = self.app.results.get(search_id) if isinstance(search_id, str) else None
        if stored is None:
            raise ValueError(f"no search {search_id!r} in memory (results are kept for 7 days); search again")
        searching = self.kind(stored.kind)
        arrivals = self.app.results.arrivals(stored.id)
        plan = arrivals.pop("", (None, None))[1]
        if plan is None:
            raise ValueError(f"{search_id!r} was kept before searches could be resumed; search again with refresh")
        reports = {r["source"]: r for r in stored.result["sources"]}
        now = time.time()
        onward = {
            name: start
            for name in plan["sources"]
            if name in arrivals and (start := goes_on_from(reports.get(name))) is not None
        }
        missing = [
            name
            for name in plan["sources"]
            if name not in arrivals
            or name in onward
            or (reports.get(name) or {}).get("status") not in ("ok", "empty")
        ]
        later = {}
        for name in missing:
            report = reports.get(name) or {}
            when = report.get("retry_after")
            rest = self.app.limiter.state(Limiter.bucket(name, self.app.net.exit)).quarantined_until
            # A rest the human ended (`human_check`) is over, whatever the report said then.
            if when and report.get("status") == Status.BLOCKED and rest <= now:
                when = None
            if when and (moment := datetime.fromisoformat(when).timestamp()) > now:
                later[name] = moment
            elif rest > now:
                later[name] = rest
        again = [name for name in missing if name not in later]
        wait = 0.0
        if not again and later:
            wait = min(later.values()) - now
            again = [name for name, moment in later.items() if moment <= now + wait + 60]
        later = {name: moment for name, moment in later.items() if name not in again}
        spacing = (
            searching.estimate(plan["query"], searching.sources(again), self.app.limiter, self.app.net.exit)
            if again
            else 0.0
        )
        onward = {name: start for name, start in onward.items() if name in again}
        return Resumption(stored, plan, arrivals, again, later, wait, wait + spacing, onward)

    async def resume(self, search_id: str, confirm: bool = False) -> Stored:
        """Ask again the sources of a search that did not answer, and merge what they bring into the same search:
        the same `search_id`, every source's report, `searched_at` on each saying when it answered. Raises
        `NeedsConfirmation` before sending anything when the wait (until `retry_after`, then request spacing) is
        over the profile's bar and `confirm` is not set. Where the call must end `within` some seconds, the wait
        counts against them: one that leaves less than half of them for the search is not waited out, confirmed or
        not, and `not_yet` says from when to ask."""
        plan = self.resumption(search_id)
        stored, kind = plan.stored, self.kind(plan.stored.kind)
        if not plan.again:
            stored.result["resumed"] = {"asked_again": [], "note": "every source answered; nothing to ask again"}
            return stored
        if self.within is not None and plan.wait > self.within / 2:
            moments = {**dict.fromkeys(plan.again, time.time() + plan.wait), **plan.later}
            stored.result["resumed"] = {
                "asked_again": [],
                "note": f"{plan.why()}: longer than this call may wait; resume the search then",
                "not_yet": {name: until(moment) for name, moment in moments.items()},
            }
            return stored
        if plan.seconds > self.app.profile.confirm_over_seconds and not confirm:
            raise NeedsConfirmation(plan.seconds, plan.why())
        within = None if self.within is None else self.within - max(0.0, plan.wait)
        if plan.wait > 0:
            await asyncio.sleep(plan.wait)
        rates = await self.rates(self.app.net)
        asked = plan.plan
        found = {
            name: value
            for name, (at, value) in plan.arrivals.items()
            if name in asked["sources"] and (name not in plan.again or name in plan.onward)
        }
        if plan.onward:
            asked = dict(asked, query=replace(asked["query"], starts=tuple(plan.onward.items())))
        stamps = {name: plan.arrivals[name][0] for name in found}
        for name in asked["sources"]:
            old = next((r for r in stored.result["sources"] if r["source"] == name), None)
            if name not in found and name not in plan.again and old is not None:
                known = {f.name for f in fields(SourceReport)}
                report = SourceReport(**{k: v for k, v in old.items() if k in known})
                # The notes the assembly adds again come off, and the source keeps the time it answered.
                report.notes = [n for n in report.notes if "connections only" not in n]
                found[name] = ([], report)
                if old.get("searched_at"):
                    stamps[name] = datetime.fromisoformat(old["searched_at"]).timestamp()
        warning = shared_budgets(self.running.others())
        self.underway[stored.id] = kind.name
        again = kind.sources(plan.again)
        before = {name: found[name] for name in plan.onward}
        search = await self._kept(
            kind, stored.id, asked, found, stamps, rates, warning, again, within=within, before=before
        )
        for report in search.reports:  # a search that does not say when each source answers
            if report.source in plan.again and report.source not in found:
                found[report.source] = ([], report)
        result = self._assembled(kind, asked, found, stamps, rates, warning)
        kept_lookups(stored.result, result, asked["currency"])
        result["resumed"] = {
            "asked_again": plan.again,
            **({"went_on_from_eur": plan.onward} if plan.onward else {}),
            "at": stamp_iso(time.time()),
            **({"not_yet": {name: until(moment) for name, moment in plan.later.items()}} if plan.later else {}),
        }
        self.app.results.rewrite(stored.id, result)
        self.underway.pop(stored.id, None)
        if (journal := getattr(self.app, "journal", None)) is not None:
            journal.search_finished(stored.id, result)
        return Stored(stored.id, kind.name, stored.at, json.loads(json.dumps(result, default=str)), fresh=True)

    def stored(self, kind: str, search_id: str) -> Stored:
        stored = self.app.results.get(search_id) if isinstance(search_id, str) else None
        if stored is None:
            raise ValueError(f"no search {search_id!r} in memory (results are kept for 7 days); search again")
        if stored.kind != kind:
            raise ValueError(f"{search_id!r} is a {stored.kind} search, not a {kind} one")
        return stored

    def view(self, kind: str, stored: Stored, limit: int | None = 10, now: float | None = None, **filters) -> dict:
        """The cards of a search that pass the filters, cheapest first unless sorted otherwise, stamped with the
        search's identity and age. A filter left as None starts from the profile's bar. `limit` None shows all."""
        searching = self.kind(kind)
        asked = {name: value for name, value in filters.items() if value is not None}
        limit = max(1, len(stored.result["cards"])) if limit is None else limit
        # What a source listed without a price is evidence for `flight_schedule`, not a card: no view shows it.
        result = {name: value for name, value in stored.result.items() if name != "listed"}
        shown = searching.view(self.app, result, limit=limit, **{**searching.bars(self.app.profile), **asked})
        shown = stored.stamp(shown, self.app.results.clock() if now is None else now)
        if (journal := getattr(self.app, "journal", None)) is not None:
            journal.view(stored.id, kind, asked, shown)
        return shown

    def refine(self, kind: str, search_id: str, limit: int | None = 10, **filters) -> dict:
        """Another view of a search already made. No request to any site. It carries the short `report`; the full
        source reports were in the search's own answer and are not repeated on every follow-up."""
        shown = self.view(kind, self.stored(kind, search_id), limit, **filters)
        shown.pop("sources", None)
        return shown


def gone_on(before: tuple, now: tuple) -> tuple[list, SourceReport]:
    """What a source had brought and what it read further up the price, as one answer. A source that failed this
    time keeps what it had, and the report says why it got no further."""
    (had, old), (got, new) = before, now
    was = dict(old.coverage or {})
    if new.status not in (Status.OK, Status.EMPTY):
        why = "refused" if new.status == Status.BLOCKED else was.get("why")
        note = f"truncated: reading on from {was.get('reached_eur', 0):.0f} EUR failed: {new.status}: {new.reason}"
        return had, replace(
            old,
            coverage=dict(was, why=why),
            notes=[n for n in old.notes if not n.startswith("truncated: reading on")] + [note],
            requests=old.requests + new.requests,
            retry_after=new.retry_after,
        )
    have = {offer.stay.source_id for offer in had}
    fresh = {offer.stay.source_id for offer in got}
    offers = [offer for offer in had if offer.stay.source_id not in fresh] + got
    cover = dict(new.coverage or {})
    cover["read"] = was.get("read", 0) + min(cover.get("read", 0), len(fresh - have))
    cover["counted"] = was.get("counted") if was.get("counted") is not None else cover.get("counted")
    ended = cover.get("complete") or cover.get("why") == "end"
    cover["complete"] = bool(ended and (cover["counted"] is None or cover["read"] >= cover["counted"]))
    if cover["complete"]:
        cover["why"] = None
    elif ended:
        cover["why"] = "end"
    start = was.get("reached_eur") or 0
    if cover.get("reached_eur") is not None and cover["reached_eur"] <= start:
        cover["reached_eur"] = None  # it got no further: asking once more would read the same again
    notes = [f"read in parts: {len(had)} offers up to {start:.0f} EUR for the stay, then on from there", *new.notes]
    return offers, replace(
        new,
        status=Status.OK if offers else Status.EMPTY,
        offers=len(offers),
        requests=old.requests + new.requests,
        coverage=cover,
        notes=notes,
    )


def kept_lookups(before: dict, after: dict, currency: str) -> None:
    """The listings `compare_stays` added to a stay's card (`matched`) and their rates, carried into the card a
    resumed search rebuilt from its sources' answers: asking a source again does not undo a lookup."""
    from .cards import order

    rebuilt = {(c["stay"]["source"], c["stay"]["source_id"]): c for c in after.get("cards", []) if "stay" in c}
    for card in before.get("cards", []):
        added = [entry for entry in card.get("listed_on", []) if entry.get("matched")]
        into = rebuilt.get((card["stay"]["source"], card["stay"]["source_id"])) if "stay" in card else None
        if not added or into is None:
            continue
        have = {(entry["source"], entry["source_id"]) for entry in into.get("listed_on", [])}
        new = [entry for entry in added if (entry["source"], entry["source_id"]) not in have]
        sources = {entry["source"] for entry in new}
        into.setdefault("listed_on", []).extend(new)
        into["rates"].extend(rate for rate in card["rates"] if rate.get("source") in sources)
        into["rates"].sort(key=lambda rate: order(rate, currency))
