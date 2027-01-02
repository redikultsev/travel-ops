"""A site's check that a visitor is human, passed by the human themselves. The page that shows it stays open here;
they are shown its picture, and what they tap or drag on it is repeated on the page, nothing else. travel-ops never
works the answer out. A passed check is kept as that browser's own cookies and identity (`Visitor`), so the next
searches come back as the same visitor, and the source's rest ends: the refusal it was for is over."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .client import Blocked
from .limiter import Limiter

log = logging.getLogger("travelops.human")
TTL_S = 3 * 3600  # people answer late; still closed in the end: an open browser costs memory
SETTLE_S = 12  # how long a page may take to let the visitor through after their last tap
MARGIN = 24
DRAWN_S = 15  # how long the check may take to draw itself after its page has opened
WIDEST = (900, 700)  # a check's box larger than this is the page itself: then the whole window is shown
# The box of the check, to cut the picture to it.
BOX = """() => {
  const found = [...document.querySelectorAll('#verification-code, iframe[src*="captcha" i], [id*="captcha" i], '
    + '[class*="captcha" i], [class*="cpt-" i], [class*="verif" i]')].map(e => e.getBoundingClientRect())
    .filter(b => b.width > 50 && b.height > 30);
  if (!found.length) return null;
  const x = Math.min(...found.map(b => b.left)), y = Math.min(...found.map(b => b.top));
  return [x, y, Math.max(...found.map(b => b.right)) - x, Math.max(...found.map(b => b.bottom)) - y];
}"""


# Whether the check has drawn what the human is asked about: a picture, a canvas or a frame of its own.
DRAWN = """() => [...document.querySelectorAll('img, canvas, iframe')].some(e => {
  const b = e.getBoundingClientRect();
  return b.width > 100 && b.height > 60 && (e.tagName !== 'IMG' || (e.complete && e.naturalWidth > 50))
    && e.closest('#verification-code, [id*="captcha" i], [class*="captcha" i], [class*="cpt-" i], [class*="verif" i]');
})"""
WINDOW = "() => [window.innerWidth, window.innerHeight]"


class HumanCheck(Blocked):
    """The site asks the visitor to prove they are human. A refusal until the human does."""


class Visitor:
    """One browser of a source, kept after its human passed a check: cookies and storage (`state`), and the
    settings Camoufox made for it (`identity`), because a check is passed by a browser, not by a cookie alone."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.state, self.identity, self.asked = folder / "state.json", folder / "identity.json", folder / "check.json"

    def known(self) -> bool:
        return self.state.exists() and self.identity.exists()

    def _write(self, path: Path, value) -> None:
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        part = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}")
        part.touch(mode=0o600)
        part.write_text(json.dumps(value))
        part.replace(path)

    def keep(self, state: dict, options: dict | None = None) -> None:
        if options is not None:
            # Only what Camoufox made: the rest of the environment is the server's own.
            mine = {k: v for k, v in options.get("env", {}).items() if k.startswith("CAMOU_") or k == "FONTCONFIG_FILE"}
            self._write(self.identity, {"env": mine, "firefox_user_prefs": options.get("firefox_user_prefs")})
        self._write(self.state, state)

    def dress(self, options: dict) -> dict:
        """Launch options with this visitor's identity in place of the new one they were made with."""
        try:
            kept = json.loads(self.identity.read_text())
        except (OSError, ValueError):
            return options
        env = {k: v for k, v in options.get("env", {}).items() if not k.startswith("CAMOU_")}
        env.update(kept["env"])
        if not Path(env.get("FONTCONFIG_FILE") or "/").is_file():  # the fonts' settings live in a cache
            env["FONTCONFIG_FILE"] = options.get("env", {}).get("FONTCONFIG_FILE", "")
        return {**options, "env": env, "firefox_user_prefs": kept["firefox_user_prefs"]}

    def ask(self, url: str) -> None:
        """Remember the page that showed a check, for the human to open."""
        self._write(self.asked, {"url": url, "at": time.time()})

    def waiting(self) -> str | None:
        try:
            return json.loads(self.asked.read_text())["url"]
        except (OSError, ValueError, KeyError):
            return None


@dataclass
class Shown:
    """What the human is shown: `asked` with a picture, or how it ended: `passed`, `expired`."""

    id: str
    source: str
    state: str
    picture: bytes = b""
    width: int = 0
    height: int = 0
    expires: float = 0.0


@dataclass
class _Open:
    id: str
    source: str
    page: object
    options: dict
    close: Callable
    expires: float
    corner: tuple[float, float] = (0.0, 0.0)
    shown: Shown | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@asynccontextmanager
async def window(url: str, proxy: str | None, visitor: Visitor):
    """A browser on `url` that lives until the caller leaves: its page and the options it was started with."""
    from camoufox.async_api import AsyncCamoufox

    from .browser import camoufox_options

    options = await asyncio.to_thread(camoufox_options, proxy, True)
    if visitor.known():
        options = visitor.dress(options)
    async with AsyncCamoufox(from_options=options) as browser:
        # The window Camoufox made, not Playwright's 1280 by 720: the page is laid out for the former.
        kept = {"storage_state": str(visitor.state)} if visitor.known() else {}
        context = await browser.new_context(no_viewport=True, **kept)
        page = await context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        try:
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:  # a page that never falls quiet
            pass
        yield page, options


class HumanChecks:
    """The checks that wait for a human, one a source. Each holds a browser open until it is passed or too old."""

    def __init__(self, browser, *, opener=window, clock: Callable[[], float] = time.time) -> None:
        self.browser, self.opener, self.clock = browser, opener, clock
        self.open_checks: dict[str, _Open] = {}
        self.starting = asyncio.Lock()
        self._timers: set[asyncio.Task] = set()

    async def open(self, source: str) -> Shown:
        """The check `source` showed a search last, opened again for the human."""
        visitor = self.browser.visitor(source)
        url = visitor.waiting()
        if url is None:
            raise ValueError(f"{source} has shown no check: search it first")
        async with self.starting:
            for check in [c for c in self.open_checks.values() if c.source == source]:
                await self._close(check)
            manager = self.opener(url, self.browser.proxy, visitor)
            page, options = await manager.__aenter__()

            async def close():
                await manager.__aexit__(None, None, None)

            check = _Open(uuid.uuid4().hex[:12], source, page, options, close, self.clock() + TTL_S)
            self.open_checks[check.id] = check
        timer = asyncio.create_task(self._expire(check))
        self._timers.add(timer)
        timer.add_done_callback(self._timers.discard)
        async with check.lock:
            for _ in range(DRAWN_S * 2):
                try:
                    if await page.evaluate(DRAWN):
                        break
                except Exception:  # it is moving to another page
                    pass
                await page.wait_for_timeout(500)
            return await self._look(check)

    async def answer(self, ident: str, taps: list | None = None, drag: list | None = None) -> Shown:
        """Repeat on the page what the human did on its picture, in the picture's own pixels."""
        check = self.open_checks.get(ident)
        if check is None:
            return Shown(ident, "", "expired")
        taps, drag = points(taps, check.shown), points(drag, check.shown)
        if bool(taps) == bool(drag):
            raise ValueError("give the human's `taps`, or their `drag` from one point to another")
        if drag and len(drag) < 2:
            raise ValueError("`drag` needs the point they pressed and the point they let go")
        async with check.lock:
            left, top = check.corner
            mouse = check.page.mouse
            for x, y in taps:
                await mouse.move(left + x, top + y, steps=10)
                await mouse.click(left + x, top + y, delay=80)
                await check.page.wait_for_timeout(450)
            if drag:
                await mouse.move(left + drag[0][0], top + drag[0][1], steps=10)
                await mouse.down()
                for x, y in drag[1:]:
                    await mouse.move(left + x, top + y, steps=25)
                await mouse.up()
            return await self._look(check, settle=SETTLE_S)

    def shown(self, ident: str) -> Shown | None:
        check = self.open_checks.get(ident)
        return check.shown if check else None

    async def close(self) -> None:
        for timer in list(self._timers):
            timer.cancel()
        for check in list(self.open_checks.values()):
            await self._close(check)

    async def _look(self, check: _Open, settle: float = 0) -> Shown:
        """The page now: still a check, with its picture, or the site's own page again. A page on its way from one
        to the other is looked at again for `settle` seconds; a check that stays is shown as it is by then."""
        from .browser import shown_check

        page = check.page
        for left in range(int(settle) * 2, -1, -1):
            try:
                still = await shown_check(page)
            except Exception:  # it is moving to another page
                still = "moving"
            if still is None:
                return await self._passed(check)
            if left:
                await page.wait_for_timeout(500)
        width, height = await page.evaluate(WINDOW)
        box = await page.evaluate(BOX)
        clip = {"x": 0, "y": 0, "width": width, "height": height}
        if box and box[2] <= WIDEST[0] and box[3] <= WIDEST[1]:
            x, y = max(0, box[0] - MARGIN), max(0, box[1] - MARGIN)
            right, bottom = min(width, box[0] + box[2] + MARGIN), min(height, box[1] + box[3] + MARGIN)
            if right - x > 50 and bottom - y > 30:
                clip = {"x": x, "y": y, "width": right - x, "height": bottom - y}
        check.corner = (clip["x"], clip["y"])
        picture = await page.screenshot(clip=clip)
        check.shown = Shown(
            check.id, check.source, "asked", picture, round(clip["width"]), round(clip["height"]), check.expires
        )
        return check.shown

    async def _passed(self, check: _Open) -> Shown:
        try:
            await check.page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass
        visitor = self.browser.visitor(check.source)
        visitor.keep(await check.page.context.storage_state(), check.options)
        visitor.asked.unlink(missing_ok=True)
        if self.browser.limiter is not None:
            self.browser.limiter.forgive(Limiter.bucket(check.source, self.browser.exit))
        await self._close(check)
        return Shown(check.id, check.source, "passed")

    async def _close(self, check: _Open) -> None:
        if self.open_checks.pop(check.id, None) is None:
            return
        try:
            await check.close()
        except Exception:
            log.exception("could not close the check of %s", check.source)

    async def _expire(self, check: _Open) -> None:
        await asyncio.sleep(max(0.0, check.expires - self.clock()))
        async with check.lock:
            await self._close(check)


def points(given: list | None, shown: Shown | None) -> list[tuple[float, float]]:
    """The human's points, each inside the picture they were shown."""
    found = []
    for point in given or []:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError("a point is [x, y] in the picture's pixels")
        x, y = point
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (x, y)):
            raise ValueError("a point is [x, y] in the picture's pixels")
        if shown is None or not (0 <= x <= shown.width and 0 <= y <= shown.height):
            raise ValueError(f"the point {x}, {y} is outside the picture")
        found.append((float(x), float(y)))
    return found
