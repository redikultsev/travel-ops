"""The journal read back: how each source has been doing, what its offers leave unknown, how far prices moved
between a search and the same search made again and between what was quoted and what was paid, how the tools are
used, and what needs attention now. Rules for alerts count runs, not rates over time: one person's searches are
too few for a rate per hour to mean anything (Google's SRE workbook on low-traffic services).

Every figure is computed from the journal alone, so `travelops review` can be read by a person or by an agent
that then replays the failed runs (`travelops reparse`) against a fix."""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
from collections import Counter, defaultdict

from .journal import DAY, Journal

BROKEN = ("unparsed", "failed")

# The site's own doing, in the words the sources and `net/` use for it: an answer code that is not a result, a
# cookie consent or unusual-traffic page, an anti-bot check, a refusal.
SITE = re.compile(
    r"\bHTTP \d{3}\b|consent|unusual.traffic|/sorry/|captcha|anti-bot|challenge|refused|too many requests"
    r"|did not issue a session",
    re.IGNORECASE,
)
# A Python exception named at the start of a failed run's reason (`KeyError: 'price'`): ours.
EXCEPTION = re.compile(r"^\w*(Error|Exception|Offline)\b:")


def cause(status: str, reason: str) -> str:
    """Whose a run's failure is, from its status and the words of its reason: "site" (the site answered with
    something other than a result, or refused), "budget" (our own request budget), "network" (no connection, no
    answer in time), "ours" (our bug), "shape" (an answer the parser does not know: a repair), "config" (a
    question the source is not verified for, or the user's sign-in to it ended); "" when nothing failed. Only
    "ours" and "shape" are repaired."""
    reason = reason or ""
    if status in ("ok", "empty", "unfinished"):
        return ""
    if status == "throttled":
        return "budget"
    if status in ("unreachable", "timeout"):
        return "network"
    if status in ("not_configured", "signed_out"):
        return "config"
    if status == "blocked":
        return "site"
    if status == "failed":
        if reason.startswith("our bug") or EXCEPTION.match(reason):
            return "ours"
        return "site" if SITE.search(reason) else "ours"
    return "site" if SITE.search(reason) else "shape"


def break_key(source: str, cause: str, reason: str) -> str:
    """One break across its runs: the source, the cause and the reason without what changes from run to run
    (links, quoted values, routes, ids, numbers), so the same break on other dates, routes and pages is one key."""
    text = (reason or "").removeprefix("answer not understood: ")
    text = re.sub(r"https?://\S+", "<url>", text)
    text = re.sub(r"'[^']*'|\"[^\"]*\"", "?", text)
    text = re.sub(r"\b[A-Z]{3}-[A-Z]{3}\b", "R", text)
    text = re.sub(r"\b(?=[\w-]*\d)[\w-]{8,}\b", "#", text)
    text = re.sub(r"\d+", "#", text)
    text = re.sub(r"\s+", " ", text).strip()[:80]
    return f"{source}:{cause}:{text}"


def asked(run: dict) -> bool:
    """Whether the site itself was asked: not when our own budget ran out first (throttled), when no connection
    was made (unreachable), or when the source was resting after a block and sent nothing."""
    if run["status"] in ("throttled", "unreachable", "not_configured", "unfinished"):
        return False
    return not (run["status"] == "blocked" and not run["requests"])


def refused(run: dict) -> bool:
    """The site said no to a request we sent: a block, not a rest after one."""
    return run["status"] == "blocked" and bool(run["requests"])


# A price seen again counts as risen when it went up by more than this share, and by more than `RISE_UNITS` of its
# currency: Skyscanner counts a booked price above the shown one by more than $4 as inaccurate.
RISE_SHARE, RISE_UNITS = 0.02, 4.0


def _share(part: float, whole: float) -> float | None:
    return round(part / whole, 4) if whole else None


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 3)


def _rows(db: sqlite3.Connection, sql: str, values: tuple = ()) -> list[dict]:
    cursor = db.execute(sql, values)
    names = [c[0] for c in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def review(
    journal: Journal, days: float = 7, baseline_days: float = 28, watches=None, rules=None, failures: int | None = None
) -> dict:
    """What happened in the last `days`, against the `baseline_days` before them. `failures` caps how many broken
    runs are listed; their number is always given."""
    now = journal.clock()
    since, before = now - days * DAY, now - (days + baseline_days) * DAY
    db = journal.db
    runs = _rows(db, "SELECT * FROM runs WHERE at >= ? ORDER BY at", (before,))
    recent = [r for r in runs if r["at"] >= since]
    base = [r for r in runs if r["at"] < since]
    searches = _rows(db, "SELECT * FROM searches WHERE at >= ? ORDER BY at", (before,))
    for s in searches:
        s["summary"] = json.loads(s["summary"] or "{}")
    answered = {row[0] for row in db.execute("SELECT run_id FROM answers")}
    out = {
        "window": {"days": days, "baseline_days": baseline_days, "versions": sorted({r["version"] for r in recent})},
        "sources": sources(recent, base, rules),
        "quality": quality([s for s in searches if s["at"] >= since], [s for s in searches if s["at"] < since]),
        "accuracy": accuracy(db, searches, since),
        "usage": usage(db, since, searches),
        "watches": watch_health(watches, now) if watches is not None else None,
        "failures_total": sum(1 for r in recent if r["status"] in BROKEN),
        "failures": [
            {
                "run": r["id"],
                "source": r["source"],
                "label": r["label"],
                "status": r["status"],
                "reason": (r["reason"] or "")[:200],
                "cause": (why := cause(r["status"], r["reason"] or "")),
                "key": break_key(r["source"], why, r["reason"] or ""),
                "version": r["version"],
                "replay": f"travelops reparse {r['id']}" if r["id"] in answered else None,
            }
            for r in recent
            if r["status"] in BROKEN
        ][:failures],
    }
    out["alerts"] = alerts(out, runs, since, base) + silent([s for s in searches if s["at"] >= since], recent, runs)
    return out


def sources(recent: list[dict], base: list[dict], rules=None) -> dict:
    """Each source's health in the window: how its runs ended, how fast, what they cost and what they brought."""
    out = {}
    by = defaultdict(list)
    for r in recent:
        by[r["source"]].append(r)
    then = defaultdict(list)
    for r in base:
        then[r["source"]].append(r)
    for name, mine in sorted(by.items()):
        statuses = Counter(r["status"] for r in mine)
        sent = [r for r in mine if asked(r)]
        resting = sum(1 for r in mine if r["status"] == "blocked" and not r["requests"])
        seen: Counter = Counter()
        for r in mine:
            seen.update(json.loads(r["seen"] or "{}"))
        requests = sum(r["requests"] or 0 for r in mine)
        ok = [r for r in mine if r["status"] == "ok"]
        offers = sum(r["offers"] or 0 for r in mine)
        old = then.get(name, [])
        old_sent = [r for r in old if asked(r)]
        entry = {
            "runs": len(mine),
            "statuses": dict(statuses),
            # Rates among the runs that asked the site; our own budget, a lost connection and rests apart.
            "asked": len(sent),
            "success_rate": _share(statuses["ok"] + statuses["empty"], len(sent)),
            "empty_rate": _share(statuses["empty"], len(sent)),
            "refused_rate": _share(sum(1 for r in sent if refused(r)), len(sent)),
            "broken_rate": _share(sum(statuses[s] for s in BROKEN), len(sent)),
            "timeout_rate": _share(statuses["timeout"], len(sent)),
            "throttled_runs": statuses["throttled"],
            "unreachable_runs": statuses["unreachable"],
            "resting_runs": resting,
            "seconds_p50": _quantile([r["seconds"] for r in mine if r["seconds"] is not None], 0.5),
            "seconds_p95": _quantile([r["seconds"] for r in mine if r["seconds"] is not None], 0.95),
            "requests": requests,
            "requests_per_run": _share(requests, len(mine)),
            "offers_per_ok_run_median": statistics.median([r["offers"] or 0 for r in ok]) if ok else None,
            "offers_per_request": _share(offers, requests),
            "answers": {k: v for k, v in seen.items() if k.startswith("http_")},
            "from_cache": seen.get("cached", 0),
            "browser_pages": seen.get("browser_pages", 0),
            "waited_seconds": round(seen.get("waited_s", 0), 1),
            "baseline": {
                "runs": len(old),
                "success_rate": _share(sum(1 for r in old_sent if r["status"] in ("ok", "empty")), len(old_sent)),
                "refused_rate": _share(sum(1 for r in old_sent if refused(r)), len(old_sent)),
                "offers_per_ok_run_median": statistics.median([r["offers"] or 0 for r in old if r["status"] == "ok"])
                if any(r["status"] == "ok" for r in old)
                else None,
            },
        }
        if rules is not None:
            entry["budget"] = budget(mine, rules)
        out[name] = entry
    return out


def budget(mine: list[dict], rules) -> dict:
    """For each line of a source (`booking`, `booking/lookup`, `tutu/handshake`; per exit), the most requests it
    took in one of its own budget windows, against the window's size: each line has its own, as the limiter
    keeps them."""
    from .net.limiter import Rule

    by_line: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for r in mine:
        for key, count in json.loads(r["seen"] or "{}").items():
            if key.startswith("bucket:"):
                by_line[key[7:]].append((r["at"], count))
    out = {}
    for line, stamps in sorted(by_line.items()):
        rule = rules.get(line.split("@")[0]) or Rule()
        stamps.sort()
        most, start, inside = 0.0, 0, 0.0
        for at, count in stamps:
            inside += count
            while stamps[start][0] < at - rule.per:
                inside -= stamps[start][1]
                start += 1
            most = max(most, inside)
        out[line] = {"window": rule.window, "per_seconds": rule.per, "most": most, "share": _share(most, rule.window)}
    return out


def quality(recent: list[dict], base: list[dict]) -> dict:
    """What each source's offers leave unknown (share of None per field, weighted by offers), how many were
    impossible, far under or far over the card's other sellers, and how the sources overlap."""

    def fold(rows: list[dict]) -> dict:
        out: dict = {}
        for s in rows:
            for name, q in (s["summary"].get("by_source") or {}).items():
                into = out.setdefault(
                    name, {"offers": 0, "invalid": 0, "outliers": 0, "outliers_high": 0, "weighted": Counter()}
                )
                into["offers"] += q.get("offers", 0)
                into["invalid"] += q.get("invalid", 0)
                into["outliers"] += q.get("outliers", 0)
                into["outliers_high"] += q.get("outliers_high", 0)
                for field, share in (q.get("unknown_share") or {}).items():
                    into["weighted"][field] += share * q.get("offers", 0)
        for into in out.values():
            into["unknown_share"] = (
                {f: round(v / into["offers"], 4) for f, v in into.pop("weighted").items()} if into["offers"] else {}
            )
        return out

    now, then = fold(recent), fold(base)
    for name, q in now.items():
        q["baseline_unknown_share"] = then.get(name, {}).get("unknown_share", {})
    cards = sum(s["summary"].get("cards") or 0 for s in recent)
    shared = sum(s["summary"].get("cards_on_several_sources") or 0 for s in recent)
    spreads = [s["summary"]["spread_median"] for s in recent if s["summary"].get("spread_median") is not None]
    return {
        "by_source": now,
        "cards": cards,
        "cards_on_several_sources_share": _share(shared, cards),
        "spread_median": _quantile(spreads, 0.5),
    }


def accuracy(db, searches: list[dict], since: float) -> dict:
    """How far prices moved: the same question asked again (each card's cheapest price by source, the second time
    against the first), and what was paid against what travel-ops had quoted."""
    by_query: dict[tuple, list[dict]] = defaultdict(list)
    for s in searches:
        if s["summary"].get("prices"):
            by_query[(s["kind"], s["query"], s["currency"])].append(s)
    moves, rose, by_source = [], 0, defaultdict(lambda: {"seen_again": 0, "rose": 0})
    for found in by_query.values():
        for first, second in zip(found, found[1:]):
            if second["at"] < since:
                continue
            for key, sellers in second["summary"]["prices"].items():
                for source, price in sellers.items():
                    old = first["summary"]["prices"].get(key, {}).get(source)
                    if not old:
                        continue
                    change = price / old - 1
                    moves.append(change)
                    by_source[source]["seen_again"] += 1
                    if change > RISE_SHARE and price - old > RISE_UNITS:
                        rose += 1
                        by_source[source]["rose"] += 1
    outcomes = _rows(db, "SELECT * FROM outcomes WHERE at >= ?", (since,))
    paid = [
        o for o in outcomes if o["paid"] and o["quoted"] and (o["paid_currency"] or "") == (o["quoted_currency"] or "")
    ]
    gaps = [o["paid"] / o["quoted"] - 1 for o in paid]
    missed = []
    for o in outcomes:
        if o["status"] != "booked" or not o["search_id"] or not o["source"]:
            continue
        statuses = {
            row[0]
            for row in db.execute(
                "SELECT status FROM runs WHERE search_id = ? AND source = ?", (o["search_id"], o["source"])
            )
        }
        if statuses and "ok" not in statuses:
            missed.append({"outcome": o["id"], "source": o["source"], "statuses": sorted(statuses)})
    return {
        "seen_again": len(moves),
        "rose_share": _share(rose, len(moves)),
        "change_median": _quantile(moves, 0.5),
        "by_source": {k: {**v, "rose_share": _share(v["rose"], v["seen_again"])} for k, v in by_source.items()},
        "outcomes": Counter(o["status"] for o in outcomes),
        "paid_against_quoted_median": _quantile(gaps, 0.5),
        "paid_against_quoted_max": _quantile(gaps, 1.0),
        "paid_above_quoted": [
            {"outcome": o["id"], "seller": o["seller"], "quoted": o["quoted"], "paid": o["paid"]}
            for o in paid
            if o["paid"] > o["quoted"] * (1 + RISE_SHARE)
        ],
        "booked_where_the_source_failed": missed,
        "age_minutes_at_outcome_median": _quantile([o["age_minutes"] for o in outcomes if o["age_minutes"]], 0.5),
    }


def usage(db, since: float, searches: list[dict]) -> dict:
    """How the tools are used: calls, errors and time per tool; searches made and reused; what views asked for
    and hid; how old the prices were when looked at; confirmations and resumes."""
    tools = _rows(db, "SELECT * FROM tools WHERE at >= ?", (since,))
    views = _rows(db, "SELECT * FROM views WHERE at >= ?", (since,))
    reuses = db.execute("SELECT COUNT(*) FROM reuses WHERE at >= ?", (since,)).fetchone()[0]
    mine = [s for s in searches if s["at"] >= since]
    per_tool = {}
    for name in sorted({t["tool"] for t in tools}):
        calls = [t for t in tools if t["tool"] == name]
        per_tool[name] = {
            "calls": len(calls),
            "errors": sum(1 for t in calls if t["outcome"] not in ("ok", "needs_confirmation")),
            "ms_p50": _quantile([t["ms"] for t in calls], 0.5),
            "ms_p95": _quantile([t["ms"] for t in calls], 0.95),
            "error_types": dict(
                Counter(t["outcome"] for t in calls if t["outcome"] not in ("ok", "needs_confirmation"))
            ),
        }
    asked_to_confirm = [t for t in tools if t["outcome"] == "needs_confirmation"]
    confirmed = sum(
        1
        for t in asked_to_confirm
        if any(
            u["tool"] == t["tool"] and u["at"] > t["at"] and json.loads(u["arguments"] or "{}").get("confirm")
            for u in tools
        )
    )
    # The same question searched anew within half an hour without asking for new prices: memory would have answered.
    again, alike = 0, defaultdict(list)
    for s in mine:
        alike[(s["kind"], s["query"], s["currency"])].append(s)
    for found in alike.values():
        for a, b in zip(found, found[1:]):
            if b["at"] - a["at"] < 1800 and not b["refresh"]:
                again += 1
    hidden, filters = Counter(), Counter()
    for v in views:
        for name, count in json.loads(v["hidden"] or "{}").items():
            hidden[name] += count or 0
        filters.update(json.loads(v["filters"] or "{}").keys())
    viewed = {v["search_id"] for v in views}
    return {
        "tools": per_tool,
        "searches": dict(Counter(s["kind"] for s in mine)),
        "searches_by_caller": dict(Counter((s["caller"] or "?").split(":")[0] for s in mine)),
        "answered_from_memory": reuses,
        "memory_share": _share(reuses, reuses + len(mine)),
        "searched_again_within_30_min": again,
        "stopped": sum(1 for s in mine if s["stopped"]),
        "unfinished": sum(1 for s in mine if s["summary"].get("unfinished")),
        "shared_budgets": sum(1 for s in mine if s["summary"].get("shared_budgets")),
        "ambiguous_places": sum(1 for s in mine if s["summary"].get("ambiguous")),
        "seconds_p50": _quantile([s["seconds"] for s in mine if s["seconds"]], 0.5),
        "seconds_p95": _quantile([s["seconds"] for s in mine if s["seconds"]], 0.95),
        "views": len(views),
        "views_per_search": _share(len(views), len(viewed)),
        "views_with_nothing": sum(1 for v in views if v["of"] == 0),
        "stale_views": sum(1 for v in views if v["stale"]),
        "age_minutes_at_view_median": _quantile([v["age_minutes"] for v in views if v["age_minutes"] is not None], 0.5),
        "filters_asked": dict(filters.most_common()),
        "hidden_by_filter": dict(hidden.most_common()),
        "hidden_only_as_unknown": sum(v["hidden_unknown"] or 0 for v in views),
        "asked_to_confirm": len(asked_to_confirm),
        "confirmed": confirmed,
        "requests_per_booking": _share(
            db.execute("SELECT COALESCE(SUM(requests), 0) FROM runs WHERE at >= ?", (since,)).fetchone()[0],
            db.execute("SELECT COUNT(*) FROM outcomes WHERE at >= ? AND status = 'booked'", (since,)).fetchone()[0],
        ),
    }


def watch_health(watches, now: float) -> dict:
    active = watches.list()
    # A watch never checked counts from when it was saved: `watch run` may never have been scheduled.
    overdue = [w.id for w in active if now - (w.last_run or w.created) > 2 * w.every_hours * 3600]
    waiting = watches.db.execute("SELECT COUNT(*), MIN(at) FROM alerts WHERE delivered = 0").fetchone()
    return {
        "active": len(active),
        "never_checked": [w.id for w in active if w.last_run is None],
        "overdue": overdue,
        "alerts_waiting": waiting[0],
        "oldest_alert_waiting_hours": round((now - waiting[1]) / 3600, 1) if waiting[1] else None,
    }


def alerts(out: dict, runs: list[dict], since: float, base: list[dict]) -> list[dict]:
    """What needs attention, by rules that count runs: a parser that broke after working, a source whose answers
    shrank, a source refused again and again, prices that rose when seen again or were paid above the quote,
    impossible offers, fields a parser stopped reading, budgets nearly spent, watches that stopped running."""
    found = []
    by = defaultdict(list)
    for r in runs:
        by[r["source"]].append(r)
    for name, mine in by.items():
        mine.sort(key=lambda r: r["at"])
        for i, r in enumerate(mine):
            if r["at"] < since:
                continue
            earlier = [x["status"] for x in mine[max(0, i - 5) : i]]
            if r["status"] in BROKEN and len(earlier) == 5 and all(s in ("ok", "empty") for s in earlier):
                found.append(
                    {"rule": "parser_broke", "source": name, "run": r["id"], "detail": (r["reason"] or "")[:160]}
                )
                break
        recent = [r for r in mine if r["at"] >= since]
        sent = [r for r in recent if asked(r)]  # a rest after a block is not a second refusal
        for a, b in zip(sent, sent[1:]):
            if refused(a) and refused(b):
                found.append(
                    {"rule": "refused_twice", "source": name, "runs": [a["id"], b["id"]], "detail": b["reason"]}
                )
                break
        # Our own budget spent twice in a row is ours to change: the budget, or searches run side by side.
        for a, b in zip(recent, recent[1:]):
            if a["status"] == b["status"] == "throttled":
                found.append(
                    {"rule": "throttled_twice", "source": name, "runs": [a["id"], b["id"]], "detail": b["reason"]}
                )
                break
        usual = out["sources"].get(name, {}).get("baseline", {}).get("offers_per_ok_run_median")
        if usual:
            small = [r for r in recent if r["status"] == "ok" and (r["offers"] or 0) < usual / 4]
            if len(small) >= 2:
                found.append(
                    {
                        "rule": "answers_shrank",
                        "source": name,
                        "runs": [r["id"] for r in small[:5]],
                        "detail": f"{len(small)} ok runs under a quarter of the usual {usual} offers",
                    }
                )
    for name, s in out["sources"].items():
        then = s["baseline"].get("refused_rate")
        if s["refused_rate"] and then is not None and s["refused_rate"] >= max(0.2, 2 * then) and s["asked"] >= 3:
            found.append({"rule": "refused_more", "source": name, "detail": f"{s['refused_rate']} against {then}"})
        for line, b in (s.get("budget") or {}).items():
            if b["share"] and b["share"] >= 0.8:
                found.append({"rule": "budget_nearly_spent", "source": name, "detail": {"line": line, **b}})
    for name, q in out["quality"]["by_source"].items():
        if q["invalid"]:
            found.append({"rule": "impossible_offers", "source": name, "detail": f"{q['invalid']} of {q['offers']}"})
        if q["offers"] >= 20:
            for field, share in q["unknown_share"].items():
                was = q["baseline_unknown_share"].get(field)
                if was is not None and share - was >= 0.3:
                    found.append(
                        {"rule": "field_stopped", "source": name, "detail": f"{field} unknown {share} against {was}"}
                    )
                elif field == "link" and share > 0.05 and (was is None or was <= 0.05):
                    found.append({"rule": "links_missing", "source": name, "detail": f"{share} of offers"})
    for source, a in out["accuracy"]["by_source"].items():
        if a["seen_again"] >= 20 and (a["rose_share"] or 0) > 0.10:
            found.append({"rule": "prices_rose_when_seen_again", "source": source, "detail": a})
    for o in out["accuracy"]["paid_above_quoted"]:
        found.append({"rule": "paid_above_quote", "detail": o})
    for o in out["accuracy"]["booked_where_the_source_failed"]:
        found.append({"rule": "booked_where_travelops_saw_nothing", "detail": o})
    watches = out.get("watches") or {}
    if watches.get("overdue"):
        found.append({"rule": "watches_not_running", "detail": watches["overdue"]})
    return found


# Silent breaks: a run that ends ok with prices that are plausible and wrong. These rules only point at where to
# look; the check is the card set against the site by a person. Each one opens a ticket for him, so each compares
# like for like and wants the sign more than once.
FAR_OFF_OFFERS, FAR_OFF_SEARCHES = 3, 2  # far-off prices in all, or searches with any
DIVERGE_SHARE, DIVERGE_SEARCHES = 0.15, 3
EMPTY_SEARCHES = 2
DROPPED_RUNS = 2
# Notes that say a parser or the search dropped offers it could not read or that answer another question, in the
# words the sources and the search write them. Notes that leave out what is rightly not an answer (sold out, a
# train leg, a hidden-city fare, a stop short of the destination) are not here.
DROPPED = re.compile(
    r"without their return flights|may have changed the page|fly elsewhere than asked|could not be read|unreadable",
    re.IGNORECASE,
)


def silent(searches: list[dict], recent: list[dict], runs: list[dict] | None = None) -> list[dict]:
    """Alerts for what reads as ok and may be wrong, each with its evidence (searches, runs, cards, prices):
    `prices_far_off`, `source_diverges`, `answers_dropped`, `empty_where_others_found`. `runs` are those of the
    window and its baseline, where a source is seen to cover a route."""
    return [*far_off(searches), *diverging(searches), *dropped(recent), *empty_alone(recent, runs or recent)]


def far_off(searches: list[dict]) -> list[dict]:
    """A source whose cheapest in a fare group or a price basis sits under a third or over three times the middle
    of three sources or more, three times in all or in two searches: a price read from the wrong field, or for
    something other than was asked. Searches kept before `far_off` was recorded say nothing here."""
    found, where, offers = [], defaultdict(list), defaultdict(list)
    for s in searches:
        for o in s["summary"].get("far_off") or []:
            if not isinstance(o, dict) or "source" not in o:
                continue
            offers[o["source"]].append(
                {"search": s["id"], **{k: o.get(k) for k in ("card", "part", "price", "middle")}}
            )
            if s["id"] not in where[o["source"]]:
                where[o["source"]].append(s["id"])
    for name, mine in sorted(offers.items()):
        if len(mine) >= FAR_OFF_OFFERS or len(where[name]) >= FAR_OFF_SEARCHES:
            found.append(
                {
                    "rule": "prices_far_off",
                    "source": name,
                    "detail": f"{len(mine)} prices under a third or over three times the middle of the same product "
                    f"at other sources, in {len(where[name])} searches",
                    "evidence": {"searches": where[name][:10], "offers": mine[:10]},
                }
            )
    return found


def diverging(searches: list[dict]) -> list[dict]:
    """A source whose cheapest prices, set against two other sources' or more for the same fare group or price
    basis, sit at their median more than 15 % from the others' middle, in three searches: one source reads another
    price (before a discount, for one traveller) than the rest. A total is never set against a price before taxes.
    Searches kept before `prices_alike` was recorded say nothing here."""
    found, by = [], defaultdict(list)
    for s in searches:
        ratios = defaultdict(list)
        for card, parts in (s["summary"].get("prices_alike") or {}).items():
            for part, sellers in (parts or {}).items():
                for name, price in sellers.items():
                    others = [v for k, v in sellers.items() if k != name and v]
                    if len(others) >= 2 and price:
                        middle = statistics.median(others)
                        ratios[name].append(
                            (price / middle, {"card": card, "part": part, "price": price, "others_middle": middle})
                        )
        for name, mine in ratios.items():
            ratio = statistics.median(r for r, _ in mine)
            if abs(ratio - 1) > DIVERGE_SHARE:
                by[name].append({"search": s["id"], "ratio": round(ratio, 3), "cards": [c for _, c in mine[:3]]})
    for name, seen in sorted(by.items()):
        if len(seen) >= DIVERGE_SEARCHES:
            ratios = [x["ratio"] for x in seen]
            found.append(
                {
                    "rule": "source_diverges",
                    "source": name,
                    "detail": f"in {len(seen)} searches its prices sit at {min(ratios)}-{max(ratios)} of the "
                    "other sources' middle for the same product",
                    "evidence": {"searches": seen[:10]},
                }
            )
    return found


def dropped(recent: list[dict]) -> list[dict]:
    """Runs that ended with no offers while their notes say offers were dropped as unreadable or as answering
    another question, twice for one source: the site may have had what the run threw away."""
    by = defaultdict(list)
    for r in recent:
        if r["status"] not in ("ok", "empty") or r["offers"]:
            continue
        try:
            notes = [n for n in json.loads(r["notes"] or "[]") if isinstance(n, str) and DROPPED.search(n)]
        except ValueError:
            continue
        if notes:
            by[r["source"]].append({"run": r["id"], "search": r["search_id"], "label": r["label"], "notes": notes[:3]})
    return [
        {
            "rule": "answers_dropped",
            "source": name,
            "detail": f"{len(runs)} runs with no offers dropped all they read as unreadable or off the question",
            "evidence": {"runs": runs[:10]},
        }
        for name, runs in sorted(by.items())
        if len(runs) >= DROPPED_RUNS
    ]


def route(run: dict) -> str | None:
    """Where a run was asked about, from its kept query: a flight's airports, a stay's place, a ride's towns. None
    for a run kept before its query was."""
    try:
        query = json.loads(run.get("query") or "null")
    except ValueError:
        return None
    if not isinstance(query, dict):
        return None
    for keys in (("origins", "destinations"), ("origin", "destination"), ("place",)):
        if all(k in query for k in keys):
            return json.dumps([query[k] for k in keys])
    return None


def empty_alone(recent: list[dict], runs: list[dict]) -> list[dict]:
    """A source empty in a search where two others or more found offers, on a route it found offers for in
    another search, in two searches: a source that covers only some routes is not empty where it does not sell, but
    one that sold the route before may now read it wrongly."""
    covered = defaultdict(set)  # (source, route) -> searches where it was ok
    for r in runs:
        if r["status"] == "ok" and (where := route(r)):
            covered[(r["source"], where)].add(r["search_id"])
    searches = defaultdict(lambda: defaultdict(list))
    for r in recent:
        if r["search_id"]:
            searches[r["search_id"]][r["source"]].append(r)
    by = defaultdict(list)
    for ident, sources in searches.items():
        found = sorted(name for name, mine in sources.items() if any(r["status"] == "ok" for r in mine))
        for name, mine in sources.items():
            others = [n for n in found if n != name]
            if not mine or len(others) < 2 or not all(r["status"] == "empty" for r in mine):
                continue
            before = sorted({s for r in mine if (w := route(r)) for s in covered[(name, w)] if s != ident})
            if before:
                by[name].append(
                    {"search": ident, "runs": [r["id"] for r in mine], "found": others, "ok_in": before[:3]}
                )
    return [
        {
            "rule": "empty_where_others_found",
            "source": name,
            "detail": f"empty in {len(seen)} searches where two or more other sources found offers, on routes it "
            "found offers for in other searches",
            "evidence": {"searches": seen[:10]},
        }
        for name, seen in sorted(by.items())
        if len(seen) >= EMPTY_SEARCHES
    ]
