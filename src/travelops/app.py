"""Application resources shared by CLI and MCP."""

import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from .journal import Journal
from .memory import Results
from .net.client import Net
from .net.browser import BrowserSessions
from .net.human import HumanChecks
from .net.limiter import Limiter
from .profile import Profile, data_dir, load_profile
from .sources import RULES
from .sources.base import Context
from .watch import Watches

log = logging.getLogger("travelops.app")


@dataclass
class App:
    root: Path
    net: Net
    browser: BrowserSessions
    ctx: Context
    limiter: Limiter
    profile: Profile
    results: Results
    replay: bool = False  # answers come from a recording; nothing goes to the network
    watches: Watches | None = None  # saved searches that `travelops watch run` repeats
    data: Path | None = None  # searches, cache and request budgets; shared by every process that uses it
    journal: Journal | None = None  # what was searched, answered, viewed and chosen; none in a replay
    checks: HumanChecks | None = None  # sites' checks waiting for the human; none in a replay
    closed: bool = False

    async def close(self):
        if not self.closed:
            try:
                if self.checks is not None:
                    await self.checks.close()
                await self.net.close()
            finally:
                self.net.cache.db.close()
                self.limiter.db.close()
                self.results.db.close()
                if self.watches is not None:
                    self.watches.db.close()
                if self.journal is not None:
                    self.journal.close()
                self.closed = True


def build(root: Path, proxy: str | None = None) -> App:
    if os.environ.get("TRAVELOPS_REPLAY"):
        from .replay import build_replay

        return build_replay(Path(os.environ["TRAVELOPS_REPLAY"]))
    root = Path(root).resolve()
    profile = load_profile(root)
    data = data_dir(root)
    data.mkdir(parents=True, exist_ok=True)
    from .search import keep_traces

    keep_traces(data / "errors.log")
    limiter = Limiter(data / "limiter.sqlite", RULES)
    net = Net(data, proxy=proxy, limiter=limiter)
    browser = BrowserSessions(
        data, exit_=net.exit, proxy=net.proxy, limiter=limiter, counts=net.counts, cache=net.cache
    )
    return App(
        root,
        net,
        browser,
        Context(net, browser, lambda: datetime.now(timezone.utc)),
        limiter,
        profile,
        Results(data / "results.sqlite"),
        watches=Watches(data / "watches.sqlite"),
        data=data,
        journal=open_journal(data / "journal.sqlite"),
        checks=HumanChecks(browser),
    )


def open_journal(path: Path) -> Journal | None:
    """The journal, or none when its file cannot be opened: looking back never costs a search."""
    try:
        return Journal(path)
    except sqlite3.Error:
        log.exception("the journal at %s cannot be opened; searching without it", path)
        return None
