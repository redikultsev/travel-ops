"""Anti-bot sessions: a real browser passes the challenge once, the cookies serve plain HTTP afterwards.
Sessions are bound to the exit address (cookies are issued per IP), stored on disk and refreshed when stale.

A source the user signed in to (`travelops login <source>`) has a Chrome profile of its own: the user signs in
there, in a visible window, and its sessions are then earned in that profile, so the site answers as to them.
travel-ops never types a password and keeps no credential but the profile's cookies."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Awaitable, Callable, Literal

from .cache import RawCache
from .client import Blocked, Net, Offline
from .human import HumanCheck, Visitor
from .limiter import Limiter, Quarantined
from .tally import count, seen

log = logging.getLogger("travelops.browser")
Engine = Literal["chromium", "camoufox"]
SIGNED = "signed-in"  # in a source's profile: the user signed in there
READY_TIMEOUT_S = 45
LOGIN_TIMEOUT_S = 900  # a sign-in window the user never closes is closed for them


class BrowserUnavailable(Exception):
    """The browser a source needs is not installed. Not a refusal by the site: nothing is quarantined."""


class NoAnswer(Exception):
    """The page opened, showed no check, and never made the request we wait for. Not a refusal that can be seen: the
    site may have moved its search to another address."""


@dataclass
class Session:
    cookies: dict[str, str]
    user_agent: str
    engine: str
    obtained: float

    @property
    def impersonate(self) -> str:
        return "chrome" if self.engine == "chromium" else "firefox"


Launcher = Callable[..., Awaitable[Session]]  # (engine, url, ready_cookie, proxy, headless[, profile=])


def _chrome(proxy: str | None, headless: bool) -> dict:
    return {
        "channel": "chrome",
        "headless": headless,
        "proxy": {"server": proxy} if proxy else None,
        # Off by default, as Playwright has it: Chrome's sandbox needs user namespaces, which a container may not
        # grant. Where it works, TRAVELOPS_CHROME_SANDBOX=1 turns it on.
        "chromium_sandbox": os.environ.get("TRAVELOPS_CHROME_SANDBOX") == "1",
    }


PREPARING = threading.Lock()  # a thread's, not a task's: a cancelled search leaves its preparation running


def refresh_geoip() -> None:
    """Bring Camoufox's GeoIP base up to date when it is missing or its data is over a week old. An old base still
    places our address, so a refresh that fails costs nothing but a warning and is tried again in a day."""
    from camoufox import geolocation

    base = geolocation.get_mmdb_path()
    if not geolocation.needs_update():
        return
    try:
        geolocation.download_mmdb(progress_callback=lambda *_: None)
    except Exception as exc:
        if not base.exists():
            raise
        log.warning("Camoufox's GeoIP base was not refreshed, the old one serves: %s: %s", type(exc).__name__, exc)
        os.utime(base)  # Camoufox downloads it itself on launch unless it was checked today


def camoufox_options(proxy: str | None, headless: bool) -> dict:
    """What Camoufox is started with. Preparing it downloads the GeoIP base and writes font settings into one cache
    folder, through temporary files named after the process: two at once in one process took each other's file away
    and both searches failed. So one prepares at a time; the browsers themselves still run side by side."""
    from camoufox.utils import launch_options

    with PREPARING:
        refresh_geoip()
        return launch_options(
            headless=headless, proxy={"server": proxy} if proxy else None, geoip=True, pin_cpu_cores=False
        )


@asynccontextmanager
async def camoufox(proxy: str | None, headless: bool, visitor: Visitor | None = None):
    from camoufox.async_api import AsyncCamoufox

    options = await asyncio.to_thread(camoufox_options, proxy, headless)
    if visitor is not None:
        options = visitor.dress(options)
    async with AsyncCamoufox(from_options=options) as browser:
        yield browser


async def launch(
    engine: str, url: str, ready_cookie: str | None, proxy: str | None, headless: bool, profile: Path | None = None
) -> Session:
    if engine == "chromium":
        # The installed Google Chrome, not the bundled Chromium: AWS WAF hands its token to the former and
        # serves the latter a challenge it never passes. Recipe: fare-scraper (MIT), see NOTICE.
        from playwright.async_api import Error, async_playwright

        async with async_playwright() as p:
            try:
                if profile is not None:
                    context = await p.chromium.launch_persistent_context(
                        str(profile), locale="en-GB", **_chrome(proxy, headless)
                    )
                else:
                    browser = await p.chromium.launch(**_chrome(proxy, headless))
                    context = await browser.new_context(locale="en-GB")
            except Error as exc:
                if profile is not None and ("ProcessSingleton" in str(exc) or "already in use" in str(exc)):
                    raise BrowserUnavailable("the sign-in window is still open: close it, then search") from exc
                raise BrowserUnavailable("Google Chrome is not installed; install it to use this source") from exc
            try:
                return await _harvest(context, engine, url, ready_cookie)
            finally:
                await context.close()
    async with camoufox(proxy, headless) as browser:
        return await _harvest(browser, engine, url, ready_cookie)


Capturer = Callable[..., Awaitable[list[bytes]]]
# A check put before the visitor: the address or title of its own page, its words in the text, or a visible box of it.
# Trip.com loads its captcha's script on every page, so a script alone says nothing.
CHECK_PAGE = re.compile(r"^https?://[^/?#]*\bverify\.|^https?://[^?#]*/(?:captcha|challenge)\b", re.IGNORECASE)
CHECK = re.compile(
    r"captcha|not a robot|(?:person|human) or (?:a )?robot|\bverification$|(?:security|verification) (?:check|test)"
    r"|security verification|slide to|drag the slider|unusual (?:traffic|activity)|access (?:is )?denied"
    r"|(?:verify|confirm|are) (?:that )?you(?:['\u2019]re| are)? (?:a )?(?:human|robot)",
    re.IGNORECASE,
)
CHECK_BOX = """() => [...document.querySelectorAll(
  'iframe[src*="captcha" i], [id*="captcha" i], [class*="captcha" i]')].some(e => {
    const b = e.getBoundingClientRect(), s = getComputedStyle(e);
    return b.width > 50 && b.height > 30 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'})"""


def asked_to_prove(what: str) -> HumanCheck:
    return HumanCheck(
        f"the site asks the visitor to prove they are human ({what}): captchas are not solved here, the human can "
        "pass it themselves with `human_check`; then resume the search"
    )


async def shown_check(page) -> str | None:
    """The check a page shows, in its own words; None when it shows none."""
    title = await page.title()
    words = CHECK.search(title) or CHECK.search((await page.evaluate("document.body.innerText"))[:5000])
    if CHECK_PAGE.search(page.url) or words or await page.evaluate(CHECK_BOX):
        return repr(words[0]) if words else "a check on the page"
    return None


async def unanswered(page) -> Exception:
    """Why a page made no search: a check it shows is a refusal; with none in sight, that is all we know."""
    from playwright.async_api import Error

    try:
        title = await page.title()
        if what := await shown_check(page):
            return asked_to_prove(what)
    except Error:
        return NoAnswer("the page opened, did not make the search we know, and could not be read for the reason")
    return NoAnswer(
        f"the page opened and showed no check, but did not make the search we know (titled {title[:80]!r}): "
        "the site may have changed it"
    )


async def capture(
    engine: str,
    url: str,
    pattern: str,
    proxy: str | None,
    headless: bool,
    typed: tuple[str, str] | None = None,
    scrolls: int = 0,
    until=None,
    patience: float = 0,
    then=None,
    visitor: Visitor | None = None,
    enough=None,
    by: float | None = None,
) -> list[bytes]:
    """Open a page as a person would and keep the bodies of the answers it receives from URLs matching `pattern`,
    once the page has had one. For a site whose requests the page signs itself: the browser makes the search, and
    nothing it sends is forged. `typed` is a field and the text a person would type into it, for an answer that
    comes only while one types, such as a search box's suggestions. `until(bodies)` says when a search the page
    keeps polling has finished; the page is watched for up to `patience` seconds for it. `then(bodies)` may give a
    script for the page to run once it is done, as the page's own "show more" would: its text answer is kept too.
    `enough(bodies)` says that the list has ended, and `by` (`time.monotonic()`) when to stop scrolling whatever is left.
    `visitor` is the browser a human passed the site's check in: the page is opened as it, and it keeps the cookies
    the visit leaves. Camoufox only."""
    from playwright.async_api import TimeoutError as PageTimeout

    wanted, bodies, arrived = re.compile(pattern), [], asyncio.Event()

    async with camoufox(proxy, headless, *([visitor] if visitor else [])) as browser:
        if visitor is not None:
            page = await (await browser.new_context(no_viewport=True, storage_state=str(visitor.state))).new_page()
        else:
            page = await browser.new_page()

        async def keep(response):
            if wanted.search(response.url):
                try:
                    bodies.append(await response.body())
                    arrived.set()
                except Exception:  # an answer the page dropped before it finished
                    pass

        page.on("response", keep)
        first = await page.goto(url, wait_until="domcontentloaded")
        if first is not None and first.status in (403, 429, 451):
            raise Blocked(f"browser navigation refused with HTTP {first.status}")
        if CHECK_PAGE.search(page.url):
            raise asked_to_prove("sent to its verification page")
        if typed:
            # A field typed into before the page's scripts are ready takes the text and asks nothing.
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:  # a page that never falls quiet: type anyway
                pass
            field = page.locator(typed[0]).first
            try:
                await field.click(timeout=READY_TIMEOUT_S * 1000)
            except PageTimeout:  # no such field: a check in its place, or a page rebuilt
                raise await unanswered(page) from None
            await page.wait_for_timeout(1500)
            await field.type(typed[1], delay=120)
        try:
            await asyncio.wait_for(arrived.wait(), READY_TIMEOUT_S)
        except TimeoutError:
            raise await unanswered(page) from None
        await page.wait_for_timeout(2000)  # a streamed answer may still be finishing
        if until is not None:
            for _ in range(int(patience * 2)):
                if until(bodies):
                    break
                await page.wait_for_timeout(500)
        if then is not None and (script := then(bodies)):
            try:
                answer = await page.evaluate(script)
                if isinstance(answer, str) and answer:
                    bodies.append(answer.encode())
            except Exception:  # what the page already had stands
                pass
        # A list that grows as a person scrolls: scroll to its end until it stops growing or `scrolls` is spent.
        # A wheel alone stops short of the end, where the next page is asked for (Trip.com, 2026-10-08).
        if scrolls:
            try:
                await page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:  # a page that never falls quiet: scroll anyway
                pass
        for _ in range(scrolls):
            if (enough is not None and enough(bodies)) or (by is not None and time.monotonic() > by):
                break
            before = len(bodies)
            for _ in range(4):
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                await page.mouse.wheel(0, 3000)
                for _ in range(16):
                    await page.wait_for_timeout(250)
                    if len(bodies) > before:
                        break
                if len(bodies) > before:
                    break
                # The end was reached before the last page was drawn, and nothing moves there any more: step back
                # and come to it again (Trip.com fell silent so after nine pages of twenty, 2027-01-02).
                await page.mouse.wheel(0, -4000)
                await page.wait_for_timeout(1500)
            if len(bodies) == before:
                break
            await page.wait_for_timeout(700)
        if visitor is not None:
            visitor.keep(await page.context.storage_state())
    return bodies


CHROME = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
)


def in_use(profile: Path) -> bool:
    """Whether a Chrome runs on `profile` now: its lock names a process that is alive."""
    try:
        pid = int(os.readlink(profile / "SingletonLock").rsplit("-", 1)[1])
        os.kill(pid, 0)
    except (OSError, ValueError, IndexError):
        return False
    return True


async def sign_in(url: str, profile: Path, proxy: str | None = None, timeout: float = LOGIN_TIMEOUT_S) -> None:
    """A visible Chrome on `profile` at `url`, for the user to sign in themselves; returns when they close it.

    A plain Chrome, not one Playwright drives: Google refuses its sign-in in a browser under automation ("This
    browser or app may not be secure", 2026-11-01), and Booking offers it. Its cookies are kept as Playwright's
    Chrome keeps them (a mock keychain, a basic password store), so the searches' headless Chrome reads them."""
    binary = next((path for path in CHROME if Path(path).exists()), None)
    if binary is None:
        raise BrowserUnavailable("Google Chrome is not installed; install it to sign in")
    if in_use(profile):
        # Chrome would hand the window to the search's own headless Chrome and return at once.
        raise BrowserUnavailable("a search is using this profile now: sign in when it has finished")
    arguments = [
        binary,
        f"--user-data-dir={profile}",
        "--use-mock-keychain",
        "--password-store=basic",
        "--no-first-run",
        "--no-default-browser-check",
        "--lang=en-GB",
        *([f"--proxy-server={proxy}"] if proxy else []),
        "--new-window",
        url,
    ]
    window = await asyncio.create_subprocess_exec(
        *arguments, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        await asyncio.wait_for(window.wait(), timeout)
    except TimeoutError:
        window.terminate()
        await window.wait()


async def _harvest(browser, engine: str, url: str, ready_cookie: str | None) -> Session:
    page = await browser.new_page()
    user_agent = await page.evaluate("navigator.userAgent")
    response = await page.goto(url, wait_until="domcontentloaded")
    if response is not None and response.status in (403, 429, 451):
        raise Blocked(f"browser navigation refused with HTTP {response.status}")
    deadline = time.monotonic() + READY_TIMEOUT_S
    while True:
        cookies = {c["name"]: c["value"] for c in await page.context.cookies()}
        if ready_cookie is None or ready_cookie in cookies:
            break
        if time.monotonic() > deadline:
            raise Blocked("anti-bot did not issue a session")
        await asyncio.sleep(1)
    return Session(cookies, user_agent, engine, time.time())


class BrowserSessions:
    def __init__(
        self,
        data_dir: Path,
        *,
        exit_: str,
        proxy: str | None,
        launcher: Launcher = launch,
        capturer: Capturer = capture,
        clock: Callable[[], float] = time.time,
        limiter: Limiter | None = None,
        counts: Counter | None = None,
        cache: RawCache | None = None,
        replay: Net | None = None,
    ) -> None:
        """`cache` keeps what each page answered, as the HTTP client keeps its answers, so that a run is replayed
        from it. `replay` is the offline client of a replayed run: pages are served from its tape, never opened."""
        self.dir = data_dir / "sessions"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.exit, self.proxy, self.launcher, self.clock = exit_, proxy, launcher, clock
        self.capturer = capturer
        self.limiter, self.counts = limiter, counts
        self.cache, self.replay = cache, replay
        self.locks: dict[str, asyncio.Lock] = {}

    def _path(self, source: str) -> Path:
        signed = "+signed-in" if self.signed_in(source) else ""
        return self.dir / f"{source}{signed}@{self.exit or 'direct'}.json".replace(":", "_")

    def profile(self, source: str) -> Path:
        """The Chrome profile the user signs in to for `source`; it exists once they have."""
        return self.dir.parent / "profiles" / source

    def visitor(self, source: str) -> Visitor:
        """The browser in which the human passed `source`'s check, kept per exit address as sessions are."""
        return Visitor(self.dir.parent / "visitors" / f"{source}@{self.exit or 'direct'}".replace(":", "_"))

    def signed_in(self, source: str) -> bool:
        """Whether the user signed in to `source` with `travelops login`: its sessions are theirs, not anyone's."""
        return (self.profile(source) / SIGNED).exists()

    async def login(self, source: str, url: str, opener=sign_in) -> None:
        """A visible window on the source's own profile, for the user to sign in; later sessions are earned there.
        No request of a search: it is the user's own browsing, outside the source's budget."""
        profile = self.profile(source)
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        profile.chmod(0o700)
        await opener(url, profile, self.proxy)
        (profile / SIGNED).touch(mode=0o600)
        self.drop(source)  # a session earned before the sign-in is not theirs

    async def get(
        self,
        source: str,
        url: str,
        *,
        engine: Engine,
        ready_cookie: str | None = None,
        max_age: float = 3600,
        headless: bool = True,
    ) -> Session:
        if self.replay is not None:  # its cookies served the requests that are now played back
            return Session({}, "", engine, self.clock())
        async with self.locks.setdefault(source, asyncio.Lock()):
            path = self._path(source)
            if path.exists():
                session = Session(**json.loads(path.read_text()))
                if session.engine == engine and self.clock() - session.obtained <= max_age:
                    return session
            bucket = Limiter.bucket(source, self.exit)
            if self.limiter is not None:
                await self.limiter.acquire(bucket)
            count(self.counts, source)
            seen("browser_sessions")
            seen(f"bucket:{bucket}")
            try:
                profile = {"profile": self.profile(source)} if self.signed_in(source) else {}
                session = await self.launcher(engine, url, ready_cookie, self.proxy, headless, **profile)
            except Blocked:
                if self.limiter is not None:
                    self.limiter.blocked(bucket)
                raise
            session.obtained = self.clock()
            path.touch(mode=0o600, exist_ok=True)
            path.write_text(json.dumps(asdict(session)))
            return session

    async def search(
        self,
        source: str,
        url: str,
        pattern: str,
        *,
        headless: bool = True,
        typed: tuple[str, str] | None = None,
        queue: str | None = None,
        scrolls: int = 0,
        until=None,
        patience: float = 0,
        then=None,
        enough=None,
        by: float | None = None,
    ) -> list[bytes]:
        """A search the page makes itself: open `url` in a browser and return the answers it got from URLs
        matching `pattern`. One page is one request of the source, spaced and quarantined like any other; `queue`
        is a line of its own, as for HTTP requests."""
        key = RawCache.key("BROWSER", url, pattern, {"typed": typed, "scrolls": scrolls, "queue": queue})
        if self.replay is not None:
            if hit := self.replay._replayed(key, "BROWSER", url):
                return [body.encode() for body in json.loads(hit.body)]
            self.replay.missed += 1
            raise Offline(f"the replay holds no page for {url}")
        bucket = Limiter.bucket(f"{source}/{queue}" if queue else source, self.exit)
        if self.limiter is not None:
            main = Limiter.bucket(source, self.exit)
            if queue and (rest := self.limiter.state(main).quarantined_until) > self.limiter.clock():
                raise Quarantined(main, rest)
            await self.limiter.acquire(bucket)
        count(self.counts, source)
        seen("browser_pages")
        seen(f"bucket:{bucket}")
        try:
            visitor = self.visitor(source)
            extra = {
                **({"visitor": visitor} if visitor.known() else {}),
                **({"typed": typed} if typed else {}),
                **({"scrolls": scrolls} if scrolls else {}),
                **({"until": until, "patience": patience} if until else {}),
                **({"then": then} if then else {}),
                **({"enough": enough} if enough else {}),
                **({"by": by} if by else {}),
            }
            bodies = await self.capturer("camoufox", url, pattern, self.proxy, headless, **extra)
        except Blocked as refusal:
            if isinstance(refusal, HumanCheck):
                visitor.ask(url)
            if self.limiter is not None:
                self.limiter.blocked(bucket)
                if queue:  # a refusal on any line rests the whole site
                    self.limiter.blocked(Limiter.bucket(source, self.exit))
            raise
        if self.limiter is not None:
            self.limiter.succeeded(bucket)
        if self.cache is not None:
            kept = json.dumps([body.decode("utf-8", "replace") for body in bodies]).encode()
            self.cache.put(key, source, url, 200, kept, "BROWSER")
        return bodies

    def drop(self, source: str) -> None:
        self._path(source).unlink(missing_ok=True)
