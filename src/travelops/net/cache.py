"""Cache of raw responses. Raw, not parsed: a broken parser is fixed on saved answers without any request.
Cached prices are never shown as fresh — the search always fetches live; the cache serves repeats and repairs.

A request's key names the latest answer to it; each answer's body is kept apart under its own hash, so a run's tape
still finds the very answer it was served after the same request was answered anew."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .tally import taped


@dataclass
class Cached:
    status: int
    body: bytes
    url: str
    at: float
    method: str = ""


INCREMENTAL = 2  # sqlite's auto_vacuum mode in which free pages are given back on request

KEEP_RAW = 30 * 86400.0  # as long as the journal keeps answers: what broke in a month is replayed from here


def digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


class RawCache:
    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time, keep: float | None = KEEP_RAW):
        self.clock = clock
        if path is not None:
            # The sites' answers to the user's searches, with whatever session data they carry.
            Path(path).touch(mode=0o600)
            Path(path).chmod(0o600)
        self.db = sqlite3.connect(path or ":memory:")
        if self.db.execute("PRAGMA auto_vacuum").fetchone()[0] != INCREMENTAL:
            # A file made before the cache gave space back: switched once, which takes one full rewrite.
            self.db.execute(f"PRAGMA auto_vacuum = {INCREMENTAL}")
            self.db.execute("VACUUM")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS raw (key TEXT PRIMARY KEY, at REAL, source TEXT, url TEXT,"
            " status INTEGER, body BLOB)"
        )
        have = {row[1] for row in self.db.execute("PRAGMA table_info(raw)")}
        for column in ("sha", "method"):
            if column not in have:
                self.db.execute(f"ALTER TABLE raw ADD COLUMN {column} TEXT")
        # `at` is when an answer was last stored or served: what a run still uses is not pruned under it.
        self.db.execute("CREATE TABLE IF NOT EXISTS bodies (sha TEXT PRIMARY KEY, at REAL, status INTEGER, body BLOB)")
        self.db.execute("CREATE INDEX IF NOT EXISTS raw_at ON raw (at)")
        self.db.execute("CREATE INDEX IF NOT EXISTS bodies_at ON bodies (at)")
        if keep is not None:
            cutoff = self.clock() - keep
            self.db.execute("DELETE FROM bodies WHERE at < ?", (cutoff,))
            self.db.execute(
                "DELETE FROM raw WHERE (sha IS NULL AND at < ?) OR (sha IS NOT NULL AND sha NOT IN"
                " (SELECT sha FROM bodies))",
                (cutoff,),
            )
        self.db.commit()
        # What was pruned goes back to the disk; the pragma frees one page per row stepped, so it is read out.
        self.db.execute("PRAGMA incremental_vacuum").fetchall()

    @staticmethod
    def key(method: str, url: str, params: object, body: object) -> str:
        blob = json.dumps([method.upper(), url, params, body], sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    def put(self, key: str, source: str, url: str, status: int, body: bytes, method: str = "") -> None:
        sha, now = digest(body), self.clock()
        self.db.execute("INSERT OR REPLACE INTO bodies VALUES (?, ?, ?, ?)", (sha, now, status, body))
        self.db.execute(
            "INSERT OR REPLACE INTO raw (key, at, source, url, status, body, sha, method) VALUES (?, ?, ?, ?, ?, NULL,"
            " ?, ?)",
            (key, now, source, url, status, sha, method.upper()),
        )
        self.db.commit()
        taped(key, sha, method.upper(), url)

    def _row(self, where: str, value: str):
        return self.db.execute(
            "SELECT raw.status, COALESCE(bodies.body, raw.body), raw.url, raw.at, raw.method, raw.sha FROM raw"
            f" LEFT JOIN bodies ON bodies.sha = raw.sha WHERE {where} = ?",
            (value,),
        ).fetchone()

    def get(self, key: str, max_age: float) -> Cached | None:
        row = self._row("raw.key", key)
        if row is None or row[1] is None or self.clock() - row[3] > max_age:
            return None
        taped(key, row[5], row[4], row[2])  # what a run was served from the cache is on its tape as well
        if row[5]:
            self.db.execute("UPDATE bodies SET at = ? WHERE sha = ?", (self.clock(), row[5]))
            self.db.commit()
        return Cached(*row[:5])

    def kept(self, key: str, sha: str | None = None) -> Cached | None:
        """The answer a tape names: its very body when the tape knows its hash, else the latest one to `key`. For
        a replay: nothing is taped, and an answer of any age serves."""
        if sha:
            row = self.db.execute("SELECT status, body, at FROM bodies WHERE sha = ?", (sha,)).fetchone()
            return Cached(row[0], row[1], "", row[2]) if row else None
        row = self._row("raw.key", key)
        return Cached(*row[:5]) if row is not None and row[1] is not None else None

    def latest(self, source: str, limit: int) -> list[Cached]:
        rows = self.db.execute(
            "SELECT raw.status, COALESCE(bodies.body, raw.body), raw.url, raw.at, raw.method FROM raw"
            " LEFT JOIN bodies ON bodies.sha = raw.sha WHERE raw.source = ? ORDER BY raw.at DESC, raw.rowid DESC"
            " LIMIT ?",
            (source, limit),
        ).fetchall()
        return [Cached(*r) for r in rows]

    def copy_tape(self, tape: list, into: RawCache) -> int:
        """The answers on a tape, copied into another cache (a repair's export): the request rows with the bodies
        they name. Returns how many entries found their answer."""
        found = 0
        for entry in tape:
            key, sha = (entry[0], entry[1]) if isinstance(entry, list) else (entry, None)
            row = self.db.execute(
                "SELECT key, at, source, url, status, body, sha, method FROM raw WHERE key = ?", (key,)
            ).fetchone()
            if row is not None:
                into.db.execute(
                    "INSERT OR REPLACE INTO raw (key, at, source, url, status, body, sha, method)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    row,
                )
            for wanted in {sha, row[6] if row else None} - {None}:
                if body := self.db.execute(
                    "SELECT sha, at, status, body FROM bodies WHERE sha = ?", (wanted,)
                ).fetchone():
                    into.db.execute("INSERT OR REPLACE INTO bodies VALUES (?, ?, ?, ?)", body)
            found += self.kept(key, sha) is not None
        into.db.commit()
        return found
