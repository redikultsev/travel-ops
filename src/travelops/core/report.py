"""What each source did during a search. Shown to the user on every answer: nothing is hidden silently."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum


class Status(StrEnum):
    OK = "ok"
    EMPTY = "empty"  # asked, answered, nothing for these dates
    BLOCKED = "blocked"
    TIMEOUT = "timeout"
    THROTTLED = "throttled"  # our own request budget for the source ran out first; the site was not refusing
    UNREACHABLE = "unreachable"  # no connection to the site: the network, a VPN or proxy, or the site dropped it
    UNPARSED = "unparsed"  # answered in a shape we do not understand
    FAILED = "failed"  # our bug or an unexpected error
    NOT_CONFIGURED = "not_configured"
    SIGNED_OUT = "signed_out"  # the user's sign-in to the site ended: `travelops login <source>` again
    UNFINISHED = "unfinished"  # the search was stopped or is still running before this source answered


@dataclass
class SourceReport:
    source: str
    status: Status
    reason: str = ""
    notes: list[str] = field(default_factory=list)
    offers: int = 0
    requests: int = 0
    seconds: float = 0.0
    # Read against the site's own count under the asked ceiling: {"read", "counted", "ceiling_eur", "complete"}.
    coverage: dict | None = None
    # When asking again can succeed: the end of a rest after a block, or of our own budget. ISO 8601 with offset.
    retry_after: str | None = None
    # Legs the source listed without an offer, carried to the search and kept apart from the report there.
    listed: list = field(default_factory=list)


def combine(reports: list[SourceReport]) -> SourceReport:
    """One line per source when it ran for several dates. A failed date keeps its label: "2026-11-16: reason"."""
    good = [r for r in reports if r.status in (Status.OK, Status.EMPTY)]
    failed = [r for r in reports if r not in good]
    found = any(r.status is Status.OK for r in reports)
    # Nothing found where a run failed is that failure, not an empty answer: the failed run might have had them.
    base = good[0] if good and (found or not failed) else failed[0]
    status = Status.OK if found else base.status
    out = SourceReport(
        base.source,
        status,
        base.reason,
        offers=sum(r.offers for r in reports),
        requests=sum(r.requests for r in reports),
        seconds=max(r.seconds for r in reports),
        coverage=_coverage([r.coverage for r in reports]),
        # Every failed run can be asked again only once the last of them can.
        retry_after=max((r.retry_after for r in failed if r.retry_after), default=None),
        listed=[leg for r in reports for leg in r.listed],
    )
    for r in reports:
        if r in good or len(reports) == 1:
            new = r.notes
        else:
            new = [f"failed for {', '.join(r.notes) or 'one run'}: {r.reason}"]
        out.notes += [n for n in new if n not in out.notes]
    return out


# Notes that say the answer is narrower than the question. The rest describe how a source was read.
def _coverage(parts: list[dict | None]) -> dict | None:
    """Several runs are complete together only when each one is."""
    if not any(parts):
        return None
    if len(parts) == 1:
        return parts[0]
    known = [p for p in parts if p]
    counted = [p["counted"] for p in known]
    return {
        "read": sum(p["read"] for p in known),
        "counted": sum(counted) if all(c is not None for c in counted) else None,
        "ceiling_eur": known[0]["ceiling_eur"],
        "complete": len(known) == len(parts) and all(p["complete"] for p in known),
        "why": next((p["why"] for p in known if p.get("why")), None),
    }


LIMITS = (
    "failed for",
    "truncated",
    "partial results",
    "left out",
    "cap reached",
    "first ssr page",
    "first page",
    "one advertiser",
    "several tickets",
    "fly elsewhere",
    "band is missing",
    "inventory is not complete",
    "no validated ticket",
    "summary fares only",
    "understood as",
    "refused the query",
    "not searched",
    "short of",
    "gives no total",  # a list read from its start, as the site ranks it: what lies further down is not seen
    "no further pages",
)


def narrows(note: str) -> bool:
    return any(word in note.lower() for word in LIMITS)


def brief(reports: list[dict], selection: list[str] | None = None) -> dict:
    """What must reach the human about the sources, short enough to say in a chat: who answered, who did not and
    why, and where the answer is narrower than the question (the sources asked, when the search named them). The
    full reports stay in `sources`. A limit that repeats for every date or route is said once, with how many runs
    it touched."""
    out: dict = {"ok": [], "empty": [], "problems": [], "limits": []}
    if selection is not None:
        out["limits"].append("source selection: " + ", ".join(selection))
    for report in reports:
        if report["status"] == Status.OK:
            out["ok"].append(report["source"])
        elif report["status"] == Status.EMPTY:
            out["empty"].append(report["source"])
        else:
            problem = {k: report[k] for k in ("source", "status", "reason")}
            if report.get("retry_after"):
                problem["retry_after"] = report["retry_after"]
            out["problems"].append(problem)
        alike: dict[str, list[str]] = {}
        for note in report["notes"]:
            if narrows(note):
                # Same words, other numbers, dates or routes: one kind of limit.
                kind = re.sub(r"\b[A-Z]{3}-[A-Z]{3}\b", "R", note)
                alike.setdefault(re.sub(r"\d+", "#", kind), []).append(note)
        for notes in alike.values():
            more = f" (and {len(notes) - 1} more dates or routes like it)" if len(notes) > 1 else ""
            out["limits"].append(f"{report['source']}: {notes[0]}{more}")
    if network := network_down(reports):
        out["network"] = network
    return out


def network_down(reports: list[dict]) -> str | None:
    """Most sources of one search could not connect at all: that is the network, a VPN or a proxy, not each site."""
    lost = [r["source"] for r in reports if r["status"] == Status.UNREACHABLE]
    if len(lost) < 2 or 2 * len(lost) < len(reports):
        return None
    return (
        f"{len(lost)} of {len(reports)} sources could not connect ({', '.join(lost)}): the network, a VPN or a proxy "
        "looks down; search again once it is back"
    )
