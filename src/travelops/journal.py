"""What travel-ops did, kept to look back on: every search and what each source answered to it, the answers
themselves as the source's parser reads them, every view an agent asked for, every tool call, and what the human
chose and paid in the end. `review.py` reads it into the health of each source, the quality of what they return,
how the tools are used and how far a quoted price was from the one paid; `reparse` runs a kept answer through
today's parser, so a fix is checked on the answer that broke, without asking the site again.

Nothing here is sent anywhere: it lives in the data directory, beside the searches. Writing to it never costs a
search: a failure to write is logged and forgotten."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import zlib
from collections import Counter
from contextvars import ContextVar
from dataclasses import asdict, fields, is_dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, get_args, get_type_hints

log = logging.getLogger("travelops.journal")

DAY = 86400.0
KEEP_EVENTS = 400 * DAY  # a year and a bit: the same season a year later is a baseline
KEEP_ANSWERS = 30 * DAY  # answers are large; a month is enough to repair what broke in it
MAX_ANSWER = 20_000_000  # bytes of one run's answer, before compression: a larger one is not kept
PRUNE_EVERY = 6 * 3600.0  # a server that runs for days prunes as it goes

# Who is asking: "cli:flights", "mcp:search_trip". Set where a command or a tool call starts.
CALLER: ContextVar[str] = ContextVar("travelops_caller", default="")
# Where a source run reports what it fetched and what came of it; set by the search that runs it.
RECORD: ContextVar[Callable[..., None] | None] = ContextVar("travelops_record", default=None)

# The fields of an offer whose absence says what a source leaves unknown. A share of None among the offers that
# carry the field is its fill rate: a parser that stops reading a field shows as that share jumping.
OFFER_FIELDS = (
    "link",
    "baggage.checked",
    "baggage.checked_kg",
    "baggage.carry_on",
    "tickets",
    "cabin",
    "refundable",
    "fare_name",
    "price_basis",
    "free_cancellation",
    "meals",
    "room",
    "pay_at_property",
)
CARD_FIELDS = ("stay.lat", "stay.rating", "stay.reviews", "stay.center_km", "stay.photos")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS searches (
        id TEXT PRIMARY KEY, kind TEXT, at REAL, caller TEXT, version TEXT, query TEXT, sources TEXT,
        currency TEXT, refresh INTEGER, finished REAL, seconds REAL, cards INTEGER, offers INTEGER,
        cheapest REAL, stopped TEXT, summary TEXT)""",
    "CREATE TABLE IF NOT EXISTS reuses (search_id TEXT, at REAL, caller TEXT)",
    """CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, search_id TEXT, at REAL, version TEXT, source TEXT, label TEXT,
        status TEXT, reason TEXT, notes TEXT, offers INTEGER, requests INTEGER, seconds REAL, retry_after TEXT,
        seen TEXT)""",
    "CREATE TABLE IF NOT EXISTS answers (run_id INTEGER PRIMARY KEY, query_class TEXT, query TEXT, body BLOB)",
    """CREATE TABLE IF NOT EXISTS views (
        id INTEGER PRIMARY KEY AUTOINCREMENT, search_id TEXT, at REAL, caller TEXT, kind TEXT, filters TEXT,
        shown INTEGER, of INTEGER, hidden TEXT, hidden_unknown INTEGER, age_minutes REAL, stale INTEGER)""",
    """CREATE TABLE IF NOT EXISTS tools (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, caller TEXT, tool TEXT, arguments TEXT, ms REAL,
        outcome TEXT, error TEXT, search_id TEXT)""",
    """CREATE TABLE IF NOT EXISTS outcomes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, search_id TEXT, status TEXT, choice TEXT, seller TEXT,
        source TEXT, quoted REAL, quoted_currency TEXT, paid REAL, paid_currency TEXT, age_minutes REAL,
        note TEXT)""",
    "CREATE INDEX IF NOT EXISTS runs_at ON runs (at, source)",
    "CREATE INDEX IF NOT EXISTS views_search ON views (search_id)",
    "CREATE INDEX IF NOT EXISTS tools_at ON tools (at)",
)


def code_version(root: Path | None = None) -> str:
    """The commit the code runs at, read from .git without running git; "unknown" outside a checkout."""
    base = Path(root) if root else Path(__file__).resolve().parents[2]
    try:
        head = (base / ".git" / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head[:12]
        ref = head[5:]
        loose = base / ".git" / ref
        if loose.is_file():
            return loose.read_text().strip()[:12]
        for line in (base / ".git" / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split(" ")[0][:12]
    except OSError:
        pass
    return "unknown"


def plain(value: Any) -> Any:
    """A value as JSON holds it: dates as ISO text, dataclasses as dicts, tuples as lists."""
    return json.loads(json.dumps(asdict(value) if is_dataclass(value) else value, default=str))


def query_from(cls: type, data: dict):
    """A query again from its JSON: dates and tuples back in their types, as the parsers expect them."""
    hints = get_type_hints(cls)
    out = {}
    for f in fields(cls):
        if f.name not in data:
            continue
        value, hint = data[f.name], hints[f.name]
        if value is not None and date in (get_args(hint) or (hint,)):
            value = date.fromisoformat(value)
        elif isinstance(value, list):
            value = tuple(value)
        out[f.name] = value
    return cls(**out)


def _get(item: dict, path: str):
    for part in path.split("."):
        if not isinstance(item, dict) or part not in item:
            return ...  # the field does not exist for this kind of offer
        item = item[part]
    return item


def quality(result: dict) -> dict:
    """What each source's offers in a stored result leave unknown, and how the sources agree: per source the
    offers, their share without a link, and the share of None of each field it carries; cards several sources sell
    and how far apart their cheapest prices are.

    Prices are set side by side only like for like (`alike`): a flight's fares within one group (one cabin, one
    answer about the checked bag), a stay's rates of one price basis, and of each source its cheapest there. A
    source's cheapest far under or far over the others' middle is counted and kept, with the card, in
    `far_off`."""
    from .cards import amount, offers, price_basis

    def alike(card: dict) -> dict[str, dict[str, float]]:
        if "groups" in card:
            parts = [(f"{g.get('cabin')}/{g.get('checked_bag')}", g.get("fares") or []) for g in card["groups"]]
        elif "rates" in card:
            parts = [(price_basis(rate), [rate]) for rate in card["rates"] or []]
        else:
            parts = [("fare", card.get("fares") or [])]
        out: dict[str, dict[str, float]] = {}
        for part, fares in parts:
            for offer in fares:
                if (price := amount(offer, currency)) is not None:
                    best = out.setdefault(part, {})
                    source = offer.get("source") or "?"
                    best[source] = min(price, best.get(source, price))
        return out

    currency = result.get("currency") or ""
    by_source: dict[str, dict] = {}
    spreads, shared, prices, by_part, far_off = [], 0, {}, {}, []
    cards = result.get("cards") or []
    for card in cards:
        key = card_key(card)
        cheapest: dict[str, float] = {}
        parts = alike(card)
        for offer in offers(card):
            source = offer.get("source") or "?"
            seen = by_source.setdefault(
                source, {"offers": 0, "unknown": {}, "carried": {}, "invalid": 0, "outliers": 0, "outliers_high": 0}
            )
            seen["offers"] += 1
            seen["invalid"] += bool(invalid(offer, card))
            for name in OFFER_FIELDS:
                value = _get(offer, name)
                if value is ...:
                    continue
                seen["carried"][name] = seen["carried"].get(name, 0) + 1
                if value is None or value == {}:
                    seen["unknown"][name] = seen["unknown"].get(name, 0) + 1
            if (price := amount(offer, currency)) is not None:
                cheapest[source] = min(price, cheapest.get(source, price))
        for name in CARD_FIELDS:
            value = _get(card, name)
            if value is ...:
                continue
            for source in {o.get("source") or "?" for o in offers(card)}:
                seen = by_source[source]
                seen["carried"][name] = seen["carried"].get(name, 0) + 1
                if value in (None, [], ()):
                    seen["unknown"][name] = seen["unknown"].get(name, 0) + 1
        # Far under what the other sellers of the same product ask: a price read from the wrong field, or a fare
        # for something else. A third of the middle price is far enough not to flag a real deal; three times it,
        # the other way, is a price for more than was asked (a group, a longer stay, a total read twice).
        for part, best in parts.items():
            if len(best) < 3:
                continue
            values = sorted(best.values())
            middle = values[len(values) // 2]
            for source, price in best.items():
                if middle and (price < middle / 3 or price > middle * 3):
                    by_source[source]["outliers" if price < middle else "outliers_high"] += 1
                    if len(far_off) < 20:
                        far_off.append({"card": key, "part": part, "source": source, "price": price, "middle": middle})
        if cheapest and key and len(prices) < 200:
            prices[key] = cheapest
            by_part[key] = parts
        if len(cheapest) > 1:
            shared += 1
            low, high = min(cheapest.values()), max(cheapest.values())
            if low > 0:
                spreads.append(round(high / low - 1, 4))
    for seen in by_source.values():
        seen["unknown_share"] = {
            name: round(seen["unknown"].get(name, 0) / carried, 4) for name, carried in seen["carried"].items()
        }
        del seen["unknown"], seen["carried"]
    spreads.sort()
    return {
        "cards": len(cards),
        "by_source": by_source,
        "cards_on_several_sources": shared,
        "spread_median": spreads[len(spreads) // 2] if spreads else None,
        "spread_max": spreads[-1] if spreads else None,
        # Each card's cheapest price by source, for setting a search against the same one made again later.
        "prices": prices,
        # The same like for like: by fare group or price basis, each source's cheapest there.
        "prices_alike": by_part,
        "far_off": far_off,
    }


def card_key(card: dict) -> str | None:
    """One card across searches: a stay by its source's id, a flight by its flights and days, a ride by its
    departure; None when the card does not say."""
    if "stay" in card:
        return f"{card['stay'].get('source')}:{card['stay'].get('source_id')}"
    if "outbound" in card:
        legs = [*(card.get("outbound") or []), *(card.get("inbound") or [])]
        return "|".join(f"{s.get('flight')}@{str(s.get('departs'))[:10]}" for s in legs) or None
    if "rides" in card:
        return "|".join(f"{r.get('mode')}@{r.get('departs')}" for r in card["rides"]) or None
    return None


def invalid(offer: dict, card: dict) -> str | None:
    """What makes an offer impossible as read: a price of nothing, a rating off the scale, a flight that lands
    before it leaves. Such an offer is a parser's mistake, whatever the site meant."""
    total = offer.get("price") or offer.get("total") or {}
    try:
        if total and float(total.get("amount")) <= 0:
            return "price is not above zero"
    except (TypeError, ValueError):
        return "price is not a number"
    rating = (card.get("stay") or {}).get("rating")
    if rating is not None and not 0 <= float(rating) <= 10:
        return "rating outside 0-10"
    for segment in [*(card.get("outbound") or []), *(card.get("inbound") or [])]:
        try:
            if datetime.fromisoformat(segment["arrives"]) < datetime.fromisoformat(segment["departs"]):
                return "a flight lands before it leaves"
        except (KeyError, TypeError, ValueError):
            continue
    return None


def cheapest_of(result: dict) -> float | None:
    from .cards import cheapest

    currency = result.get("currency") or ""
    found = [c for card in result.get("cards") or [] if (c := cheapest(card, currency))]
    return min((value for value, _ in found), default=None)


class Journal:
    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time, version: str | None = None):
        self.clock = clock
        self.version = version or code_version()
        if path is not None:
            # It holds a month of the sites' answers: readable by its owner only, as browser sessions are.
            Path(path).touch(mode=0o600)
            Path(path).chmod(0o600)
        # A short wait for another process's write: the journal waits for nobody's search.
        self.db = sqlite3.connect(path or ":memory:", timeout=1)
        if path is not None:
            self.db.execute("PRAGMA journal_mode=WAL")
        for statement in SCHEMA:
            self.db.execute(statement)
        # Added later: the run's query, also when it kept no answer, and the tape it was served from.
        have = {row[1] for row in self.db.execute("PRAGMA table_info(runs)")}
        for column in ("query_class", "query", "tape"):
            if column not in have:
                self.db.execute(f"ALTER TABLE runs ADD COLUMN {column} TEXT")
        self.db.commit()
        self.pruned = 0.0
        self.prune()

    def close(self) -> None:
        self.db.close()

    def _write(self, sql: str, values: tuple) -> int | None:
        if self.clock() - self.pruned > PRUNE_EVERY:
            self.prune()
        try:
            cursor = self.db.execute(sql, values)
            self.db.commit()
            return cursor.lastrowid
        except sqlite3.Error:
            log.exception("could not write to the journal")
            self._rollback()
            return None

    def _rollback(self) -> None:
        # A transaction left open would hold the write lock against every other process.
        try:
            self.db.rollback()
        except sqlite3.Error:
            pass

    def prune(self) -> None:
        now = self.pruned = self.clock()
        try:
            self.db.execute(
                "DELETE FROM answers WHERE run_id IN (SELECT id FROM runs WHERE at < ?)", (now - KEEP_ANSWERS,)
            )
            for table in ("searches", "reuses", "runs", "views", "tools", "outcomes"):
                self.db.execute(f"DELETE FROM {table} WHERE at < ?", (now - KEEP_EVENTS,))
            self.db.commit()
        except sqlite3.Error:
            log.exception("could not prune the journal")
            self._rollback()

    # What happened, as it happens.

    def search_started(self, ident: str, kind: str, query, sources: list[str], currency: str, refresh: bool):
        self._write(
            "INSERT OR REPLACE INTO searches (id, kind, at, caller, version, query, sources, currency, refresh)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ident,
                kind,
                self.clock(),
                CALLER.get(),
                self.version,
                json.dumps(plain(query)),
                json.dumps(sources),
                currency,
                int(refresh),
            ),
        )

    def search_finished(self, ident: str, result: dict, stopped: str | None = None) -> None:
        try:
            summary = quality(result)
            summary["statuses"] = {r["source"]: r["status"] for r in result.get("sources") or []}
            for key in ("shared_budgets", "unfinished", "interrupted", "ambiguous"):
                if result.get(key):
                    summary[key] = result[key]
            if isinstance(result.get("center"), dict) and result["center"].get("ambiguous"):
                summary["ambiguous"] = result["center"]["ambiguous"]
            offers = sum(s["offers"] for s in summary["by_source"].values())
            cheapest = cheapest_of(result)
        except Exception:  # a result of an unexpected shape is still a search that happened
            log.exception("could not sum up search %s", ident)
            summary, offers, cheapest = {}, None, None
        now = self.clock()
        self._write(
            # A search resumed later keeps the time its first run took.
            "UPDATE searches SET finished = ?, seconds = COALESCE(seconds, ? - at), cards = ?, offers = ?,"
            " cheapest = ?,"
            " stopped = ?,"
            " summary = ? WHERE id = ?",
            (
                now,
                now,
                len(result.get("cards") or []),
                offers,
                cheapest,
                stopped,
                json.dumps(summary, default=str),
                ident,
            ),
        )

    def reused(self, ident: str) -> None:
        self._write("INSERT INTO reuses VALUES (?, ?, ?)", (ident, self.clock(), CALLER.get()))

    def run(
        self, ident: str, source: str, label: str, query, raws, report, seen: dict | None = None, tape=None
    ) -> None:
        """One source run: its report, what its requests met (`seen`), what it fetched, as its parser reads it, and
        the raw-cache keys of the answers it was served (`tape`), from which its fetch is played again."""
        run_id = self._write(
            "INSERT INTO runs (search_id, at, version, source, label, status, reason, notes, offers, requests,"
            " seconds, retry_after, seen, query_class, query, tape) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            " ?, ?)",
            (
                ident,
                self.clock(),
                self.version,
                source,
                label,
                str(report.status),
                report.reason,
                json.dumps(report.notes),
                report.offers,
                report.requests,
                report.seconds,
                report.retry_after,
                json.dumps(seen or {}),
                type(query).__name__,
                json.dumps(plain(query)),
                json.dumps(tape) if tape else None,
            ),
        )
        if run_id is None or raws is None:
            return
        try:
            if sum(len(raw) for raw in raws) > MAX_ANSWER:
                return  # too large to keep a month of; the run's report is kept all the same
            packed = zlib.compress(json.dumps([raw.decode("utf-8", "replace") for raw in raws]).encode(), 6)
        except (AttributeError, TypeError):
            return  # a source that fetches something other than bytes is not replayable here
        self._write(
            "INSERT INTO answers VALUES (?, ?, ?, ?)",
            (run_id, type(query).__name__, json.dumps(plain(query)), packed),
        )

    def view(self, ident: str, kind: str, filters: dict, shown: dict) -> None:
        by = (shown.get("filtered") or {}).get("by") or []
        self._write(
            "INSERT INTO views (search_id, at, caller, kind, filters, shown, of, hidden, hidden_unknown,"
            " age_minutes, stale) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ident,
                self.clock(),
                CALLER.get(),
                kind,
                json.dumps(plain(filters)),
                (shown.get("shown") or {}).get("cards"),
                (shown.get("shown") or {}).get("of"),
                json.dumps({str(f.get("filter")): f.get("hidden") for f in by}),
                sum(int(f.get("hidden_unknown") or 0) for f in by),
                shown.get("age_minutes"),
                int(bool(shown.get("stale"))),
            ),
        )

    def tool(self, tool: str, arguments: dict, ms: float, outcome: str, error: str = "", search_id=None) -> None:
        self._write(
            "INSERT INTO tools (at, caller, tool, arguments, ms, outcome, error, search_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (self.clock(), CALLER.get(), tool, json.dumps(plain(arguments)), ms, outcome, error[:500], search_id),
        )

    def outcome(self, search_id: str | None, status: str, choice: str, **details) -> int | None:
        """What the human did with a search: `chosen`, `booked`, or `rejected`, with the price quoted by travel-ops
        and the one paid at the end, when they say it."""
        age = None
        if search_id:
            row = self.db.execute("SELECT finished FROM searches WHERE id = ?", (search_id,)).fetchone()
            if row and row[0]:
                age = round((self.clock() - row[0]) / 60, 1)
        return self._write(
            "INSERT INTO outcomes (at, search_id, status, choice, seller, source, quoted, quoted_currency, paid,"
            " paid_currency, age_minutes, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.clock(),
                search_id,
                status,
                choice,
                details.get("seller"),
                details.get("source"),
                details.get("quoted"),
                details.get("quoted_currency"),
                details.get("paid"),
                details.get("paid_currency"),
                age,
                details.get("note"),
            ),
        )

    # Reading back.

    def answer(self, run_id: int) -> tuple[dict, list[bytes], Any]:
        """A kept run: its row, what its source fetched, and the query it was fetched for."""
        from .core.flights import FlightQuery
        from .core.ground import GroundQuery
        from .core.stays import StayQuery

        self.db.row_factory = sqlite3.Row
        try:
            row = self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            kept = self.db.execute("SELECT * FROM answers WHERE run_id = ?", (run_id,)).fetchone()
        finally:
            self.db.row_factory = None
        if row is None:
            raise ValueError(f"no run {run_id} in the journal")
        if kept is None:
            raise ValueError(f"run {run_id} kept no answer: it fetched nothing, or it is older than 30 days")
        classes = {c.__name__: c for c in (FlightQuery, StayQuery, GroundQuery)}
        raws = [text.encode() for text in json.loads(zlib.decompress(kept["body"]))]
        return dict(row), raws, query_from(classes[kept["query_class"]], json.loads(kept["query"]))


def recorder(journal: Journal | None, ident: str) -> Callable[..., None] | None:
    """The sink a search sets for its source runs; none without a journal."""
    if journal is None:
        return None

    def sink(source: str, label: str, query, raws, report, seen=None, tape=None) -> None:
        journal.run(ident, source, label, query, raws, report, seen, tape)

    return sink


def reparse(journal: Journal, run_id: int) -> dict:
    """A kept answer through today's parser: what the run said then and what it says now, without the network.
    Its offers are counted as the parser gives them, before a search's own check of the route."""
    from .kinds import KINDS
    from .sources.base import NotConfigured, ParseError

    row, raws, query = journal.answer(run_id)
    # Tutu answers flights and trains under one name: the query tells which of its sources it was.
    kind = {"FlightQuery": "flights", "StayQuery": "stays", "GroundQuery": "ground"}[type(query).__name__]
    factory = KINDS[kind].registry.get(row["source"])
    if factory is None:
        raise ValueError(f"no {kind} source named {row['source']!r} any more")
    source = factory()
    seen_at = datetime.fromtimestamp(row["at"]).astimezone()
    then = {"status": row["status"], "reason": row["reason"], "offers": row["offers"], "version": row["version"]}
    try:
        parsed = source.parse(raws, query, seen_at)
        now = {"status": "ok" if parsed.offers else "empty", "offers": len(parsed.offers), "notes": parsed.notes}
    except ParseError as exc:
        now = {"status": "unparsed", "reason": str(exc)}
    except NotConfigured as exc:
        now = {"status": "not_configured", "reason": str(exc)}
    except Exception as exc:
        now = {"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}
    now["version"] = journal.version
    return {
        "run": run_id,
        "source": row["source"],
        "label": row["label"],
        "search_id": row["search_id"],
        "then": then,
        "now": now,
        "fixed": then["status"] in ("unparsed", "failed") and now["status"] == "ok",
    }


def _money(item) -> tuple[float, str] | None:
    """The price an offer states, wherever its kind keeps it."""
    if not isinstance(item, dict):
        return None
    for key in ("all_in", "price", "total"):
        if isinstance(money := item.get(key), dict) and "amount" in money:
            return float(money["amount"]), money.get("currency") or ""
    for value in item.values():
        if found := _money(value) if isinstance(value, dict) else None:
            return found
    return None


def offers_summary(offers: list) -> dict:
    """What a replay says of the offers a parser gave: how many, the cheapest in their commonest currency, and
    the share of None of each field they carry. Counted before a search's own check of the route."""
    items = [plain(o) for o in offers]
    prices = [m for item in items if (m := _money(item))]
    currencies = Counter(c for _, c in prices)
    currency = currencies.most_common(1)[0][0] if currencies else None
    fields: dict[str, float] = {}
    for path in OFFER_FIELDS + CARD_FIELDS:
        # A parser's offer holds its fare (or rate) beside what it is a fare of: the itinerary, the stay.
        values = [
            v
            for item in items
            if (v := _get(item if path in CARD_FIELDS else item.get("fare") or item.get("rate") or item, path))
            is not ...
        ]
        if values:
            fields[path] = round(sum(v is None for v in values) / len(values), 4)
    return {
        "offers": len(items),
        "cheapest": min((a for a, c in prices if c == currency), default=None),
        "currency": currency,
        "fields": fields,
    }


async def replay_run(journal: Journal, cache, run_id: int, timeout: float = 120.0) -> dict:
    """A run played again with today's code: its fetch against an offline client that serves the answers on the
    run's tape, the clock at the time of the run, then its parser, classified as a live run would be. A run from
    before tapes were kept, or one whose tape is gone, falls back to its kept answer through the parser alone."""
    import tempfile

    from .core.flights import FlightQuery
    from .core.ground import GroundQuery
    from .core.stays import StayQuery
    from .kinds import KINDS
    from .net.browser import BrowserSessions
    from .net.client import Net
    from .net.limiter import Limiter
    from .search import _run_source
    from .sources.base import Context

    journal.db.row_factory = sqlite3.Row
    try:
        row = journal.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        kept = journal.db.execute("SELECT 1 FROM answers WHERE run_id = ?", (run_id,)).fetchone()
    finally:
        journal.db.row_factory = None
    if row is None:
        raise ValueError(f"no run {run_id} in the journal")
    row = dict(row)
    base = {"run": run_id, "source": row["source"], "label": row["label"], "search_id": row["search_id"]}
    then = {"status": row["status"], "reason": row["reason"], "offers": row["offers"], "version": row["version"]}
    tape = json.loads(row.get("tape") or "null") or []
    if not tape or not row.get("query"):
        if kept is None:
            reason = "the run kept neither a tape nor an answer: it fetched nothing, or it is older than 30 days"
            now = {"status": "not_replayable", "reason": reason, "version": journal.version}
            return {**base, "how": None, "replayable": False, "then": then, "now": now, "fixed": False}
        found = reparse(journal, run_id)
        return {**base, **found, "how": "answer", "replayable": True}
    classes = {c.__name__: c for c in (FlightQuery, StayQuery, GroundQuery)}
    query = query_from(classes[row["query_class"]], json.loads(row["query"]))
    kind = {"FlightQuery": "flights", "StayQuery": "stays", "GroundQuery": "ground"}[row["query_class"]]
    factory = KINDS[kind].registry.get(row["source"])
    if factory is None:
        raise ValueError(f"no {kind} source named {row['source']!r} any more")
    with tempfile.TemporaryDirectory(prefix="travelops-replay-run-") as scratch:
        net = Net(Path(scratch), limiter=Limiter(None), cache=cache, offline=True, tape=tape)
        browser = BrowserSessions(Path(scratch), exit_="", proxy=None, replay=net)
        moment = datetime.fromtimestamp(row["at"]).astimezone()
        ctx = Context(net, browser, lambda: moment)
        offers, report = await _run_source(factory(), query, ctx, timeout, row["label"], None, {})
    status, reason = str(report.status), report.reason
    if net.missed or reason.startswith("not replayable"):
        # A source may have caught the miss and gone on with less: what it says then is not what it said live.
        if kept is not None:
            return {**base, **reparse(journal, run_id), "how": "answer", "replayable": True, "inexact": 0}
        why = reason if reason.startswith("not replayable") else f"not replayable: {net.missed} asked off the tape"
        now = {"status": "not_replayable", "reason": why, "version": journal.version}
        return {**base, "how": "tape", "replayable": False, "then": then, "now": now, "fixed": False}
    now = {"status": status, "reason": reason, "notes": report.notes, **offers_summary(offers)}
    now["version"] = journal.version
    fixed = then["status"] in ("unparsed", "failed", "empty") and status == "ok" and then["status"] != status
    # `inexact`: answers served by address because the request's key changed; the replay may differ from the run.
    found = {**base, "how": "tape", "replayable": True, "inexact": net.inexact, "then": then, "now": now}
    return {**found, "fixed": fixed}
