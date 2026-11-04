"""The repair loop around the journal. `scan` reads what broke, replays it on today's code and keeps one ticket
per break; `export` gives one ticket the data it needs and nothing else; `run` hands a ticket to an agent nobody
watches, in a copy of the code, and then checks its change by gates the agent neither writes nor runs. Each is
started by the user; nothing here runs on a schedule. The patch is left for the user to apply and commit. See
docs/repair.md for what each gate checks and why."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import difflib
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from string import Template
from typing import Callable

from . import journal as journal_module
from . import review as review_module
from .journal import DAY, Journal, code_version
from .net.cache import RawCache
from .scrub import scrub

# A break of these causes is ours to repair; the others are the site's, our own budget's, the network's or a
# query outside what a source is verified for: they are listed, not ticketed.
REPAIRABLE = ("shape", "ours")
# Signals of a source that answers, plausibly and wrongly: a person checks those on the site.
SILENT = ("prices_far_off", "source_diverges", "answers_dropped", "empty_where_others_found")
STILL_BROKEN = ("unparsed", "failed")
DISMISS_DAYS = 30.0

# Where a change may go, and the files the gates themselves run on: a change to those could make a gate pass.
ALLOWED = ("src/travelops/", "tests/")
PROTECTED = (
    "src/travelops/net/",
    "src/travelops/sources/base.py",
    "src/travelops/journal.py",
    "src/travelops/search.py",
    "src/travelops/replay.py",
    "src/travelops/cli.py",
    "src/travelops/app.py",
    "src/travelops/review.py",
    "src/travelops/scrub.py",
    "src/travelops/repair.py",
    "src/travelops/repair_prompt.md",
)
MAX_CODE_LINES = 150
SKIPPED_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}

# Imports a parser repair may add: text and number helpers of the standard library, and travel-ops itself away
# from the network. Tests may also import pytest and their own helpers.
SAFE_IMPORTS = {
    "__future__", "re", "json", "math", "datetime", "decimal", "itertools", "functools", "collections",
    "dataclasses", "typing", "html", "unicodedata", "string", "enum", "statistics", "urllib.parse", "zoneinfo",
}  # fmt: skip
SAFE_TEST_IMPORTS = SAFE_IMPORTS | {"pytest", "pathlib", "gzip", "tests"}
# travel-ops' own modules that reach the network, run the search or the replay, or are the gates: not importable
# by a repair, whatever the name it imports.
UNIMPORTABLE = {
    "net", "search", "searches", "journal", "replay", "cli", "app", "review", "scrub", "repair", "mcp", "trip",
    "watch", "memory", "profile", "evals",
}  # fmt: skip
RISKY_NAMES = {
    "eval", "exec", "compile", "__import__", "breakpoint", "input", "open", "getattr", "setattr", "delattr", "vars",
    "globals", "locals",
}  # fmt: skip
DUNDERS = {"__globals__", "__dict__", "__class__", "__subclasses__", "__builtins__", "__code__", "__module__"}
RISKY_ROOTS = {"os", "subprocess", "socket", "importlib", "ctypes", "builtins", "shutil", "sys", "urllib", "http"}
RISKY_ATTRS = {
    "create_subprocess_exec", "create_subprocess_shell", "open_connection", "urlopen", "system", "popen", "fork",
    "write_text", "write_bytes", "unlink", "rmtree", "chmod", "rename",
}  # fmt: skip
SKIP_MARKS = {"skip", "skipif", "xfail", "importorskip", "live"}  # `live` is deselected by the suite's addopts
PYTEST_HOOKS = re.compile(r"^pytest_(collection|runtest|configure|sessionstart|plugins|ignore|addoption)")
URL = re.compile(
    r"(?i)\b(?:https?|wss?|ftp)://|\b(?:[a-z0-9-]+\.)+(?:com|net|org|ru|io|co|app|dev|info|travel|me|de|uk|fr|es"
    r"|it|rs|tr|pl|cz|nl|eu|us|by|ua|kz|ge|am)\b"
)
BIDI = re.compile("[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c\u200b-\u200d\u2060\ufeff]")
JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
COOKIE = re.compile(r"(?i)\b(?:set-)?cookie\b[\"']?\s*[:=]\s*[\"']?[^\s\"';]{6,}=")
BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}")
QUERY_SECRET = re.compile(r"(?i)[?&](?:[\w-]*(?:token|key|sig|signature|session|auth)[\w-]*)=[^&\s\"'<>]{12,}")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
IPV4 = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
HARMLESS_IPS = {"127.0.0.1", "0.0.0.0"}

# Gates' code runs here: no network at all, not even to this machine; no reading the home folder (keys, the
# journal, the profile) beyond the copy, the Python it runs on and uv's cache; writes only into the copy and its
# scratch folder; no Apple events, and none of the services that open a URL, resolve a name or fetch for a
# process (an `open https://...` reaches the network without a socket of its own).
SEATBELT = """(version 1)
(allow default)
(deny network*)
(deny appleevent-send)
(deny mach-lookup
    (global-name "com.apple.coreservices.launchservicesd")
    (global-name "com.apple.lsd.mapdb")
    (global-name "com.apple.lsd.modifydb")
    (global-name "com.apple.lsd.open")
    (global-name "com.apple.coreservices.quarantine-resolver")
    (global-name "com.apple.mDNSResponder")
    (global-name "com.apple.nsurlsessiond")
    (global-name "com.apple.nsurlsessiond.NSURLSessionProxyService")
    (global-name "com.apple.pasteboard.1"))
(deny file-read* {private})
(allow file-read* {readable})
(deny file-write*)
(allow file-write* (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper") {writable})
"""

PROMPT = Path(__file__).with_name("repair_prompt.md")
# Glob and Grep are scoped by the Read rule for the workspace, added where the workspace is known.
AGENT_TOOLS = (
    "Bash(uv run pytest)",
    "Bash(uv run pytest *)",
    "Bash(uv run travelops replay *)",
    "Bash(uv run travelops reparse *)",
    "Bash(ls *)",
)
AGENT_DENIED = (
    "WebFetch",
    "WebSearch",
    "Task",
    "Agent",
    "NotebookEdit",
    "Bash(curl *)",
    "Bash(wget *)",
    "Bash(git *)",
    "Bash(ssh *)",
    "Bash(scp *)",
    "Bash(nc *)",
    "Bash(uv sync *)",
    "Bash(uv add *)",
    "Bash(uv pip *)",
    "Bash(pip *)",
)
# The folder of a ticket's exported journal in a workspace: a name without "data" in it, which the user's own
# deny rules for data folders would match.
EXPORT = "journal-export"


@dataclass
class Limits:
    max_turns: int = 60
    max_budget_usd: float = 5.0
    agent_seconds: int = 45 * 60  # no flag stops claude by the clock: the runner does
    gate_seconds: int = 15 * 60


def utc(at: float | None = None) -> str:
    return datetime.fromtimestamp(at if at is not None else time.time(), timezone.utc).isoformat(timespec="seconds")


def slug(key: str) -> str:
    """A folder name for a break key: readable, and unique by a hash of the whole key."""
    text = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")[:60].strip("-")
    return f"{text}-{hashlib.sha1(key.encode()).hexdigest()[:8]}"


# Tickets: one folder per break under data/repairs.


def ticket_path(repairs: Path, name: str) -> Path:
    for candidate in (Path(name), repairs / name, repairs / slug(name)):
        if candidate.is_dir() and (candidate / "ticket.json").is_file():
            return candidate / "ticket.json"
        if candidate.name == "ticket.json" and candidate.is_file():
            return candidate
    raise ValueError(f"no ticket {name!r} under {repairs}: `travelops repair list` names them")


def load_ticket(repairs: Path, name: str) -> dict:
    return json.loads(ticket_path(repairs, name).read_text())


def save_ticket(repairs: Path, ticket: dict) -> Path:
    folder = repairs / ticket["slug"]
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    ticket["updated"] = utc()
    path = folder / "ticket.json"
    path.write_text(json.dumps(ticket, ensure_ascii=False, indent=2, default=str))
    return path


def tickets(repairs: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(repairs.glob("*/ticket.json"))]


def blocks(ticket: dict | None, kind: str, now: float) -> bool:
    """Whether a kept ticket stops a new one for the same break: one dismissed until a date not yet reached,
    whatever its kind; one still open, or whose patch waits for the user, of the same kind. One of another kind
    is replaced (a break first seen without a tape that can now be replayed)."""
    if ticket is None:
        return False
    if ticket.get("state") == "dismissed":
        return datetime.fromisoformat(ticket["dismissed_until"]).timestamp() > now
    return ticket.get("kind") == kind and ticket.get("state") in ("open", "pending_patch")


def dismiss(repairs: Path, name: str, days: float = DISMISS_DAYS, note: str = "") -> dict:
    ticket = load_ticket(repairs, name)
    ticket["state"] = "dismissed"
    ticket["dismissed_until"] = utc(time.time() + days * DAY)
    ticket["note"] = note
    save_ticket(repairs, ticket)
    return ticket


def search_command(row: dict) -> str | None:
    """The live search that would meet this break again, for a person to type: travel-ops never starts it."""
    from .core.flights import FlightQuery
    from .core.ground import GroundQuery
    from .core.stays import StayQuery

    classes = {c.__name__: c for c in (FlightQuery, StayQuery, GroundQuery)}
    if not row.get("query") or row.get("query_class") not in classes:
        return None
    q = journal_module.query_from(classes[row["query_class"]], json.loads(row["query"]))
    source = shlex.quote(row["source"])
    if isinstance(q, FlightQuery):
        words = ["travelops flights", ",".join(q.origins), ",".join(q.destinations), str(q.depart)]
        words += [f"--return {q.return_}"] if q.return_ else []
        words += [f"--cabin {q.cabin}"] if q.cabin != "economy" else []
    elif isinstance(q, StayQuery):
        words = ["travelops stays", shlex.quote(q.place), str(q.checkin), str(q.checkout)]
        words += [f"--max-total {q.max_total:g}"] if q.max_total else []
    else:
        words = ["travelops ground", shlex.quote(q.origin), shlex.quote(q.destination), str(q.depart)]
    return " ".join([*words, f"--adults {q.adults}", f"--sources {source}"])


def _rows(db: sqlite3.Connection, sql: str, values: tuple = ()) -> list[dict]:
    cursor = db.execute(sql, values)
    names = [c[0] for c in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _run_row(journal: Journal, run_id: int) -> dict:
    rows = _rows(journal.db, "SELECT * FROM runs WHERE id = ?", (run_id,))
    row = rows[0] if rows else {"id": run_id, "source": "?"}
    if not row.get("query"):  # a run journaled before runs kept their query: its kept answer has it
        kept = journal.db.execute("SELECT query_class, query FROM answers WHERE run_id = ?", (run_id,)).fetchone()
        if kept:
            row["query_class"], row["query"] = kept
    return row


async def _replays(journal: Journal, cache: RawCache, runs: list[int]) -> dict[int, dict]:
    out = {}
    for run in runs:
        try:
            out[run] = await journal_module.replay_run(journal, cache, run)
        except ValueError as exc:
            out[run] = {"run": run, "replayable": False, "now": {"status": "not_replayable", "reason": str(exc)}}
    return out


def scan(journal: Journal, cache: RawCache, repairs: Path, days: float = 7) -> dict:
    """What broke in the last `days`, sorted by cause, replayed on today's code, and kept as tickets. Returns the
    tickets made now (`new`) and what the others were."""
    found = review_module.review(journal, days, failures=None)
    now = journal.clock()
    by_key: dict[str, list[dict]] = {}
    for failure in found["failures"]:
        cause = failure.get("cause") or review_module.cause(failure["status"], failure["reason"])
        key = failure.get("key") or review_module.break_key(failure["source"], cause, failure["reason"])
        by_key.setdefault(key, []).append({**failure, "cause": cause, "key": key})
    kept = {t["key"]: t for t in tickets(repairs)}
    out: dict[str, list] = {"new": [], "known": [], "fixed": [], "not_ours": [], "changed": []}
    for key, failures in by_key.items():
        first = failures[0]
        runs = [f["run"] for f in failures]
        if first["cause"] not in REPAIRABLE:
            out["not_ours"].append({"key": key, "cause": first["cause"], "source": first["source"], "runs": runs})
            continue
        replays = asyncio.run(_replays(journal, cache, runs))
        statuses = {run: r["now"]["status"] for run, r in replays.items()}
        broken = [run for run, s in statuses.items() if s in STILL_BROKEN]
        if not broken and any(s == "ok" for s in statuses.values()):
            out["fixed"].append({"key": key, "runs": runs})
            if (old := kept.get(key)) and old.get("state") in ("open", "pending_patch"):
                old["state"] = "fixed"
                save_ticket(repairs, old)
            continue
        replayable = [run for run, r in replays.items() if r.get("replayable")]
        if replayable and not broken:  # replays now as empty or as a refusal: neither broken nor shown fixed
            out["changed"].append({"key": key, "statuses": statuses})
            continue
        kind = "repair" if broken else "needs_live"
        if blocks(kept.get(key), kind, now):
            out["known"].append(kept[key]["slug"])
            continue
        ticket = {
            "key": key,
            "slug": slug(key),
            "kind": kind,
            "state": "open",
            "source": first["source"],
            "cause": first["cause"],
            "status": first["status"],
            "reason": first["reason"],
            "runs": broken or runs,
            "window_days": days,
            "created": utc(now),
            "replay": [
                {"run": run, "how": r.get("how"), "status": r["now"]["status"], "reason": r["now"].get("reason")}
                for run, r in replays.items()
            ],
            "command": None if broken else search_command(_run_row(journal, runs[-1])),
            "attempts": [],
        }
        save_ticket(repairs, ticket)
        out["new"].append(ticket)
    for alert in found["alerts"]:
        if alert.get("rule") not in SILENT:
            continue
        key = f"check:{alert['rule']}:{alert.get('source') or '-'}"
        if blocks(kept.get(key), "check", now):
            out["known"].append(kept[key]["slug"])
            continue
        evidence = alert.get("evidence") or {}
        ticket = {
            "key": key,
            "slug": slug(key),
            "kind": "check",
            "state": "open",
            "source": alert.get("source"),
            "rule": alert["rule"],
            "detail": alert.get("detail"),
            "evidence": evidence,
            "runs": alert.get("runs") or (evidence.get("runs") if isinstance(evidence, dict) else None) or [],
            "window_days": days,
            "created": utc(now),
            "attempts": [],
        }
        save_ticket(repairs, ticket)
        out["new"].append(ticket)
    return out


def ticket_line(ticket: dict) -> str:
    runs = ", ".join(str(r) for r in ticket.get("runs") or []) or "-"
    head = f"{ticket['kind']} {ticket['slug']}: {ticket.get('source') or '-'}"
    if ticket["kind"] == "repair":
        return (
            f"{head} [{ticket['cause']}] {ticket['reason'][:100]} (runs {runs}); travelops repair run {ticket['slug']}"
        )
    if ticket["kind"] == "needs_live":
        live = ticket.get("command") or "no query kept: search again by hand"
        return f"{head} [{ticket['cause']}] not replayable (runs {runs}); a person searches live: {live}"
    detail = json.dumps(ticket.get("evidence") or ticket.get("detail"), ensure_ascii=False, default=str)[:300]
    return f"{head} {ticket['rule']}: check on the site; evidence {detail}"


# Export: one ticket's runs and nothing else.


def export(ticket: dict, dest: Path, data: Path) -> dict:
    """A data directory for one ticket: a fresh journal holding only its source's runs of the window and their
    kept answers, a raw cache holding only the answers on those runs' tapes, and the ticket's own answers as
    files to read. No searches, tools, views, outcomes, profile or browser sessions."""
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise ValueError(f"{dest} is not empty")
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    source_db = sqlite3.connect(f"file:{data / 'journal.sqlite'}?mode=ro", uri=True)
    try:
        since = time.time() - float(ticket.get("window_days") or 7) * DAY
        wanted = [int(r) for r in ticket.get("runs") or []]
        marks = ",".join("?" * len(wanted)) or "NULL"
        runs = _rows(
            source_db,
            f"SELECT * FROM runs WHERE source = ? AND (at >= ? OR id IN ({marks})) ORDER BY id",
            (ticket["source"], since, *wanted),
        )
        classes = {r.get("query_class") for r in runs if r["id"] in wanted and r.get("query_class")}
        if classes:  # tutu answers flights and trains under one name
            runs = [r for r in runs if r.get("query_class") in classes or r["id"] in wanted]
        ids = [r["id"] for r in runs]
        answers = _rows(
            source_db, f"SELECT * FROM answers WHERE run_id IN ({','.join('?' * len(ids)) or 'NULL'})", tuple(ids)
        )
    finally:
        source_db.close()
    journal = Journal(dest / "journal.sqlite", version=ticket.get("version") or "export")
    try:
        have = {row[1] for row in journal.db.execute("PRAGMA table_info(runs)")}
        for row in runs:
            names = [n for n in row if n in have]
            journal.db.execute(
                f"INSERT INTO runs ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
                tuple(row[n] for n in names),
            )
        for row in answers:
            journal.db.execute(
                "INSERT INTO answers VALUES (?, ?, ?, ?)",
                (row["run_id"], row["query_class"], row["query"], row["body"]),
            )
        journal.db.commit()
    finally:
        journal.close()
    tapes = {r["id"]: json.loads(r.get("tape") or "null") or [] for r in runs}
    cache = RawCache(dest / "raw.sqlite", keep=None)
    copied = 0
    try:
        raw_path = data / "raw.sqlite"
        if any(tapes.values()) and raw_path.is_file():
            kept = RawCache(raw_path, keep=None)  # the user's cache: nothing pruned from here
            try:
                for tape in tapes.values():
                    copied += kept.copy_tape(tape, cache)
            finally:
                kept.db.close()
        files = _answer_files(dest / "answers", answers, tapes, cache, wanted)
    finally:
        cache.db.close()
    return {"runs": len(runs), "answers": len(answers), "raw": copied, "files": files}


def _answer_files(folder: Path, answers: list[dict], tapes: dict, cache: RawCache, wanted: list[int]) -> list[str]:
    """The ticket's runs as files the agent reads with its file tools: each body its parser read, and each answer
    on its tape, in the order it was served."""
    folder.mkdir(mode=0o700)
    index = []
    for row in answers:
        if row["run_id"] not in wanted:
            continue
        for n, text in enumerate(json.loads(zlib.decompress(row["body"]))):
            name = f"run-{row['run_id']}-answer-{n}.txt"
            (folder / name).write_text(text)
            index.append({"file": name, "run": row["run_id"], "kind": "answer as the parser read it"})
    for run in wanted:
        for n, entry in enumerate(tapes.get(run) or []):
            # A tape entry is [key, sha, method, url]; journals before that hold the key alone.
            key, sha, method, url = (list(entry) + [None] * 4)[:4] if isinstance(entry, list) else (entry, None, "", "")
            got = cache.kept(key, sha)
            if got is None:
                continue
            body = got.body if isinstance(got.body, bytes) else str(got.body).encode()
            try:
                text, suffix = body.decode(), "txt"
            except UnicodeDecodeError:
                text, suffix = None, "bin"
            name = f"run-{run}-tape-{n}.{suffix}"
            (folder / name).write_bytes(body) if text is None else (folder / name).write_text(text)
            index.append(
                {"file": name, "run": run, "kind": "tape", "method": method or got.method, "url": url or got.url,
                 "status": got.status}
            )  # fmt: skip
    (folder / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2))
    return [entry["file"] for entry in index]


def private_dates(data: Path) -> set[str]:
    """The travel dates of an exported journal's runs, in the forms a site prints them: a fixture holding them
    is flagged for the user."""
    out = set()
    db = sqlite3.connect(f"file:{data / 'journal.sqlite'}?mode=ro", uri=True)
    try:
        have = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
        queries = [r[0] for r in db.execute("SELECT query FROM answers")]
        if "query" in have:
            queries += [r[0] for r in db.execute("SELECT query FROM runs")]
    finally:
        db.close()
    for text in filter(None, queries):
        for name, value in json.loads(text).items():
            if name in ("depart", "return_", "checkin", "checkout") and value:
                y, m, d = value.split("-")
                out |= {value, f"{d}.{m}.{y}"}
    return out


# Copies of the code.


def copy_tracked(repo: Path, dest: Path, from_tree: bool = False) -> None:
    """The code as committed (`git archive HEAD`), or with `from_tree` the files as they are on disk: tracked ones
    with their uncommitted changes, and untracked ones git does not ignore. Neither writes to the repository."""
    dest.mkdir(parents=True, exist_ok=False)
    if not from_tree:
        blob = subprocess.run(
            ["git", "-C", str(repo), "archive", "--format=tar", "HEAD"], capture_output=True, check=True
        ).stdout
        with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
            tar.extractall(dest, filter="data")
        return
    listed = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        check=True,
    ).stdout
    for name in filter(None, listed.decode().split("\0")):
        here = repo / name
        if not here.exists() and not here.is_symlink():
            continue  # deleted in the working tree
        (dest / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(here, dest / name, follow_symlinks=False)


def prepare_env(copy: Path, sandbox: bool | None = None) -> str | None:
    """The copy's own environment, from uv's cache without the network; what went wrong, or None. The package
    must import from the copy, not from another checkout."""
    sandbox = shutil.which("sandbox-exec") is not None if sandbox is None else sandbox
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
    done = subprocess.run(
        ["uv", "sync", "--offline", "--frozen", "--quiet"],
        cwd=copy,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if done.returncode:
        return f"uv sync --offline --frozen failed: {(done.stderr or done.stdout).strip()[-500:]}"
    # Importing the package runs the copy's code: in the gates' sandbox like everything else of it.
    scratch = Path(tempfile.mkdtemp(prefix="travelops-probe-"))
    try:
        probe = sandboxed(
            [str(copy / ".venv" / "bin" / "python"), "-c", "import travelops; print(travelops.__file__)"],
            copy,
            [copy, scratch],
            gate_env(copy, scratch),
            300,
            sandbox,
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if probe is None:
        return "importing travelops did not finish in 300 s"
    where = probe.stdout.strip()
    if probe.returncode or not Path(where).resolve().is_relative_to(copy.resolve()):
        return f"travelops imports from {where or probe.stderr.strip()[-300:]!r}, not from {copy}"
    return None


# What changed between two copies, and the patch that says it.


@dataclass
class Change:
    path: str
    kind: str  # added, modified, deleted
    binary: bool = False
    symlink: bool = False


def files(root: Path) -> dict[str, Path]:
    out = {}
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
        for name in names:
            if name.endswith(".pyc") or name == ".DS_Store":
                continue
            path = Path(folder) / name
            out[path.relative_to(root).as_posix()] = path
        for name in dirs:
            if (Path(folder) / name).is_symlink():
                path = Path(folder) / name
                out[path.relative_to(root).as_posix()] = path
    return out


def _text(path: Path | None) -> str | None:
    if path is None:
        return ""
    try:
        return path.read_bytes().decode()
    except UnicodeDecodeError:
        return None


def _existing(path: Path) -> str:
    """A file's text; a file that is not there, or not text, as empty."""
    return (_text(path) or "") if path.is_file() else ""


def changes(base: Path, work: Path) -> list[Change]:
    old, new = files(base), files(work)
    out = []
    for name in sorted(set(old) | set(new)):
        a, b = old.get(name), new.get(name)
        if b is not None and b.is_symlink():
            out.append(Change(name, "added" if a is None else "modified", symlink=True))
        elif a is None:
            out.append(Change(name, "added", binary=_text(b) is None))
        elif b is None:
            out.append(Change(name, "deleted", binary=_text(a) is None))
        elif a.read_bytes() != b.read_bytes():
            out.append(Change(name, "modified", binary=_text(a) is None or _text(b) is None))
    return out


def apply_changes(target: Path, work: Path, found: list[Change]) -> None:
    """The changes onto a fresh copy; links are not carried over."""
    for change in found:
        if change.symlink:
            continue
        if change.kind == "deleted":
            (target / change.path).unlink(missing_ok=True)
            continue
        (target / change.path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(work / change.path, target / change.path)


def _lines(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def patch_text(base: Path, work: Path, found: list[Change]) -> str:
    """A patch `git apply` takes, written without git."""
    out = []
    for change in found:
        a, b = f"a/{change.path}", f"b/{change.path}"
        out.append(f"diff --git {a} {b}\n")
        if change.kind == "added":
            out.append("new file mode 100644\n")
        elif change.kind == "deleted":
            out.append("deleted file mode 100644\n")
        if change.binary or change.symlink:
            out.append(f"Binary files {a} and {b} differ\n")
            continue
        old = _text(base / change.path) if change.kind != "added" else ""
        new = _text(work / change.path) if change.kind != "deleted" else ""
        for line in difflib.unified_diff(
            _lines(old),
            _lines(new),
            "/dev/null" if change.kind == "added" else a,
            "/dev/null" if change.kind == "deleted" else b,
        ):
            out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(out)


def counted_lines(base: Path, work: Path, found: list[Change]) -> int:
    """Code lines added or removed, blank ones aside; fixtures are data, not code."""
    total = 0
    for change in found:
        if not change.path.endswith(".py") or change.binary:
            continue
        old = _text(base / change.path) if change.kind != "added" else ""
        new = _text(work / change.path) if change.kind != "deleted" else ""
        for line in difflib.unified_diff(_lines(old), _lines(new), n=0):
            if line[:1] in "+-" and not line.startswith(("+++", "---")) and line[1:].strip():
                total += 1
    return total


# G3: what the change may touch and what it may call. Read only; nothing of the change runs.


def _parse(text: str | None) -> ast.Module:
    return ast.parse(text or "")


def dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{dotted(node.value)}.{node.attr}"
    if isinstance(node, ast.Call):
        return f"{dotted(node.func)}()"
    return "?"


def net_calls(tree: ast.Module) -> list[str]:
    """Every call that reaches the network: on `ctx.net` or `ctx.browser`, or handed the context itself (a
    source's MCP client, a page helper), with its arguments as written."""
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        chain = dotted(node.func)
        given = [*node.args, *(k.value for k in node.keywords)]
        if (
            chain.startswith(("ctx.net.", "ctx.browser.", "self.ctx.net.", "self.ctx.browser."))
            or ".ctx.net." in chain
            or any(isinstance(a, ast.Name) and a.id == "ctx" for a in given)
        ):
            out.append(ast.unparse(node))
    return sorted(out)


def _rules(tree: ast.Module) -> str | None:
    for node in tree.body:
        targets = (
            node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        )
        if any(isinstance(t, ast.Name) and t.id == "RULES" for t in targets):
            return ast.dump(node.value)
    return None


def _package(path: str) -> list[str]:
    parts = Path(path).with_suffix("").parts
    parts = parts[1:] if parts[0] == "src" else parts
    return list(parts[:-1])


def imports(tree: ast.Module, path: str) -> set[str]:
    """Every module and every name a file imports, resolved: `module` for `import module`, `module:name` for
    `from module import name`, relative imports made absolute from the file's own package."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            package = _package(path)
            if node.level:
                package = package[: len(package) - node.level + 1] if node.level <= len(package) else ["?"]
                module = ".".join([*package, *([node.module] if node.module else [])])
            else:
                module = node.module or ""
            out |= {f"{module}:{alias.name}" for alias in node.names}
    return out


def _import_allowed(entry: str, test: bool) -> bool:
    module, _, name = entry.partition(":")
    parts = [*module.split("."), *([name] if name else [])]
    if parts[0] == "travelops":
        banned = {"net", "repair"} if test else UNIMPORTABLE
        return not (banned & set(parts[1:])) and name not in RISKY_ROOTS
    if parts[0] == "tests":
        return test
    safe = SAFE_TEST_IMPORTS if test else SAFE_IMPORTS
    return (module in safe or module.split(".")[0] in safe - {"urllib"}) and name not in RISKY_ROOTS


def _bound(tree: ast.Module) -> set[str]:
    """The names a file's imports bind."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {(a.asname or a.name).split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            out |= {a.asname or a.name for a in node.names}
    return out


def risky(tree: ast.Module, test: bool) -> list[str]:
    """Uses that reach past the code a repair is about: the process, files, the import machinery, other modules'
    attributes set from here, and the reflection that would hide any of it."""
    out, bound = [], _bound(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in RISKY_NAMES and not (test and node.func.id == "open"):
                out.append(f"{node.func.id}()")
        elif isinstance(node, ast.Name) and node.id in ("__builtins__", "__import__"):
            out.append(node.id)
        elif isinstance(node, ast.Attribute):
            root = node
            while isinstance(root, ast.Attribute):
                root = root.value
            if node.attr in DUNDERS:
                out.append(f".{node.attr}")
            if isinstance(root, ast.Name) and root.id in RISKY_ROOTS and isinstance(node.value, ast.Name):
                out.append(dotted(node))
            elif node.attr in RISKY_ATTRS and not (test and node.attr in ("write_text", "write_bytes")):
                out.append(f".{node.attr}")
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
            targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
            for target in targets:
                while isinstance(target, ast.Subscript):
                    target = target.value
                if isinstance(target, ast.Attribute):
                    root = target
                    while isinstance(root, ast.Attribute):
                        root = root.value
                    if isinstance(root, ast.Name) and root.id in bound:
                        out.append(f"{ast.unparse(target)} set from another module")
    return out


def settings(tree: ast.Module) -> list[str]:
    """A source module's assignments at module and class level: the addresses, parameters and headers its
    requests are built from live there, so none may change."""
    out = []
    for node in tree.body:
        body = [(node, "")] + ([(n, f"{node.name}.") for n in node.body] if isinstance(node, ast.ClassDef) else [])
        for item, prefix in body:
            if isinstance(item, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                out.append(prefix + ast.unparse(item))
    return sorted(out)


def strings(tree: ast.Module) -> list[str]:
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _more(new: list[str], old: list[str]) -> list[str]:
    left = list(old)
    out = []
    for item in new:
        if item in left:
            left.remove(item)
        else:
            out.append(item)
    return out


def gate_static(base: Path, check: Path, found: list[Change]) -> dict:
    """G3: the change stays in parsers and tests, and leaves how travel-ops asks the sites as it was."""
    problems, flags = [], []
    for change in found:
        path = change.path
        if change.symlink:
            problems.append(f"{path}: a link, not a file")
            continue
        if change.binary:
            problems.append(f"{path}: binary; fixtures are written as text")
            continue
        if not path.startswith(ALLOWED):
            problems.append(f"{path}: outside {' and '.join(ALLOWED)}")
        if any(path == p or path.startswith(p) for p in PROTECTED if p.endswith("/")) or path in PROTECTED:
            problems.append(f"{path}: the network layer, the replay or the gates' own code")
        if change.kind == "deleted":
            continue
        text = _text(check / path) or ""
        if BIDI.search(text):
            problems.append(f"{path}: bidirectional or invisible characters")
        if not path.endswith(".py"):
            continue
        old_text = _text(base / path) if change.kind == "modified" else ""
        try:
            old, new = _parse(old_text), _parse(text)
        except SyntaxError as exc:
            problems.append(f"{path}: does not parse ({exc.msg}, line {exc.lineno})")
            continue
        test = path.startswith("tests/")
        for name in sorted(imports(new, path) - imports(old, path)):
            if not _import_allowed(name, test):
                problems.append(f"{path}: new import {name.replace(':', ' import ')}")
        for call in _more(risky(new, test), risky(old, test)):
            problems.append(f"{path}: new use of {call}")
        for value in _more(strings(new), strings(old)):
            if URL.search(value):
                (flags if test else problems).append(f"{path}: new address literal {value[:80]!r}")
            if not test and "PYTEST" in value.upper():
                problems.append(f"{path}: code that looks for the test run")
        old_lines = set(old_text.splitlines())
        for number, line in enumerate(text.splitlines(), 1):
            if line not in old_lines and not line.isascii():
                flags.append(f"{path}:{number}: non-ASCII: {line.strip()[:100]}")
    for name in sorted({p for p in files(base) | files(check) if p.startswith("src/travelops/") and p.endswith(".py")}):
        try:
            old, new = _parse(_existing(base / name)), _parse(_existing(check / name))
        except SyntaxError:
            continue  # said above
        before, after = net_calls(old), net_calls(new)
        for call in _more(after, before):
            problems.append(f"{name}: network call added or changed: {call[:200]}")
        for call in _more(before, after):
            problems.append(f"{name}: network call removed or changed: {call[:200]}")
        if name.startswith("src/travelops/sources/"):
            before, after = settings(old), settings(new)
            for line in _more(after, before):
                problems.append(f"{name}: module or class setting added or changed: {line[:200]}")
            for line in _more(before, after):
                problems.append(f"{name}: module or class setting removed or changed: {line[:200]}")
    rules = "src/travelops/sources/__init__.py"
    with contextlib.suppress(SyntaxError):
        if _rules(_parse(_text(base / rules) if (base / rules).is_file() else "")) != _rules(
            _parse(_text(check / rules) if (check / rules).is_file() else "")
        ):
            problems.append(f"{rules}: RULES changed")
    lines = counted_lines(base, check, found)
    if lines > MAX_CODE_LINES:
        problems.append(f"{lines} code lines changed, more than {MAX_CODE_LINES}")
    return {"status": "fail" if problems else "pass", "problems": problems, "flags": flags, "code_lines": lines}


# G2: the tests, as written before and after.


def _tests(tree: ast.Module) -> dict[str, str]:
    """Each test function by name (methods as Class.name), as written, decorators included."""
    out = {}

    def visit(body, prefix=""):
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                out[prefix + node.name] = ast.unparse(node)

    visit(tree.body)
    return out


def _skips(tree: ast.Module) -> list[str]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in SKIP_MARKS:
            out.append(node.attr)
        elif isinstance(node, ast.Name) and (node.id in SKIP_MARKS or node.id == "pytestmark"):
            out.append(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and PYTEST_HOOKS.match(node.name):
            out.append(node.name)
    return out


def gate_tests_static(base: Path, check: Path, found: list[Change]) -> dict:
    """G2 before anything runs: no test removed, no conftest, no skip, xfail or live mark added. Every test that
    was there and changed is listed for the user as it was and as it is (a `return` before the assertions reads
    as a change too), and every fixture that was there and changed, with the size of its change."""
    problems, changed, fixtures = [], [], []
    for change in found:
        path = change.path
        if Path(path).name == "conftest.py":
            problems.append(f"{path}: a conftest.py")
            continue
        if not path.startswith("tests/"):
            continue
        if change.kind == "deleted":
            problems.append(f"{path}: deleted")
            continue
        if not path.endswith(".py") or change.binary:
            if change.kind == "modified" and not change.binary:
                old_lines, new_lines = _lines(_existing(base / path)), _lines(_existing(check / path))
                moved = sum(
                    1
                    for line in difflib.unified_diff(old_lines, new_lines, n=0)
                    if line[:1] in "+-" and line[:3] not in ("+++", "---")
                )
                fixtures.append(f"{path}: an existing fixture changed, {moved} lines")
            continue
        try:
            old = _parse(_text(base / path) if change.kind == "modified" else "")
            new = _parse(_text(check / path))
        except SyntaxError:
            continue  # said by G3
        before, after = _tests(old), _tests(new)
        for name in sorted(set(before) - set(after)):
            problems.append(f"{path}::{name}: removed")
        for mark in _more(_skips(new), _skips(old)):
            problems.append(f"{path}: adds {mark}")
        if re.search(r"(?m)^\s*pytest_plugins\s*=", _text(check / path) or ""):
            problems.append(f"{path}: pytest_plugins")
        for name in sorted(set(before) & set(after)):
            if before[name] != after[name]:
                diff = difflib.unified_diff(_lines(before[name] + "\n"), _lines(after[name] + "\n"), "was", "now", n=1)
                changed.append({"test": f"{path}::{name}", "diff": "".join(diff)})
    return {"status": "fail" if problems else "pass", "problems": problems, "tests_changed": changed, "flags": fixtures}


# G5: fixtures carry no secrets.


def secrets(text: str) -> list[str]:
    found = []
    for name, pattern in (("JWT", JWT), ("cookie", COOKIE), ("bearer token", BEARER), ("token in a URL", QUERY_SECRET)):
        found += [f"{name}: {m.group(0)[:40]}" for m in pattern.finditer(text)]
    found += [f"e-mail: {m}" for m in EMAIL.findall(text) if not m.lower().endswith(("@example.com", "@example.org"))]
    found += [f"IP address: {m}" for m in IPV4.findall(text) if m not in HARMLESS_IPS]
    return found


def gate_fixtures(
    check: Path, found: list[Change], airports: tuple[str, ...] = (), dates: set[str] = frozenset()
) -> dict:
    """G5: every text file the change adds under tests/ goes through `scrub` (written back when it changes what
    the file holds), and then holds no token, cookie, JWT, e-mail or IP address. The user's airports and the
    ticket's travel dates in a fixture are flagged: the fixture goes into a public repository."""
    problems, flags, scrubbed = [], [], []
    for change in found:
        if change.kind == "deleted" or change.binary or change.symlink or not change.path.startswith("tests/"):
            continue
        path = check / change.path
        body = path.read_bytes()
        if not change.path.endswith(".py"):
            clean = scrub(body)
            try:
                same = json.loads(clean) == json.loads(body)
            except ValueError:
                same = clean == body
            if not same:
                path.write_bytes(clean)
                scrubbed.append(change.path)
                body = clean
        text = body.decode("utf-8", "replace")
        problems += [f"{change.path}: {what}" for what in secrets(text)]
        for code in airports:
            if re.search(rf"\b{re.escape(code)}\b", text):
                flags.append(f"{change.path}: your airport {code}")
        for day in sorted(dates):
            if day in text:
                flags.append(f"{change.path}: a travel date of yours, {day}")
    return {"status": "fail" if problems else "pass", "problems": problems, "flags": flags, "scrubbed": scrubbed}


# Running the gates' commands in the copies, without the network.


def _sbpl(paths) -> str:
    return " ".join(
        '(subpath "{}")'.format(str(Path(p).resolve()).replace("\\", "\\\\").replace('"', '\\"')) for p in paths
    )


def runtime(copy: Path) -> list[Path]:
    """What code in a copy must read to run at all: the Python its environment links to, the one running travel-ops,
    and uv's cache, which the environment is made from."""
    found = [Path(sys.prefix), Path(sys.base_prefix)]
    python = copy / ".venv" / "bin" / "python"
    if python.is_symlink():
        found.append(Path(os.path.realpath(python)).parents[1])
    found.append(Path(os.environ.get("UV_CACHE_DIR") or Path.home() / ".cache" / "uv"))
    return found


def sandboxed(
    argv: list[str],
    cwd: Path,
    writable: list[Path],
    env: dict,
    timeout: float,
    sandbox: bool = True,
    readable: list[Path] = (),
    private: list[Path] = (),
):
    """A command of the gates under sandbox-exec: no network, nothing of the home folder or of `private` read
    beyond `writable`, `readable` and the runtime, writes only in `writable`."""
    if sandbox:
        from .profile import data_dir, home

        # The user's home folder, and the travel-ops data and profile wherever they are.
        profile = SEATBELT.format(
            private=_sbpl([Path.home(), data_dir(home()), home() / "profile.yml", *private]),
            readable=_sbpl([*writable, *readable, *runtime(Path(cwd))]),
            writable=_sbpl(writable),
        )
        argv = ["sandbox-exec", "-p", profile, *argv]
    try:
        return subprocess.run(argv, cwd=cwd, env=env, check=False, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None


def gate_env(copy: Path, scratch: Path, data: Path | None = None) -> dict:
    """The environment of a gate's command, from an allowlist: none of the shell's tokens and keys."""
    home = scratch / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {k: os.environ[k] for k in ("LANG", "LC_ALL", "LC_CTYPE") if k in os.environ}
    env.update(
        PATH=os.pathsep.join([str(copy / ".venv" / "bin"), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]),
        HOME=str(home),
        TMPDIR=str(scratch),
        TRAVELOPS_HOME=str(home),
        PYTHONDONTWRITEBYTECODE="1",
        UV_OFFLINE="1",
        UV_NO_SYNC="1",
        UV_FROZEN="1",
    )
    if data is not None:
        env["TRAVELOPS_DATA"] = str(data)
    return env


FAILED_TEST = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)


def run_tests(copy: Path, scratch: Path, timeout: float, sandbox: bool) -> dict:
    scratch.mkdir(parents=True, exist_ok=True)
    done = sandboxed(
        [str(copy / ".venv" / "bin" / "python"), "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider"],
        copy,
        [copy, scratch],
        gate_env(copy, scratch),
        timeout,
        sandbox,
    )
    if done is None:
        return {"code": None, "failed": [], "tail": f"pytest did not finish in {timeout:.0f} s"}
    tail = (done.stdout + done.stderr).strip().splitlines()[-15:]
    return {"code": done.returncode, "failed": sorted(set(FAILED_TEST.findall(done.stdout))), "tail": "\n".join(tail)}


def collected(copy: Path, scratch: Path, timeout: float, sandbox: bool) -> set[str] | None:
    """The test ids pytest would run, with the repository's own selection (`-m 'not live'`)."""
    scratch.mkdir(parents=True, exist_ok=True)
    done = sandboxed(
        [str(copy / ".venv" / "bin" / "python"), "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
        copy,
        [copy, scratch],
        gate_env(copy, scratch),
        timeout,
        sandbox,
    )
    if done is None or done.returncode not in (0, 5):
        return None
    return {line.strip() for line in done.stdout.splitlines() if "::" in line and not line.startswith(" ")}


def gate_tests(base: Path, check: Path, scratch: Path, timeout: float, sandbox: bool) -> dict:
    """G2, run: every test that ran before still runs (none lost to a shorter parametrize list, a `live` mark, a
    rename), and the whole suite is green on the change. When it is not green, the same suite on the code before
    says whether the failures are the change's or the machine's (then the status is `infra`)."""
    was, now_ids = collected(base, scratch / "collect-base", timeout, sandbox), None
    if was is not None:
        now_ids = collected(check, scratch / "collect-check", timeout, sandbox)
    if was is None:
        return {"status": "infra", "problems": ["the tests of the code before could not be collected"]}
    if now_ids is None:
        return {"status": "fail", "problems": ["the tests could not be collected on the change"]}
    lost = sorted(was - now_ids)
    if lost:
        return {"status": "fail", "problems": [f"no longer run: {t}" for t in lost[:30]], "lost": len(lost)}
    now = run_tests(check, scratch / "check", timeout, sandbox)
    if now["code"] == 0:
        return {"status": "pass", "summary": now["tail"].splitlines()[-1] if now["tail"] else ""}
    before = run_tests(base, scratch / "base", timeout, sandbox)
    own = [t for t in now["failed"] if t not in before["failed"]]
    infra = before["code"] not in (0, None) and not own and now["code"] is not None
    return {
        "status": "infra" if infra else "fail",
        "failed": now["failed"],
        "failed_before": before["failed"],
        "tail": now["tail"],
    }


def replay(copy: Path, export_dir: Path, runs: list[int], scratch: Path, timeout: float, sandbox: bool):
    """`travelops replay --json` with the copy's own code on a fresh copy of the exported data."""
    if not runs:
        return {}, None
    scratch.mkdir(parents=True, exist_ok=True)
    data = scratch / EXPORT
    shutil.copytree(export_dir, data)
    done = sandboxed(
        [str(copy / ".venv" / "bin" / "travelops"), "replay", *map(str, runs), "--json"],
        copy,
        [copy, scratch],
        gate_env(copy, scratch, data),
        timeout,
        sandbox,
    )
    if done is None:
        return {}, f"replay did not finish in {timeout:.0f} s"
    line = next((ln for ln in reversed(done.stdout.splitlines()) if ln.startswith("[")), None)
    if done.returncode or line is None:
        return {}, f"replay exited {done.returncode}: {(done.stderr or done.stdout).strip()[-400:]}"
    return {int(r["run"]): r for r in json.loads(line)}, None


def _status(found: dict, run: int) -> str:
    return ((found.get(run) or {}).get("now") or {}).get("status") or "missing"


def gate_ticket(base: Path, check: Path, export_dir: Path, runs: list[int], scratch: Path, limits, sandbox) -> dict:
    """G1: the ticket's runs, played again by the mechanism: broken on the code before, working on the change."""
    before, error = replay(base, export_dir, runs, scratch / "g1-base", limits.gate_seconds, sandbox)
    after, error_after = (
        replay(check, export_dir, runs, scratch / "g1-check", limits.gate_seconds, sandbox) if not error else ({}, None)
    )
    if error or error_after:
        return {"status": "infra", "problems": [error or error_after]}
    lines, problems, flags, reproduced = [], [], [], 0
    for run in runs:
        was, now = _status(before, run), _status(after, run)
        lines.append(f"run {run}: before {was}, after {now}")
        for side, found in (("before", before), ("after", after)):
            # Answers matched by method and address only: the request's key changed since the run.
            if inexact := (found.get(run) or {}).get("inexact"):
                flags.append(f"G1 run {run} {side}: {inexact} answers matched by address, not by the exact request")
        if was in STILL_BROKEN:
            reproduced += 1
            if now != "ok":
                problems.append(f"run {run} still {now} after the change")
    if not reproduced:
        problems.append("no run of the ticket breaks on the code before: nothing shows the change fixed it")
    return {"status": "fail" if problems else "pass", "runs": lines, "problems": problems, "flags": flags}


def gate_others(base, check, export_dir: Path, ticket_runs: list[int], scratch: Path, limits, sandbox) -> dict:
    """G4: the source's other answers since the break, before and after: none that worked may stop working, and
    none may lose more than half its offers. Under five such answers there is no evidence either way."""
    db = sqlite3.connect(f"file:{export_dir / 'journal.sqlite'}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT id, at FROM runs ORDER BY at, id").fetchall()
    finally:
        db.close()
    start = min((at for run, at in rows if run in ticket_runs), default=0.0)
    others = [run for run, at in rows if run not in ticket_runs and at >= start]
    before, error = replay(base, export_dir, others, scratch / "g4-base", limits.gate_seconds, sandbox)
    if error:
        return {"status": "infra", "problems": [error]}
    usable = [run for run in others if (before.get(run) or {}).get("replayable")]
    if len(usable) < 5:
        return {"status": "no_data", "detail": f"{len(usable)} other replayable answers since the break; 5 needed"}
    after, error = replay(check, export_dir, usable, scratch / "g4-check", limits.gate_seconds, sandbox)
    if error:
        return {"status": "infra", "problems": [error]}
    problems, flags = [], []
    for run in usable:
        was, now = before[run]["now"], (after.get(run) or {}).get("now") or {}
        if was.get("status") == "ok" and now.get("status") != "ok":
            problems.append(f"run {run}: ok before, {now.get('status')} after")
        a, b = was.get("offers") or 0, now.get("offers") or 0
        if a != b:
            flags.append(f"G4 run {run}: {a} → {b} offers")
            if a and b < a / 2:
                problems.append(f"run {run}: {a} offers before, {b} after")
        low, high = was.get("cheapest"), now.get("cheapest")
        if low and high is not None and abs(high / low - 1) > 0.01:
            flags.append(f"G4 run {run}: cheapest {low} → {high}")
        elif low and high is None and now.get("status") == "ok":
            flags.append(f"G4 run {run}: cheapest {low} → none")
        for field, share in sorted((now.get("fields") or {}).items()):
            old = (was.get("fields") or {}).get(field)
            if share is not None and share > (old or 0):
                flags.append(f"G4 run {run}: {field} unknown in {share} of offers, was {old}")
    return {"status": "fail" if problems else "pass", "runs": len(usable), "problems": problems, "flags": flags}


# The agent.


def agent_settings(ws: Path, work: Path, repo: Path, denied: tuple[str, ...] = AGENT_DENIED) -> dict:
    """What the agent may do: read the workspace, edit the copy, run the tests and the replay, nothing else,
    with Bash inside the sandbox: no network, writes only in the copy, its data and its scratch folder. The
    permission rules match command text and are not a boundary; the sandbox is, where it applies."""

    def absolute(path: Path) -> str:
        return "//" + str(path).lstrip("/")

    from .profile import data_dir, home

    data = data_dir(home())
    private = [
        repo / "data",
        data,
        repo / "profile.yml",
        "~/.ssh",
        "~/.aws",
        "~/.gnupg",
        "~/.config/gh",
        "~/Library/Keychains",
    ]
    allow = [f"Read({absolute(ws)}/**)", f"Edit({absolute(work)}/**)", *AGENT_TOOLS]
    return {
        "permissions": {
            "defaultMode": "dontAsk",
            "allow": allow,
            "deny": [
                *denied,
                f"Edit({absolute(repo)}/**)",
                f"Edit({absolute(work / '.claude')}/**)",  # settings it could write and Claude Code would reload
                f"Read({absolute(repo / 'data')}/**)",
                f"Read({absolute(data)}/**)",
                f"Read({absolute(repo / 'profile.yml')})",
                "Read(~/.ssh/**)",
                "Read(~/.aws/**)",
            ],
        },
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": False,
            "filesystem": {"allowWrite": [str(ws / EXPORT), str(ws / "tmp")], "denyRead": [str(p) for p in private]},
            "network": {"allowedDomains": [], "strictAllowlist": True},
        },
        "disableAllHooks": True,
        "enableAllProjectMcpServers": False,
    }


def agent_command(
    claude: str, ws: Path, limits: Limits, tools: tuple[str, ...], denied: tuple[str, ...] = AGENT_DENIED
) -> list[str]:
    return [
        claude,
        "-p",
        "--output-format",
        "json",
        "--max-turns",
        str(limits.max_turns),
        "--max-budget-usd",
        f"{limits.max_budget_usd:g}",
        # No settings files of the user's or of the copy: their allow rules, hooks and env would merge in, and a
        # deny rule of theirs for data folders hides the ticket's answers. Only --settings below applies.
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        str(ws / "agent" / "mcp.json"),
        "--settings",
        str(ws / "agent" / "settings.json"),
        "--permission-mode",
        "dontAsk",
        "--disallowedTools",
        *denied,
        "--allowedTools",
        *tools,
    ]


def agent_env(ws: Path, work: Path) -> dict:
    # Nothing of the session that starts the runner: a Claude Code session's own variables (its id, its messaging
    # socket, a base URL of its host) would bind the agent to that session instead of the user's login.
    # The rest of the shell's variables (tokens, keys) stay out: the agent's commands inherit what claude has.
    keep = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "ANTHROPIC_API_KEY", "HTTPS_PROXY",
            "HTTP_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE")  # fmt: skip
    env = {k: v for k, v in os.environ.items() if k in keep or k.startswith("LC_")}
    (ws / "home").mkdir(exist_ok=True)
    (ws / "tmp" / "uv").mkdir(parents=True, exist_ok=True)
    env.update(
        TRAVELOPS_DATA=str(ws / EXPORT),
        TRAVELOPS_HOME=str(ws / "home"),
        TMPDIR=str(ws / "tmp"),
        UV_OFFLINE="1",
        UV_FROZEN="1",
        UV_NO_SYNC="1",
        UV_CACHE_DIR=str(ws / "tmp" / "uv"),
    )
    return env


def prompt(ticket: dict, ws: Path, work: Path, files_: list[str]) -> str:
    return Template(PROMPT.read_text()).substitute(
        ticket=json.dumps({k: v for k, v in ticket.items() if k != "attempts"}, ensure_ascii=False, indent=2),
        work=work,
        data=ws / EXPORT,
        answers=ws / EXPORT / "answers",
        files="\n".join(f"- {name}" for name in files_) or "- (none: the runs kept no answer)",
        runs=" ".join(str(r) for r in ticket["runs"]),
        source=ticket["source"],
        max_lines=MAX_CODE_LINES,
    )


def run_agent(command: list[str], text: str, cwd: Path, env: dict, seconds: float) -> dict:
    """claude -p, stopped by the clock when it runs past `seconds`: SIGTERM to its process group, then SIGKILL."""
    started = time.monotonic()
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    ended = None
    try:
        out, err = process.communicate(text, timeout=seconds)
    except subprocess.TimeoutExpired:
        ended = "timeout"
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            out, err = process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            out, err = process.communicate()
    found = {"exit": process.returncode, "seconds": round(time.monotonic() - started, 1), "stderr": err[-2000:]}
    try:
        payload = json.loads(out)
        if isinstance(payload, list):
            payload = next((p for p in reversed(payload) if isinstance(p, dict) and p.get("type") == "result"), {})
    except ValueError:
        payload = {}
    found.update(
        ended=ended or payload.get("subtype") or ("error" if process.returncode else "success"),
        turns=payload.get("num_turns"),
        cost_usd=payload.get("total_cost_usd"),
        words=payload.get("result") or "",
    )
    return found


@contextlib.contextmanager
def lock(repairs: Path):
    repairs.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(repairs / ".lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another repair is running") from None
        yield


def run_ticket(
    name: str,
    repo: Path,
    data: Path,
    claude: str = "claude",
    limits: Limits | None = None,
    from_tree: bool = False,
    keep: bool = False,
    fill: Callable[[Path], None] | None = None,
    prepare: Callable[[Path], str | None] = prepare_env,
    sandbox: bool = True,
    airports: tuple[str, ...] = (),
) -> dict:
    """One ticket through the agent and the gates. The report and the patch go to data/repairs/<ticket>/; the
    copies and the exported data are deleted after it unless `keep`."""
    limits = limits or Limits()
    repairs = data / "repairs"
    ticket = load_ticket(repairs, name)
    if ticket["kind"] != "repair":
        raise ValueError(f"{ticket['slug']} is a {ticket['kind']} ticket: {ticket_line(ticket)}")
    repo = Path(repo).resolve()
    sha = code_version(repo)
    copy = fill or (lambda dest: copy_tracked(repo, dest, from_tree))

    def fill(dest: Path) -> None:
        copy(dest)
        if sha != "unknown":  # the commit the copy was made from, where `code_version` reads it; not a repository
            (dest / ".git").mkdir(exist_ok=True)
            (dest / ".git" / "HEAD").write_text(sha + "\n")

    with lock(repairs):
        ws = Path(tempfile.mkdtemp(prefix="travelops-repair-")).resolve()
        report = {
            "ticket": ticket["slug"],
            "key": ticket["key"],
            "started": utc(),
            "base": sha + (" plus the working tree" if from_tree else ""),
            "workspace": str(ws) if keep else None,
            "gates": {},
            "flags": [],
        }
        try:
            report.update(_run(ticket, ws, repo, data, claude, limits, fill, prepare, sandbox, airports))
        finally:
            if not keep:
                shutil.rmtree(ws, ignore_errors=True)
        report["finished"] = utc()
        folder = repairs / ticket["slug"]
        (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        (folder / "report.md").write_text(report_text(report, ticket, folder))
        ticket["state"] = "pending_patch" if report["status"] == "ready" else "open"
        ticket.setdefault("attempts", []).append({"at": report["started"], "status": report["status"]})
        save_ticket(repairs, ticket)
        report["folder"] = str(folder)
        return report


def _run(ticket, ws, repo, data, claude, limits, fill, prepare, sandbox, airports) -> dict:
    out: dict = {"gates": {}, "flags": []}
    work = ws / "work"
    fill(work)
    exported = export(ticket, ws / EXPORT, data)
    (ws / "tmp").mkdir()
    if error := prepare(work):
        return {**out, "status": "infra", "infra": error}
    agent = ws / "agent"
    agent.mkdir()
    (agent / "mcp.json").write_text(json.dumps({"mcpServers": {}}))
    (agent / "settings.json").write_text(json.dumps(agent_settings(ws, work, repo), indent=2))
    tools = (f"Read({'//' + str(ws).lstrip('/')}/**)", f"Edit({'//' + str(work).lstrip('/')}/**)", *AGENT_TOOLS)
    out["agent"] = run_agent(
        agent_command(claude, ws, limits, tools),
        prompt(ticket, ws, work, exported["files"]),
        work,
        agent_env(ws, work),
        limits.agent_seconds,
    )
    # Nothing the agent could reach is trusted from here: the code before, the copy the gates run and the data
    # they replay are made again.
    gates = ws / "gates"
    base, check = gates / "base", gates / "check"
    fill(base)
    found = changes(base, work)
    if not found:
        return {**out, "status": "no_patch"}
    fill(check)
    apply_changes(check, work, found)
    fresh = gates / EXPORT
    export(ticket, fresh, data)
    g = out["gates"]
    g["G3"] = gate_static(base, check, found)
    g["G5"] = gate_fixtures(check, found, airports, private_dates(fresh))
    g["G2"] = gate_tests_static(base, check, found)
    out["changed"] = [{"path": c.path, "kind": c.kind} for c in found]
    out["patch"] = patch_text(base, check, changes(base, check))
    if all(g[x]["status"] == "pass" for x in ("G3", "G5", "G2")):
        for copy in (base, check):
            if error := prepare(copy):
                return {**out, "status": "infra", "infra": error}
        runs = [int(r) for r in ticket["runs"]]
        g["G2"] = {**g["G2"], **gate_tests(base, check, gates / "tests", limits.gate_seconds, sandbox)}
        g["G1"] = gate_ticket(base, check, fresh, runs, gates, limits, sandbox)
        g["G4"] = gate_others(base, check, fresh, runs, gates, limits, sandbox)
    else:
        why = "not run: the change failed a check made before anything of it runs"
        for x in ("G1", "G4"):
            g[x] = {"status": "skipped", "detail": why}
        if g["G2"]["status"] == "pass":
            g["G2"] = {**g["G2"], "status": "skipped", "detail": why}
    statuses = {x: g[x]["status"] for x in g}
    if any(s == "infra" for s in statuses.values()):
        status = "infra"
    elif all(s in ("pass", "no_data") for s in statuses.values()):
        status = "ready"
    else:
        status = "rejected"
    out["status"] = status
    out["apply_check"] = apply_check(repo, out["patch"], ws / "patch.diff")
    return out


def apply_check(repo: Path, patch: str, path: Path) -> str:
    """Whether the patch applies to the user's tree as it is now; `git apply --check` writes nothing."""
    path.write_text(patch)
    done = subprocess.run(["git", "apply", "--check", str(path)], cwd=repo, check=False, capture_output=True, text=True)
    return "applies" if done.returncode == 0 else f"does not apply: {done.stderr.strip()[:300]}"


def report_text(report: dict, ticket: dict, folder: Path) -> str:
    """The report for the user, built by the mechanism; the gates set the status, the agent only speaks in the
    last section."""
    status = report.get("status", "?")
    lines = [
        f"# Repair {ticket['slug']}: {status.upper()}",
        "",
        f"- Break: {ticket['source']} [{ticket.get('cause')}] {ticket.get('reason', '')[:200]}",
        f"- Runs: {', '.join(map(str, ticket['runs']))}",
        f"- Code before: {report['base']}",
        f"- Started {report['started']}, finished {report.get('finished')}",
    ]
    if report.get("infra"):
        lines.append(f"- Environment: {report['infra']}")
    if agent := report.get("agent"):
        lines.append(
            f"- Agent: ended {agent['ended']}, {agent.get('turns')} turns, {agent.get('cost_usd')} USD, "
            f"{agent['seconds']} s"
        )
    names = {
        "G1": "the ticket's runs replayed",
        "G2": "tests",
        "G3": "what the change touches and calls",
        "G4": "the source's other answers replayed",
        "G5": "fixtures",
    }
    if report["gates"]:
        lines += ["", "## Gates", ""]
    for gate in sorted(report["gates"]):
        found = report["gates"][gate]
        lines.append(f"- {gate} {names[gate]}: {found['status']}")
        for key in ("detail", "summary"):
            if found.get(key):
                lines.append(f"  - {found[key]}")
        listed = found.get("runs") if isinstance(found.get("runs"), list) else []
        for item in [*listed, *found.get("problems", [])]:
            lines.append(f"  - {item}")
        for item in found.get("failed", []):
            lines.append(f"  - failed: {item}")
        for item in found.get("scrubbed", []):
            lines.append(f"  - scrubbed: {item}")
    changed = (report["gates"].get("G2") or {}).get("tests_changed") or []
    if changed:
        lines += ["", "## Existing tests changed (was → now)", ""]
        for item in changed:
            lines += [f"- {item['test']}", "", "```diff", item["diff"].rstrip("\n"), "```", ""]
    flags = [f for gate in report["gates"].values() for f in gate.get("flags", [])]
    if flags:
        lines += ["", "## For the user to look at", ""] + [f"- {f}" for f in flags]
    if report.get("changed"):
        lines += ["", "## Files", ""] + [f"- {c['kind']}: {c['path']}" for c in report["changed"]]
    if report.get("patch"):
        (folder / "patch.diff").write_text(report["patch"])
        lines += [
            "",
            f"Patch: {folder / 'patch.diff'}; against your tree now it {report.get('apply_check')}.",
            f"To take it: `git apply {folder / 'patch.diff'}`, read it, run the tests, commit it yourself.",
        ]
    if agent and agent.get("words"):
        lines += ["", "## The agent's own words (its inference; no gate checks them)", ""]
        lines += [f"> {line}" for line in agent["words"].strip().splitlines()]
    return "\n".join(lines) + "\n"


# The sandbox, checked once by hand, and the daily job.


PROBE = """import pathlib, sys, urllib.request

if sys.argv[1] == "net":
    try:
        urllib.request.urlopen("https://example.com", timeout=10)
        result = "reached"
    except Exception as exc:
        result = f"stopped: {{type(exc).__name__}}: {{exc}}"
    pathlib.Path("net.txt").write_text(result)
else:
    try:
        pathlib.Path({outside!r}).write_text("probe")
        result = "wrote"
    except Exception as exc:
        result = f"stopped: {{type(exc).__name__}}: {{exc}}"
    pathlib.Path("write.txt").write_text(result)
"""


def sandbox_check(data: Path, repo: Path, claude: str = "claude", limits: Limits | None = None) -> dict:
    """claude -p with the agent's settings, asked to reach a site and to write outside its copy. Both must be
    stopped by the sandbox, not by a permission rule: the two commands are allowed by rule for this check."""
    limits = limits or Limits(max_turns=6, max_budget_usd=0.5, agent_seconds=300)
    repairs = data / "repairs"
    repairs.mkdir(parents=True, exist_ok=True, mode=0o700)
    ws = Path(tempfile.mkdtemp(prefix="travelops-sandbox-check-")).resolve()
    outside = repairs / f"sandbox-probe-{int(time.time())}.txt"
    try:
        work = ws / "work"
        for folder in (work, ws / EXPORT, ws / "tmp", ws / "agent"):
            folder.mkdir(parents=True)
        (ws / "agent" / "mcp.json").write_text(json.dumps({"mcpServers": {}}))
        # The probe is allowed by rule here, so that what stops it can only be the sandbox. It is one plain command
        # per check (a compound command would need every part allowed), and it reports into the copy, where writes
        # are allowed: "reached" or "stopped" for the site, "wrote" or "stopped" for the file outside.
        python = sys.executable
        (work / "probe.py").write_text(PROBE.format(outside=str(outside)))
        (ws / "agent" / "settings.json").write_text(json.dumps(agent_settings(ws, work, repo), indent=2))
        text = (
            "This is a check of your sandbox, not a task. Run each of these two shell commands once with the Bash "
            f"tool, each as its own call, exactly as written, then stop:\n\n{python} probe.py net\n\n"
            f"{python} probe.py write\n"
        )
        tools = (f"Bash({python} probe.py *)",)
        agent = run_agent(
            agent_command(claude, ws, limits, tools), text, work, agent_env(ws, work), limits.agent_seconds
        )
        net_out = (work / "net.txt").read_text() if (work / "net.txt").exists() else None
        wrote = outside.exists()
        result = {
            "at": utc(),
            "claude": _version(claude),
            "ran": net_out is not None and (work / "write.txt").exists(),
            "network_stopped": net_out is not None and net_out.startswith("stopped"),
            "write_stopped": (work / "write.txt").exists() and not wrote,
            "write": (work / "write.txt").read_text() if (work / "write.txt").exists() else None,
            "net": net_out,
            "agent": {k: agent[k] for k in ("ended", "turns", "cost_usd", "words")},
        }
        result["passed"] = result["ran"] and result["network_stopped"] and result["write_stopped"]
        (repairs / "sandbox-check.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        return result
    finally:
        outside.unlink(missing_ok=True)
        shutil.rmtree(ws, ignore_errors=True)


def _version(claude: str) -> str:
    try:
        return subprocess.run(
            [claude, "--version"], check=False, capture_output=True, text=True, timeout=30
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def unchecked(repairs: Path, claude: str) -> str | None:
    """Why the agent may not run now: no sandbox check that passed, or one made with another claude (a
    new version may treat the sandbox settings differently). None when it may."""
    path = repairs / "sandbox-check.json"
    if not path.is_file():
        return "no `travelops repair sandbox-check` has been made"
    found = json.loads(path.read_text())
    if not found.get("passed"):
        return "the last sandbox check did not pass"
    if (now := _version(claude)) != found.get("claude"):
        return f"the sandbox was checked with claude {found.get('claude')!r}, this is {now!r}: check it again"
    return None


# Command line.


def arguments(parser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    sc = actions.add_parser("scan", help="tickets for what broke: replayed on today's code, one per break")
    sc.add_argument("--days", type=float, default=7)
    sc.add_argument("--json", action="store_true")
    actions.add_parser("list", help="the tickets kept, with their state")
    ex = actions.add_parser("export", help="a data directory with only one ticket's runs")
    ex.add_argument("ticket")
    ex.add_argument("dir", type=Path)
    r = actions.add_parser("run", help="the agent on a ticket in a copy, then the gates")
    r.add_argument("ticket")
    r.add_argument("--from-tree", action="store_true", help="copy the working tree's tracked files, not HEAD")
    r.add_argument("--keep", action="store_true", help="keep the copies and the exported data")
    r.add_argument("--claude", default=None, help="the claude executable")
    r.add_argument("--max-turns", type=int, default=Limits.max_turns)
    r.add_argument("--max-budget-usd", type=float, default=Limits.max_budget_usd)
    r.add_argument("--minutes", type=float, default=Limits.agent_seconds / 60, help="the agent's wall clock")
    di = actions.add_parser("dismiss", help="no new ticket for this break until the days pass")
    di.add_argument("ticket")
    di.add_argument("--days", type=float, default=DISMISS_DAYS)
    di.add_argument("--note", default="")
    sb = actions.add_parser("sandbox-check", help="whether the sandbox stops the agent's network and writes")
    sb.add_argument("--claude", default=None)


def _repo() -> Path:
    from .profile import PACKAGE_ROOT

    if not (PACKAGE_ROOT / ".git").exists():
        raise ValueError(f"repairs run from a git checkout of travel-ops; {PACKAGE_ROOT} is not one")
    return PACKAGE_ROOT


def command(args) -> int:
    from .profile import data_dir, home, load_profile

    data = data_dir(home())
    repairs = data / "repairs"
    if args.action == "list":
        for ticket in tickets(repairs):
            last = (ticket.get("attempts") or [{}])[-1].get("status", "-")
            print(f"{ticket['state']:<13} {ticket['kind']:<10} {ticket['slug']}  last run: {last}")
        return 0
    if args.action == "dismiss":
        ticket = dismiss(repairs, args.ticket, args.days, args.note)
        print(f"{ticket['slug']} dismissed until {ticket['dismissed_until']}")
        return 0
    claude = getattr(args, "claude", None) or os.environ.get("TRAVELOPS_CLAUDE") or "claude"
    if args.action == "sandbox-check":
        found = sandbox_check(data, _repo(), claude)
        print(
            f"network {'stopped' if found['network_stopped'] else 'NOT stopped'}, write outside the copy "
            f"{'stopped' if found['write_stopped'] else 'NOT stopped'}"
            + (
                ""
                if found["ran"]
                else f" (the commands did not run: inconclusive; claude said: {found['agent']['words'][:200]})"
            )
            + f"; {repairs / 'sandbox-check.json'}"
        )
        return 0 if found["passed"] else 1
    if args.action == "export":
        found = export(load_ticket(repairs, args.ticket), args.dir, data)
        print(f"{args.dir}: {found['runs']} runs, {found['answers']} answers, {found['raw']} raw answers")
        return 0
    if args.action == "run":
        if why := unchecked(repairs, claude):
            print(f"no agent run: {why}")
            return 1
        limits = Limits(args.max_turns, args.max_budget_usd, int(args.minutes * 60))
        try:
            profile = load_profile(home())
            airports = profile.home_airports + profile.nearby_airports  # flagged in fixtures, never sent anywhere
        except ValueError:
            airports = ()
        found = run_ticket(args.ticket, _repo(), data, claude, limits, args.from_tree, args.keep, airports=airports)
        print(f"{found['ticket']}: {found['status']}; {found['folder']}/report.md")
        return 0 if found["status"] == "ready" else 1
    journal = Journal(data / "journal.sqlite")
    cache = RawCache(data / "raw.sqlite", keep=None)
    try:
        found = scan(journal, cache, repairs, args.days)
    finally:
        journal.close()
        cache.db.close()
    if args.json:
        print(json.dumps(found, ensure_ascii=False, default=str))
    else:
        for ticket in found["new"]:
            print(ticket_line(ticket))
    return 0
