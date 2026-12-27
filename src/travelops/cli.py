"""Command line searches and installation diagnostics."""

import argparse
import asyncio
from datetime import date, datetime, timedelta
import inspect
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import time
import typing
from rich.console import Console
import yaml
from .app import build
from .core.report import Status
from .kinds import KINDS
from .journal import CALLER
from .profile import data_dir, home, profile_path, stray_profile
from .rates import load_rates
from .search import run_source, until
from .searches import Running, Searches, minutes, shared_budgets

JSON_LIMIT = 30  # cards in full with --json or --out; the rest come as one short line each, `--limit all` for all
DATES = ("depart", "return_date", "checkin", "checkout")
# Seconds one search may take over HTTP: clients give a call ten minutes at most, and geocoding and merging are extra.
ANSWER_WITHIN = 500.0


def day(value: str) -> date:
    """A date as YYYY-MM-DD. An empty one, or two in one word, is what a shell that did not split a list of dates
    hands over: it is said loudly here, not searched as nothing."""
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a date: write YYYY-MM-DD, one date per argument (an empty variable or a list of dates "
            "in one word ends up here)"
        ) from None


def cards(value: str):
    """--limit: a number of cards, or `all`."""
    if value == "all":
        return value
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r}: a number of cards, or all") from None
    if number < 1:
        raise argparse.ArgumentTypeError("--limit must be at least 1")
    return number


def out_file(value: str) -> Path:
    if not value.strip() or value != value.strip():
        raise argparse.ArgumentTypeError(f"{value!r}: a file name, without spaces around it")
    return Path(value).expanduser()


def parser():
    p = argparse.ArgumentParser(
        prog="travelops", description="Live flight and stay search; read-only, with source reports."
    )
    commands = p.add_subparsers(dest="command", required=True)
    f = commands.add_parser("flights")
    f.add_argument("origin")
    f.add_argument("destination")
    f.add_argument("depart", type=day)
    f.add_argument("--return", dest="return_date", type=day)
    f.add_argument("--flex", dest="flex_days", type=int, default=0)
    f.add_argument("--cabin", choices=("economy", "premium_economy", "business", "first"))
    s = commands.add_parser("stays")
    s.add_argument("place")
    s.add_argument("checkin", type=day)
    s.add_argument("checkout", type=day)
    s.add_argument(
        "--max-total", type=float, help="ceiling for the whole stay, in --currency; under it everything is read"
    )
    s.add_argument("--min-rating", type=float, help="out of 10; default from the profile")
    s.add_argument(
        "--must-have",
        type=lambda v: [w for w in v.split(",") if w.strip()],
        help="amenities, comma-separated (washer,kitchen): sources that can filter by them do",
    )
    g = commands.add_parser("ground", help="trains and buses, one way, between two places named in Latin script")
    g.add_argument("origin")
    g.add_argument("destination")
    g.add_argument("depart", type=day)
    g.add_argument("--modes", type=lambda value: value.split(","), help="comma-separated: train, bus, ferry, van")
    for sub in (f, s, g):
        sub.add_argument("--adults", type=int)
        sub.add_argument("--sources", type=lambda value: value.split(","))
        sub.add_argument("--currency")
        sub.add_argument("--proxy")
        sub.add_argument("--json", action="store_true")
        sub.add_argument("--yes", action="store_true")
        sub.add_argument(
            "--limit", type=cards, help=f"cards in full, or all; default 15 on screen, {JSON_LIMIT} with --json or --out"
        )
        sub.add_argument("--out", type=out_file, help="write the JSON result to this file, whole or not at all")
    t = commands.add_parser("trip", help="flights to the airports near a place and back, and stays there")
    t.add_argument("origin")
    t.add_argument("place")
    t.add_argument("depart", type=day)
    t.add_argument("return_date", type=day, nargs="?", help="omit for a one-way trip")
    t.add_argument("--checkout", type=day, help="last day of the stay, when not the flight back")
    t.add_argument("--flex", dest="flex_days", type=int, default=0, help="also try the trip shifted by 1 to 3 days")
    t.add_argument("--separate", action="store_true", help="also price each direction as its own ticket")
    t.add_argument("--country")
    t.add_argument("--airports", help="destination airports to search instead of the nearest ones")
    t.add_argument("--max-airports", type=int, default=2)
    t.add_argument("--adults", type=int)
    t.add_argument("--max-stops", type=int)
    t.add_argument("--currency")
    t.add_argument("--proxy")
    t.add_argument("--limit", type=int, default=5)
    t.add_argument("--yes", action="store_true")
    t.add_argument("--out", type=out_file, help="write the JSON result to this file, whole or not at all")
    r = commands.add_parser(
        "refine",
        allow_abbrev=False,
        help="another view of a search in memory, by its search_id; no request to any site",
        description="Filters are the refine tool's arguments: as flags (--max-stops 0 --sort duration "
        "--airlines TK,PC --checked-bag) or as --filters JSON.",
    )
    r.add_argument("search_id")
    r.add_argument("--filters", type=json.loads, default=None, help="refine tool arguments, in JSON")
    r.add_argument("--limit", type=cards, default=10, help="cards in full, or all; default 10")
    r.add_argument("--out", type=out_file, help="write the JSON result to this file, whole or not at all")
    again = commands.add_parser(
        "resume", help="ask again the sources of a search that did not answer, and merge them into it"
    )
    again.add_argument("search_id")
    again.add_argument("--yes", action="store_true")
    again.add_argument("--json", action="store_true")
    again.add_argument("--limit", type=cards, help=f"cards in full, or all; default 15 on screen, {JSON_LIMIT} in JSON")
    again.add_argument("--out", type=out_file, help="write the JSON result to this file, whole or not at all")
    again.add_argument("--proxy")
    b = commands.add_parser(
        "batch",
        help="run a list of searches one after another, each written to its own file",
        description="FILE is YAML or JSON: a list of {kind: flights|stays|ground|trip, arguments: {...as the "
        "search tool takes them}, out: path, limit: N}. Every entry is checked before the first search.",
    )
    b.add_argument("file", type=Path)
    b.add_argument("--yes", action="store_true")
    b.add_argument("--proxy")
    a = commands.add_parser("airports", help="airports near a place, nearest first")
    a.add_argument("place")
    a.add_argument("--country")
    a.add_argument("--radius", type=int, default=100)
    src = commands.add_parser("sources")
    src.add_argument("--reset", metavar="BUCKET")
    lg = commands.add_parser(
        "login", help="sign in to a site yourself, in a visible Chrome window; its searches then run as you"
    )
    lg.add_argument("source", choices=signable())
    d = commands.add_parser("doctor")
    d.add_argument("--live", action="store_true")
    m = commands.add_parser("mcp", help="serve the tools to an agent: standard input and output, or --http")
    m.add_argument("--http", action="store_true", help="streamable HTTP at /mcp instead; no authentication")
    m.add_argument("--host", default="127.0.0.1", help="with --http: the address to listen on")
    m.add_argument("--port", type=int, default=8765, help="with --http: the port")
    m.add_argument(
        "--answer-within",
        type=float,
        default=ANSWER_WITHIN,
        metavar="SECONDS",
        help="with --http: the most one search may take; what is not read by then is reported so (0: no limit)",
    )
    w = commands.add_parser("watch", help="price watches: saved searches repeated by `watch run`")
    actions = w.add_subparsers(dest="action", required=True)
    wa = actions.add_parser("add", help="save a watch; ARGUMENTS as the search tool takes them, in JSON")
    wa.add_argument("kind", choices=tuple(KINDS))
    wa.add_argument("arguments", type=json.loads)
    wa.add_argument("--filters", type=json.loads, default=None, help="refine tool arguments, in JSON")
    wa.add_argument("--below", type=float)
    wa.add_argument("--drop", type=float, default=5.0, help="alert when this many percent cheaper")
    wa.add_argument("--every", type=float, default=6.0, help="hours between checks, at least 3")
    wa.add_argument("--currency")
    actions.add_parser("list").add_argument("--all", action="store_true", help="stopped watches too")
    actions.add_parser("stop").add_argument("watch_id")
    actions.add_parser(
        "alerts", help="price drops not yet collected; --peek leaves them for the assistant"
    ).add_argument("--peek", action="store_true")
    wr = actions.add_parser("run", help="check the watches that are due, one search at a time")
    wr.add_argument("--every-minutes", type=float, help="keep running, looking for due watches this often")
    rv = commands.add_parser("review", help="the journal read back: sources' health, data quality, prices, alerts")
    rv.add_argument("--days", type=float, default=7, help="the window to review, in days")
    rv.add_argument("--baseline-days", type=float, default=28, help="the days before the window to compare with")
    rv.add_argument("--json", action="store_true")
    rp = commands.add_parser("reparse", help="kept source answers through today's parsers; no network")
    rp.add_argument("runs", nargs="*", type=int, help="run ids from `travelops review` failures")
    rp.add_argument("--failed", action="store_true", help="every unparsed or failed run of the last --days")
    rp.add_argument("--days", type=float, default=7)
    rr = commands.add_parser("replay", help="source runs played again with today's code, fetch included; no network")
    rr.add_argument("runs", nargs="*", type=int, help="run ids from `travelops review`")
    rr.add_argument("--failed", action="store_true", help="every unparsed or failed run of the last --days")
    rr.add_argument("--days", type=float, default=7)
    rr.add_argument("--json", action="store_true")
    oc = commands.add_parser("outcome", help="keep what the human chose or bought, and what they paid")
    oc.add_argument("status", choices=("chosen", "booked", "rejected"))
    oc.add_argument("choice", help="what was chosen, in a few words")
    oc.add_argument("--search-id")
    oc.add_argument("--seller")
    oc.add_argument("--source")
    oc.add_argument("--quoted", type=float, help="the price travel-ops gave")
    oc.add_argument("--quoted-currency")
    oc.add_argument("--paid", type=float, help="the total at the payment step")
    oc.add_argument("--paid-currency")
    oc.add_argument("--note")
    e = commands.add_parser("eval", help="check an agent's answers to a recorded scenario; no network")
    e.add_argument("scenario", help="a directory under evals/scenarios")
    e.add_argument("run", help="a directory with turn-N.md and turn-N.trace.jsonl")
    from .repair import arguments as repair_arguments

    repair_arguments(commands.add_parser("repair", help="tickets for what broke, an agent's patch, gates on it"))
    return p


def amount(value):
    return f"{value['amount']} {value['currency']}" if value else "conversion unavailable"


def reports(console, source_reports):
    for report in source_reports:
        console.print(
            f"{report['source']}: {report['status']} — {report['reason'] or str(report['offers']) + ' offers'}; {report['requests']} requests",
            markup=False,
        )
        if cover := report.get("coverage"):
            console.print(f"  {coverage_line(cover)}", markup=False)
        for note in report["notes"]:
            console.print(f"  {note}", markup=False)


def coverage_line(cover: dict) -> str:
    """Whether everything under the ceiling was read, in one line a person checks first."""
    if cover.get("ceiling_eur") is None:
        return f"coverage: {cover['read']} read; no ceiling asked, so not everything the site has"
    counted = cover["counted"] if cover.get("counted") is not None else "?"
    mark = "complete" if cover["complete"] else "NOT complete"
    why = f" (stopped: {cover['why']})" if cover.get("why") else ""
    return f"coverage: {mark} — {cover['read']} read of {counted} the site counts under {cover['ceiling_eur']:.0f} EUR{why}"


def show(console, result, kind):
    if not result["cards"]:
        console.print("No priced offers returned.")
    for index, card in enumerate(result["cards"], 1):
        if kind == "flights":
            console.print(
                f"\n{index}. {' → '.join(card['route'])} | {card['duration_min']} min door to door", markup=False
            )
            if card["return_duration_min"] is not None:
                console.print(f"Return: {card['return_duration_min']} min door to door")
            for left, right in card["airport_changes"]:
                console.print(f"Airport change: {left} → {right}", markup=False)
            for name in ("entry_point", "return_entry_point"):
                if card.get(name):
                    at = card[name]
                    console.print(f"Enters {at['country']} at {at['city']} ({at['airport']})", markup=False)
            if card.get("bags_note"):
                console.print(card["bags_note"].capitalize(), markup=False)
            for label in ("outbound", "inbound"):
                for segment in card[label]:
                    console.print(
                        f"{label}: {segment['flight']} {segment['origin']} {segment['departs']} → {segment['destination']} {segment['arrives']}",
                        markup=False,
                    )
            for group in card["groups"]:
                for rank, fare in enumerate(group["fares"][:3]):
                    price = (
                        amount(fare["converted"]) + " (" + amount(fare["price"]) + ")"
                        if fare["converted"]
                        else amount(fare["price"])
                    )
                    console.print(
                        f"{'Best' if rank == 0 else 'Competitor'}: {price} | {fare['seller']} | {fare['cabin'] or 'cabin unknown'}",
                        markup=False,
                    )
                    bag = fare["baggage"]
                    pieces, kg = bag["checked"], bag["checked_kg"]
                    allowance = (
                        "not stated"
                        if pieces is None
                        else ("none" if pieces == 0 else f"{pieces} × {kg if kg is not None else '?'} kg")
                    )
                    tickets = {None: "not stated", 1: "one"}.get(fare.get("tickets"), "several")
                    console.print(
                        f"Checked bags: {allowance} ({group.get('bags', 'not_stated')}); carry-on: {bag['carry_on'] if bag['carry_on'] is not None else 'unknown'}; tickets: {tickets}",
                        markup=False,
                    )
                    console.print(
                        f"Seen: {fare['seen_at']}; refundable: {fare['refundable'] if fare['refundable'] is not None else 'unknown'}",
                        markup=False,
                    )
                    link = fare["link"]
                    console.print(f"{link['kind']}: {link['url']}" if link else "Link unavailable", markup=False)
                if len(group["fares"]) > 3:
                    console.print(f"Shown 3 of {len(group['fares'])} comparable seller fares; --json includes all.")
        elif kind == "ground":
            fare, rides = card["fares"][0], card["rides"]
            stops = " → ".join(f"{r['from']} {r['departs'][11:16]}" for r in rides)
            price = amount(fare["converted"] or fare["price"]) + (" from" if fare["price_from"] else "")
            console.print(
                f"\n{index}. {stops} → {rides[-1]['to']} {rides[-1]['arrives'][11:16]} | {'/'.join(card['modes'])}"
                f" | {price} | {fare['source']}",
                markup=False,
            )
            link = fare["link"]
            console.print(
                f"Seen: {fare['seen_at']}; " + (f"{link['kind']}: {link['url']}" if link else "Link unavailable"),
                markup=False,
            )
        else:
            stay = card["stay"]
            console.print(
                f"\n{index}. {stay['name']} | rating: {stay['rating'] if stay['rating'] is not None else 'unknown'}/10 | reviews: {stay['reviews'] if stay['reviews'] is not None else 'unknown'}",
                markup=False,
            )
            for rate in card["rates"]:
                console.print(
                    f"Total: {amount(rate['total'])}; per night: {amount(rate['per_night'])}; {card['nights']} nights",
                    markup=False,
                )
                if rate["converted"] and rate["converted"]["currency"] != rate["total"]["currency"]:
                    console.print(f"Converted total: {amount(rate['converted'])}", markup=False)
                console.print(
                    f"Cancellation cutoff: {rate['free_cancel_until'] or 'unknown'}; meals: {rate['meals'] or 'unknown'}; room: {rate['room'] or 'unknown'}",
                    markup=False,
                )
                console.print(f"Seen: {rate['seen_at']}; {rate['link']['kind']}: {rate['link']['url']}", markup=False)
            console.print("Photo: " + (stay["photos"][0] if stay["photos"] else "unknown"), markup=False)
    for entry in (result.get("filtered") or {}).get("by", []):
        if entry["hidden"] or entry.get("hidden_unknown"):
            console.print(
                f"Hidden by {entry['filter']} {entry['value']}: {entry['hidden']}"
                + (f", {entry['hidden_unknown']} more that do not say" if entry.get("hidden_unknown") else ""),
                markup=False,
            )
    shown = result.get("shown")
    if shown and shown["cards"] < shown["of"]:
        console.print(
            f"\nShown the {shown['cards']} cheapest of {shown['of']} cards; --limit N or --limit all for more.",
            markup=False,
        )
    console.print(f"\nConversion rates: {result['rates_day']}", markup=False)
    reports(console, result["sources"])


def signable() -> tuple[str, ...]:
    """Sources the user can sign in to: those that name their sign-in page."""
    return tuple(s.name for kind in KINDS.values() for s in kind.sources() if getattr(s, "sign_in_url", None))


async def login(app, name, console):
    source = next(s for kind in KINDS.values() for s in kind.sources() if s.name == name)
    console.print(
        f"A Chrome window opens on {name}. Sign in there yourself, then quit that Chrome (Cmd+Q on a Mac; closing "
        "the window is not enough there). travel-ops does not see or keep your password; its searches on this "
        "machine then run in that window's profile, as you.",
        markup=False,
    )
    await app.browser.login(name, source.sign_in_url)
    console.print(f"Kept: {app.browser.profile(name)}. Sign in again the same way when a search says so.", markup=False)
    return 0


async def doctor(app, live, console):
    from playwright.async_api import async_playwright

    checks = []

    def check(name, ok, detail, fix):
        checks.append(ok)
        console.print(f"{name}: {'ok' if ok else 'failed'} — {detail}" + ("" if ok else f"; {fix}"), markup=False)

    check("Python", sys.version_info >= (3, 12), sys.version.split()[0], "install Python 3.12 or newer")
    check("uv", bool(shutil.which("uv")), shutil.which("uv") or "not found", "install uv: https://docs.astral.sh/uv/")
    async with async_playwright() as p:
        try:
            sandbox = os.environ.get("TRAVELOPS_CHROME_SANDBOX") == "1"  # as the search starts it
            browser = await p.chromium.launch(channel="chrome", headless=True, chromium_sandbox=sandbox)
            version = browser.version
            await browser.close()
            check("Google Chrome", True, version, "")
        except Exception:
            check(
                "Google Chrome",
                False,
                "not found",
                "install Google Chrome (on Linux: uv run playwright install --with-deps chrome, as root); "
                "Booking needs it to pass the anti-bot check",
            )
    try:
        from camoufox.async_api import AsyncCamoufox

        # Started, not just found: on a bare Linux server the files are there but its system libraries are not.
        async with AsyncCamoufox(headless=True) as browser:
            check("Camoufox", True, browser.version, "")
    except Exception as exc:
        check(
            "Camoufox",
            False,
            (str(exc).splitlines() or ["did not start"])[0],
            "run uv run python -m camoufox fetch; on Linux also uv run playwright install-deps firefox, as root",
        )
    console.print(f"Home: {app.root} (TRAVELOPS_HOME to move it)", markup=False)
    profile = profile_path(app.root)
    console.print(
        f"Profile: {profile}" + ("" if profile.is_file() else " — not found, the engine's defaults apply"),
        markup=False,
    )
    path = data_dir(app.root)
    probe = path / ".write-check"
    try:
        probe.write_text("check")
        probe.unlink()
        check("Data directory", True, str(path), "")
    except OSError as exc:
        check("Data directory", False, str(exc), "set TRAVELOPS_DATA to a writable directory")
    try:
        rates = await load_rates(app.net)
        check("Rates feed", True, rates.day, "")
    except Exception as exc:
        check(
            "Rates feed",
            False,
            f"{type(exc).__name__}: {exc}",
            "check connectivity to open.er-api.com; no conversion is invented",
        )
    if live:
        # One search per source, through the same limiter as any search: a quarantined source reports that
        # and is not asked again until its rest is over.
        depart = date.today() + timedelta(days=40)
        from .search import deadline

        jobs = [(s, kind.sample(depart)) for kind in KINDS.values() for s in kind.sources()]
        results = await asyncio.gather(*(run_source(s, q, app.ctx, deadline(s, q, app.ctx, 120)) for s, q in jobs))
        source_reports = [report for _, report in results]
        from dataclasses import asdict

        reports(console, [asdict(report) for report in source_reports])
        checks.extend(r.status in (Status.OK, Status.EMPTY) for r in source_reports)
    return 0 if all(checks) else 1


async def watch(app, args):
    from mcp.server.mcpserver.exceptions import ToolError

    from .mcp import Tools
    from .watch import run_due

    tools = Tools(app)
    try:
        if args.action == "add":
            out = await tools.watch_price(
                args.kind, args.arguments, args.filters, args.below, args.drop, args.every, args.currency
            )
        elif args.action == "list":
            out = await tools.watches(include_stopped=args.all)
        elif args.action == "stop":
            out = await tools.stop_watch(args.watch_id)
        elif args.action == "alerts":
            out = await tools.watch_alerts(take=not args.peek)
        else:
            while True:
                stamp = datetime.now().isoformat(timespec="minutes")
                await run_due(tools, app.watches, lambda line: print(f"[{stamp}] {line}", flush=True))
                if not args.every_minutes:
                    return 0
                await asyncio.sleep(max(5.0, args.every_minutes) * 60)
    except ToolError as exc:
        raise ValueError(str(exc)) from exc
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def write_atomic(path: Path, value) -> None:
    """The whole JSON or nothing: written beside the file, then renamed over it. A run killed halfway leaves the
    file as it was, never empty or cut."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".part", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(value, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def summary(result: dict) -> str:
    """A result in one line: its id, how many cards, the cheapest, who did not answer, whether it is whole."""
    if isinstance(result.get("searches"), list):  # cut short with several searches under way
        return " | ".join(summary(part) for part in result["searches"]) or "PARTIAL: nothing had arrived"
    if isinstance(result.get("flights"), dict):  # a trip
        return " | ".join(f"{name} {summary(result[name])}" for name in ("flights", "stays") if result.get(name))
    from .serialize import row

    shown = result.get("shown") or {}
    line = f"{result.get('search_id', '?')}: {shown.get('of', len(result.get('cards') or []))} cards"
    if result.get("cards"):
        price = row(result["cards"][0], result["currency"]).get("price")
        if price:
            line += f", cheapest {price[0]} {price[1]}" + (f" ({price[2]})" if len(price) > 2 and price[2] else "")
    problems = (result.get("report") or {}).get("problems") or []
    if problems:
        line += "; not answered: " + ", ".join(f"{p['source']} {p['status']}" for p in problems)
    if result.get("partial") or result.get("unfinished"):
        line += "; PARTIAL"
    return line


def emit(args, result: dict, on_screen=None) -> None:
    """Where a result goes: whole to --out, with a line to say so; as JSON with --json, or when it has no screen
    form; else on screen."""
    out = getattr(args, "out", None)
    if out:
        write_atomic(out, result)
        print(f"{summary(result)}; written to {out}", flush=True)
    if getattr(args, "json", False) or (on_screen is None and not out):
        print(json.dumps(result, ensure_ascii=False), flush=True)
    elif on_screen is not None and not out:
        on_screen(result)


def view_limit(args):
    """Cards in full: as asked, all for `all`, else 15 on screen and a few more in JSON."""
    if args.limit == "all":
        return None
    if args.limit:
        return args.limit
    return JSON_LIMIT if getattr(args, "json", False) or getattr(args, "out", None) else 15


def wait_line(seconds: float, by_source: dict[str, float]) -> str:
    """The wait ahead as a person plans around it: minutes, the clock time it should end by, and which source makes
    it that long."""
    if seconds < 1:
        return "Expected wait: no request spacing ahead; only the servers' response time."
    line = (
        f"Expected wait: about {minutes(seconds)} of request spacing, done by about {until(time.time() + seconds)}; "
        "server response time is additional."
    )
    ranked = sorted(by_source.items(), key=lambda item: -item[1])
    if len(ranked) > 1 and ranked[0][1] >= 60:
        line += f" {ranked[0][0]} sets it ({minutes(ranked[0][1])}); next is {ranked[1][0]} ({minutes(ranked[1][1])})."
    return line


def ready(app, seconds: float, by_source: dict[str, float], yes: bool) -> bool:
    """Say the wait, and whether another process spends the same request budgets; ask when the wait is long and
    someone is there to answer."""
    err = Console(stderr=True)
    err.print(wait_line(seconds, by_source), markup=False)
    if warning := shared_budgets(Running(getattr(app, "data", None)).others()):
        err.print(f"Warning: {warning}", markup=False)
    if seconds > app.profile.confirm_over_seconds and sys.stdin.isatty() and not yes:
        return input("Continue? [y/N] ").strip().lower() in ("y", "yes")
    return True


class Stop:
    """SIGINT and SIGTERM cancel the command instead of killing it, so that it can still write what has arrived.
    `signal` names the one that came."""

    def __init__(self):
        self.signal: str | None = None
        self.installed: list = []

    def __enter__(self):
        self.loop, self.task = asyncio.get_running_loop(), asyncio.current_task()
        for number in (signal.SIGINT, signal.SIGTERM):
            try:
                self.loop.add_signal_handler(number, self._stop, number)
                self.installed.append(number)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        return self

    def _stop(self, number):
        if self.signal is None:
            self.signal = number.name
            self.task.cancel()
        else:
            # A second signal while the first is still being handled: whatever hangs, the person wants out now.
            os._exit(128 + number)

    def __exit__(self, *exc):
        for number in self.installed:
            self.loop.remove_signal_handler(number)

    def caught(self) -> bool:
        """Whether the cancellation being handled is this signal's; the task may go on afterwards."""
        if self.signal is None:
            return False
        self.task.uncancel()
        return True

    def code(self) -> int:
        return 128 + getattr(signal, self.signal or "SIGINT").value


def stopped(app, searches: Searches, limit, name: str, bars: dict | None = None) -> dict:
    """What the searches cut short by a signal had found, as one result marked PARTIAL."""
    found = []
    for ident, kind in searches.underway.items():
        stored = app.results.get(ident)
        if stored is not None:
            found.append(searches.view(kind, stored, limit, **(bars or {})))
    note = (
        f"PARTIAL: stopped by {name} before every source answered; sources marked unfinished were not heard from. "
        "`travelops resume <search_id>` asks them again."
    )
    Console(stderr=True).print(note, markup=False)
    if len(found) == 1:
        return dict(found[0], partial=note)
    return {"partial": note, "searches": found}


async def search(app, args, console):
    """flights, stays, ground: one search with new prices, kept in memory for an agent's follow-up questions."""
    searches = Searches(app)
    kind = args.command
    query = searches.kind(kind).read(app.profile, vars(args))
    estimate = searches.estimate(kind, [query], args.sources, args.currency, refresh=True)
    by_source = searches.estimate_by_source(kind, [query], args.sources, args.currency, refresh=True)
    if not ready(app, estimate, by_source, args.yes):
        return 0
    bars = {"max_total": args.max_total, "min_rating": args.min_rating} if kind == "stays" else {}
    if kind == "stays" and query.must_have:
        bars["must_have"] = list(query.must_have)
    with Stop() as stop:
        try:
            (stored,) = await searches.run(
                kind, [query], sources=args.sources, currency=args.currency, refresh=True, confirm=True
            )
        except asyncio.CancelledError:
            if not stop.caught():
                raise
            emit(args, stopped(app, searches, view_limit(args), stop.signal, bars), lambda r: show(console, r, kind))
            return stop.code()
    emit(args, searches.view(kind, stored, view_limit(args), **bars), lambda r: show(console, r, kind))
    return 0


def flag_type(annotation):
    """The plain type of a tool parameter: int, float, bool, str or list."""
    plain = [a for a in typing.get_args(annotation) if a is not type(None)] or [annotation]
    return list if typing.get_origin(plain[0]) is list else plain[0]


def flag_filters(method, words: list[str]) -> dict:
    """Filters typed as flags after the search id (--max-stops 0 --checked-bag --airlines TK,PC), read by the
    types of the refine tool's own parameters. A flag of a yes-or-no filter alone means yes."""
    parameters = {n: p for n, p in inspect.signature(method).parameters.items() if n not in ("search_id", "limit")}
    known = ", ".join("--" + n.replace("_", "-") for n in parameters)
    out, index = {}, 0
    while index < len(words):
        word = words[index]
        name, given, value = word[2:].partition("=") if word.startswith("--") else ("", "", "")
        name = name.replace("-", "_")
        if name not in parameters:
            raise ValueError(f"{word!r} is not a filter of this view; it takes {known}")
        kind = flag_type(parameters[name].annotation)
        if not given:
            following = words[index + 1] if index + 1 < len(words) else None
            if kind is bool and (following is None or following.startswith("--")):
                value = "true"
            elif following is None:
                raise ValueError(f"{word} needs a value")
            else:
                value, index = following, index + 1
        index += 1
        if kind is bool:
            if value.lower() not in ("true", "yes", "1", "false", "no", "0"):
                raise ValueError(f"{word}: {value!r} is not true or false")
            out[name] = value.lower() in ("true", "yes", "1")
        elif kind is list:
            out[name] = [part.strip() for part in value.split(",") if part.strip()]
        else:
            try:
                out[name] = kind(value)
            except ValueError:
                raise ValueError(f"{word}: {value!r} is not a {getattr(kind, '__name__', kind)}") from None
    return out


async def refine(app, args) -> int:
    """The refine tool from the command line: another view of a search in memory, no request to any site."""
    from .mcp import Tools

    tools = Tools(app, Searches(app))
    stored = app.results.get(args.search_id)
    if stored is None:
        raise ValueError(f"no search {args.search_id!r} in memory (results are kept for 7 days); search again")
    method = getattr(tools, tools.searches.kind(stored.kind).refine_tool)
    filters = dict(args.filters or {}, **flag_filters(method, getattr(args, "extra", [])))
    allowed = set(inspect.signature(method).parameters) - {"search_id", "limit"}
    if unknown := sorted(set(filters) - allowed):
        raise ValueError(f"a {stored.kind} view has no filter {', '.join(unknown)}; it takes {', '.join(sorted(allowed))}")
    emit(args, tools.searches.refine(stored.kind, stored.id, None if args.limit == "all" else args.limit, **filters))
    return 0


async def resume(app, args, console) -> int:
    """Ask again the sources of a search that did not answer, into the same search_id."""
    searches = Searches(app)
    plan = searches.resumption(args.search_id)
    kind = plan.stored.kind
    if plan.again:
        searching = searches.kind(kind)
        by_source = {
            s.name: plan.wait + searching.estimate(plan.plan["query"], [s], app.limiter, app.net.exit)
            for s in searching.sources(plan.again)
        }
        err = Console(stderr=True)
        err.print(f"Asking again: {', '.join(plan.again)}", markup=False)
        if plan.wait:
            err.print(f"{plan.why()}: {minutes(plan.wait)} from now.", markup=False)
        for name, moment in plan.later.items():
            err.print(f"{name} is left as it was: it may be asked again from {until(moment)}.", markup=False)
        if not ready(app, plan.seconds, by_source, args.yes):
            return 0
    with Stop() as stop:
        try:
            stored = await searches.resume(args.search_id, confirm=True)
        except asyncio.CancelledError:
            if not stop.caught():
                raise
            emit(args, stopped(app, searches, view_limit(args), stop.signal), lambda r: show(console, r, kind))
            return stop.code()
    result = searches.view(kind, stored, view_limit(args))
    result["resumed"] = stored.result.get("resumed")
    emit(args, result, lambda r: show(console, r, kind))
    return 0


def batch_entries(path: Path, profile) -> list[dict]:
    """The searches of a batch file, every one checked before the first is sent: a wrong date in the fifth must
    not wait for four searches to say so. `out` is relative to the batch file's folder."""
    from .mcp import Tools

    try:
        entries = yaml.safe_load(path.read_text())  # YAML reads JSON too
    except yaml.YAMLError as exc:
        raise ValueError(f"{path} is neither YAML nor JSON: {exc}") from exc
    if isinstance(entries, dict) and "searches" in entries:
        entries = entries["searches"]
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{path} must hold a non-empty list of searches")
    checked, outs = [], set()
    for number, entry in enumerate(entries, 1):
        where = f"{path.name}, search {number}"
        if not isinstance(entry, dict) or set(entry) - {"kind", "arguments", "out", "limit", "refresh"}:
            raise ValueError(f"{where}: an entry has kind, arguments and out, and may have limit and refresh")
        kind, arguments = entry.get("kind"), entry.get("arguments")
        if kind not in (*KINDS, "trip"):
            raise ValueError(f"{where}: kind must be one of {', '.join((*KINDS, 'trip'))}")
        if not isinstance(arguments, dict):
            raise ValueError(f"{where}: arguments must be a mapping, as the search_{kind} tool takes them")
        arguments = dict(arguments)
        for name in DATES:
            if name not in arguments:
                continue
            value = arguments[name]
            if isinstance(value, date):  # YAML reads an unquoted date as a date
                value = arguments[name] = value.isoformat()
            if value is None and name in ("return_date", "checkout"):
                continue
            try:
                day(value if isinstance(value, str) else repr(value))
            except argparse.ArgumentTypeError as exc:
                raise ValueError(f"{where}: {name}: {exc}") from None
        if set(arguments) & {"confirm", "limit", "refresh"}:
            raise ValueError(f"{where}: confirm, limit and refresh belong to the entry, not its arguments")
        try:
            inspect.signature(getattr(Tools, f"search_{kind}")).bind(None, **arguments)
            if kind != "trip":
                KINDS[kind].read(profile, arguments)
        except (TypeError, KeyError) as exc:
            raise ValueError(f"{where}: arguments: {exc}") from None
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from None
        try:
            out = path.parent / out_file(entry.get("out") if isinstance(entry.get("out"), str) else "")
        except argparse.ArgumentTypeError as exc:
            raise ValueError(f"{where}: out: {exc}") from None
        if out.resolve() in outs:
            raise ValueError(f"{where}: {out} is the out file of an earlier search too")
        outs.add(out.resolve())
        limit = entry.get("limit", JSON_LIMIT)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError(f"{where}: limit must be an integer from 1 to 100")
        refresh = entry.get("refresh", True)
        if not isinstance(refresh, bool):
            raise ValueError(f"{where}: refresh must be true or false")
        checked.append({"kind": kind, "arguments": arguments, "out": out, "limit": limit, "refresh": refresh})
    return checked


async def batch(app, args) -> int:
    """Searches one after another in one process, under one limiter, each written whole to its own file with a
    line to say what it found. One that fails is said and the others go on."""
    from mcp.server.mcpserver.exceptions import ToolError

    from .mcp import Tools

    entries = batch_entries(args.file, app.profile)
    searches = Searches(app)
    tools = Tools(app, searches)
    total, by_source, trips = 0.0, {}, 0
    for entry in entries:
        if entry["kind"] == "trip":
            trips += 1
            continue
        arguments = entry["arguments"]
        query = KINDS[entry["kind"]].read(app.profile, arguments)
        asked = (entry["kind"], [query], arguments.get("sources"), arguments.get("currency"))
        total += searches.estimate(*asked, refresh=entry["refresh"])
        for name, seconds in searches.estimate_by_source(*asked, refresh=entry["refresh"]).items():
            by_source[name] = by_source.get(name, 0.0) + seconds
    Console(stderr=True).print(
        f"{len(entries)} searches, one after another" + (f"; the {trips} trips are not in the estimate" if trips else ""),
        markup=False,
    )
    if not ready(app, total, by_source, args.yes):
        return 0
    failed = 0
    with Stop() as stop:
        for number, entry in enumerate(entries, 1):
            label = f"[{number}/{len(entries)}] {entry['kind']} → {entry['out']}"
            searches.underway.clear()  # one that failed before is not this one's partial result
            try:
                result = await getattr(tools, f"search_{entry['kind']}")(
                    **entry["arguments"], confirm=True, refresh=entry["refresh"], limit=entry["limit"]
                )
            except asyncio.CancelledError:
                if not stop.caught():
                    raise
                result = stopped(app, searches, entry["limit"], stop.signal)
                write_atomic(entry["out"], result)
                print(f"{label}: {summary(result)}", flush=True)
                if number < len(entries):
                    print(f"Not run: searches {number + 1} to {len(entries)}", flush=True)
                return stop.code()
            except (ToolError, ValueError) as exc:
                failed += 1
                print(f"{label}: FAILED — {exc}", flush=True)
                continue
            write_atomic(entry["out"], result)
            print(f"{label}: {summary(result)}", flush=True)
    return 1 if failed else 0


async def execute(args):
    app = build(home(), getattr(args, "proxy", None))
    console = Console()
    if stray := stray_profile(app.root):
        Console(stderr=True).print(
            f"{stray} is not read: the profile is {profile_path(app.root)} (TRAVELOPS_HOME to use this folder)",
            markup=False,
        )
    calling, started, ended = CALLER.set(f"cli:{args.command}"), time.monotonic(), "ok"
    try:
        code = await dispatch(app, args, console)
        ended = "ok" if not code else f"exit {code}"
        return code
    except BaseException as exc:
        ended = type(exc).__name__
        raise
    finally:
        CALLER.reset(calling)
        if app.journal is not None and args.command not in ("review", "reparse", "replay", "repair"):
            # A proxy's address can carry its password: it is not kept.
            asked = {
                k: v for k, v in vars(args).items() if k not in ("command", "extra", "proxy") and v not in (None, False)
            }
            app.journal.tool(f"cli:{args.command}", asked, round((time.monotonic() - started) * 1000, 1), ended)
        await app.close()


async def dispatch(app, args, console) -> int:
    """The command asked for, run on the app; its exit code."""
    if args.command == "review":
        return journal_review(app, args)
    if args.command == "reparse":
        return journal_reparse(app, args)
    if args.command == "replay":
        return await journal_replay(app, args)
    if args.command == "outcome":
        return journal_outcome(app, args)
    if args.command == "sources":
        if args.reset:
            app.limiter.reset(args.reset)
            console.print(f"Reset {args.reset}", markup=False)
        for kind in KINDS.values():
            console.print(f"Known {kind.name}: " + ", ".join(s.name for s in kind.sources()))
        for bucket, interval, until in app.limiter.overview():
            console.print(
                f"{bucket}: interval {interval:.1f}s; quarantine {max(0, until - time.time()):.0f}s remaining",
                markup=False,
            )
        return 0
    if args.command == "doctor":
        return await doctor(app, args.live, console)
    if args.command == "login":
        return await login(app, args.source, console)
    if args.command == "watch":
        return await watch(app, args)
    if args.command == "refine":
        return await refine(app, args)
    if args.command == "resume":
        return await resume(app, args, console)
    if args.command == "batch":
        return await batch(app, args)
    if args.command == "airports":
        from .geo import airports_near, locate, place_json

        places = await locate(app.net, args.place, args.country)
        if not places:
            raise ValueError("place not found; write it in Latin script and add --country")
        here = places[0]
        print(
            json.dumps(
                {"place": place_json(here), "airports": airports_near(here.lat, here.lon, args.radius)},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.command == "trip":
        from .trip import plan_trip, search_trip

        plan = await plan_trip(
            app,
            args.origin,
            args.place,
            args.depart,
            args.return_date,
            checkout=args.checkout,
            flex_days=args.flex_days,
            separate=args.separate,
            country=args.country,
            airports=args.airports,
            max_airports=args.max_airports,
            adults=args.adults,
        )
        searches = Searches(app)
        currency = searches.currency(args.currency)
        # A command typed by a human is a request for new prices.
        estimate = plan.estimate(searches, currency, refresh=True)
        by_source: dict[str, float] = {}
        for kind, queries in (("flights", plan.flight_queries()), ("stays", [plan.stays] if plan.stays else [])):
            for name, seconds in searches.estimate_by_source(kind, queries, currency=currency, refresh=True).items():
                by_source[name] = max(seconds, by_source.get(name, 0.0))
        Console(stderr=True).print(
            f"{plan.place.label()}: airports {', '.join(plan.flights.destinations)}", markup=False
        )
        if not ready(app, estimate, by_source, args.yes):
            return 0
        with Stop() as stop:
            try:
                result = await search_trip(
                    searches, plan, currency, limit=args.limit, max_stops=args.max_stops, refresh=True
                )
            except asyncio.CancelledError:
                if not stop.caught():
                    raise
                emit(args, stopped(app, searches, args.limit, stop.signal))
                return stop.code()
        emit(args, result)
        return 0
    return await search(app, args, console)


def journal_review(app, args) -> int:
    from .review import review
    from .sources import RULES

    if app.journal is None:
        raise ValueError("this run keeps no journal (a replay)")
    report = review(app.journal, args.days, args.baseline_days, watches=app.watches, rules=RULES)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, default=str))
    else:
        print(review_text(report))
    return 0


def review_text(report: dict) -> str:
    """The review in lines a person reads: alerts first, then each source, then quality, prices and use."""
    from collections import Counter

    lines = [f"Review of the last {report['window']['days']:g} days (code {', '.join(report['window']['versions']) or '-'})"]
    lines.append(f"Alerts: {len(report['alerts'])}")
    for alert in report["alerts"]:
        where = f" {alert['source']}" if alert.get("source") else ""
        lines.append(f"  ! {alert['rule']}{where}: {alert.get('detail', '')}")
        if alert.get("evidence"):
            lines.append(f"      evidence: {json.dumps(alert['evidence'], ensure_ascii=False, default=str)[:400]}")
    lines.append("Sources:")
    for name, s in report["sources"].items():
        lines.append(
            f"  {name}: {s['runs']} runs, success {s['success_rate']}, refused {s['refused_rate']}, broken "
            f"{s['broken_rate']}, p50 {s['seconds_p50']} s, p95 {s['seconds_p95']} s, {s['requests']} requests, "
            f"{s['offers_per_request']} offers a request"
        )
    quality = report["quality"]
    lines.append(
        f"Quality: {quality['cards']} cards, {quality['cards_on_several_sources_share']} on several sources, "
        f"spread median {quality['spread_median']}"
    )
    for name, q in quality["by_source"].items():
        worst = sorted(q["unknown_share"].items(), key=lambda item: -item[1])[:3]
        lines.append(
            f"  {name}: {q['offers']} offers, {q['invalid']} impossible, {q['outliers']} far under the rest, "
            f"{q.get('outliers_high', 0)} far over; most "
            f"unknown: {', '.join(f'{f} {v}' for f, v in worst) or '-'}"
        )
    accuracy = report["accuracy"]
    lines.append(
        f"Prices seen again: {accuracy['seen_again']}, risen {accuracy['rose_share']}, median change "
        f"{accuracy['change_median']}; outcomes {dict(accuracy['outcomes'])}, paid against quoted median "
        f"{accuracy['paid_against_quoted_median']}"
    )
    use = report["usage"]
    lines.append(
        f"Use: searches {use['searches']}, from memory {use['memory_share']}, searched again within 30 min "
        f"{use['searched_again_within_30_min']}, views {use['views']} ({use['views_with_nothing']} empty, "
        f"{use['stale_views']} stale), asked to confirm {use['asked_to_confirm']} (confirmed {use['confirmed']})"
    )
    for name, t in use["tools"].items():
        lines.append(f"  {name}: {t['calls']} calls, {t['errors']} errors, p50 {t['ms_p50']} ms")
    if report.get("watches"):
        w = report["watches"]
        lines.append(f"Watches: {w['active']} active, overdue {w['overdue'] or '-'}, alerts waiting {w['alerts_waiting']}")
    lines.append(f"Failures: {len(report['failures'])}")
    # One line per break: the same cause and reason on other dates and routes is the same break.
    breaks = Counter(f["key"] for f in report["failures"])
    for key, count in breaks.most_common(10):
        lines.append(f"  break {key} ({count} runs)")
    for f in report["failures"][:20]:
        lines.append(
            f"  run {f['run']} {f['source']} {f['status']} [{f['cause']}]: {f['reason'][:100]}  "
            f"{f['replay'] or 'no answer kept'}"
        )
    return "\n".join(lines)


def journal_reparse(app, args) -> int:
    from .journal import DAY, reparse

    if app.journal is None:
        raise ValueError("this run keeps no journal (a replay)")
    runs = list(args.runs)
    if args.failed:
        since = app.journal.clock() - args.days * DAY
        runs += [
            row[0]
            for row in app.journal.db.execute(
                "SELECT id FROM runs WHERE at >= ? AND status IN ('unparsed', 'failed')"
                " AND id IN (SELECT run_id FROM answers) ORDER BY id",
                (since,),
            )
        ]
    if not runs:
        raise ValueError("name runs, or pass --failed")
    fixed = 0
    for run in dict.fromkeys(runs):
        try:
            found = reparse(app.journal, run)
        except ValueError as exc:
            print(f"run {run}: {exc}")
            continue
        fixed += found["fixed"]
        then, now = found["then"], found["now"]
        print(
            f"run {run} {found['source']} {found['label']}: then {then['status']} ({then['offers']} offers), now "
            f"{now['status']} ({now.get('offers', 0)} offers){'  FIXED' if found['fixed'] else ''}"
            + (f": {now['reason'][:160]}" if now.get("reason") else "")
        )
    print(f"{fixed} of {len(dict.fromkeys(runs))} runs parse now that did not")
    return 0


async def journal_replay(app, args) -> int:
    from .journal import DAY, replay_run

    if app.journal is None:
        raise ValueError("this run keeps no journal (a replay)")
    runs = list(args.runs)
    if args.failed:
        since = app.journal.clock() - args.days * DAY
        runs += [
            row[0]
            for row in app.journal.db.execute(
                "SELECT id FROM runs WHERE at >= ? AND status IN ('unparsed', 'failed') ORDER BY id", (since,)
            )
        ]
    if not runs:
        raise ValueError("name runs, or pass --failed")
    found = []
    for run in dict.fromkeys(runs):
        try:
            found.append(await replay_run(app.journal, app.net.cache, run))
        except ValueError as exc:
            found.append({"run": run, "replayable": False, "now": {"status": "not_replayable", "reason": str(exc)}})
    if args.json:
        print(json.dumps(found, ensure_ascii=False, default=str))
        return 0
    for f in found:
        then, now = f.get("then") or {}, f["now"]
        print(
            f"run {f['run']} {f.get('source', '')} {f.get('label', '')}: then {then.get('status')} "
            f"({then.get('offers')} offers), now {now['status']} ({now.get('offers', 0)} offers)"
            + ("  FIXED" if f.get("fixed") else "")
            + (f" [{f['how']}]" if f.get("how") else "")
            + (f": {now['reason'][:160]}" if now.get("reason") else "")
        )
    print(f"{sum(bool(f.get('fixed')) for f in found)} of {len(found)} runs work now that did not")
    return 0


def journal_outcome(app, args) -> int:
    if app.journal is None:
        raise ValueError("this run keeps no journal (a replay)")
    ident = app.journal.outcome(
        args.search_id,
        args.status,
        args.choice,
        seller=args.seller,
        source=args.source,
        quoted=args.quoted,
        quoted_currency=(args.quoted_currency or "").upper() or None,
        paid=args.paid,
        paid_currency=(args.paid_currency or "").upper() or None,
        note=args.note,
    )
    print(f"outcome {ident} kept")
    return 0


def main(argv=None):
    commands = parser()
    args, extra = commands.parse_known_args(argv)
    if extra and args.command != "refine":
        commands.error(f"unrecognized arguments: {' '.join(extra)}")
    args.extra = extra  # a view's filters, as flags after the search id
    try:
        if args.command == "mcp":
            from .mcp import create_server, serve_http

            server = create_server(home(), within=args.answer_within or None if args.http else None)
            if args.http:
                serve_http(server, args.host, args.port)
            else:
                server.run(transport="stdio")
            return 0
        if args.command == "repair":
            from .repair import command

            return command(args)
        if args.command == "eval":
            from .evals import check_run

            report = check_run(Path(args.scenario), Path(args.run))
            for turn in report:
                verdict = "pass" if not turn["failures"] else "FAIL"
                print(f"turn {turn['turn']}: {verdict} — calls: {', '.join(turn['calls']) or 'none'}")
                for failure in turn["failures"]:
                    print(f"  - {failure}")
            return 1 if any(turn["failures"] for turn in report) else 0
        return asyncio.run(execute(args))
    except (ValueError, OSError) as exc:
        Console(stderr=True).print(f"Error: {exc}", markup=False)
        return 2
    except KeyboardInterrupt:
        return 130
