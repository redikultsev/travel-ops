import pytest

from travelops.net.browser import BrowserSessions, Session
from travelops.net.client import Blocked


class FakeLauncher:
    def __init__(self, cookies):
        self.cookies, self.calls = cookies, 0

    async def __call__(self, engine, url, ready_cookie, proxy, headless):
        self.calls += 1
        if ready_cookie and ready_cookie not in self.cookies:
            raise Blocked("anti-bot did not issue a session")
        return Session(cookies=dict(self.cookies), user_agent="UA", engine=engine, obtained=0)


async def test_session_is_cached_on_disk(tmp_path):
    launcher = FakeLauncher({"aws-waf-token": "t"})
    s = BrowserSessions(tmp_path, exit_="", proxy=None, launcher=launcher, clock=lambda: 100.0)
    first = await s.get("booking", "https://www.booking.com", engine="chromium", ready_cookie="aws-waf-token")
    again = BrowserSessions(tmp_path, exit_="", proxy=None, launcher=launcher, clock=lambda: 200.0)
    second = await again.get("booking", "https://www.booking.com", engine="chromium", ready_cookie="aws-waf-token")
    assert first.cookies == second.cookies and launcher.calls == 1


async def test_expired_session_is_refreshed(tmp_path):
    launcher = FakeLauncher({"c": "1"})
    now = [0.0]
    s = BrowserSessions(tmp_path, exit_="", proxy=None, launcher=launcher, clock=lambda: now[0])
    await s.get("x", "u", engine="camoufox", max_age=60)
    now[0] = 61
    await s.get("x", "u", engine="camoufox", max_age=60)
    assert launcher.calls == 2


async def test_drop_forces_new_session(tmp_path):
    launcher = FakeLauncher({"c": "1"})
    s = BrowserSessions(tmp_path, exit_="", proxy=None, launcher=launcher, clock=lambda: 0.0)
    await s.get("x", "u", engine="camoufox")
    s.drop("x")
    await s.get("x", "u", engine="camoufox")
    assert launcher.calls == 2


async def test_missing_cookie_is_blocked(tmp_path):
    s = BrowserSessions(tmp_path, exit_="", proxy=None, launcher=FakeLauncher({}), clock=lambda: 0.0)
    with pytest.raises(Blocked):
        await s.get("booking", "u", engine="chromium", ready_cookie="aws-waf-token")


def test_impersonation_matches_engine():
    assert Session({}, "UA", "chromium", 0).impersonate == "chrome"
    assert Session({}, "UA", "camoufox", 0).impersonate == "firefox"


async def test_browser_warmup_obeys_quarantine(tmp_path):
    from collections import Counter
    from travelops.net.limiter import Limiter, Quarantined, Rule

    limiter = Limiter(None, default=Rule(interval=0, jitter=0), clock=lambda: 100.0)
    limiter.blocked("x")
    launcher = FakeLauncher({"c": "1"})
    sessions = BrowserSessions(tmp_path, exit_="", proxy=None, launcher=launcher, limiter=limiter, counts=Counter())
    with pytest.raises(Quarantined):
        await sessions.get("x", "u", engine="camoufox")
    assert launcher.calls == 0


async def test_concurrent_warmups_share_one_launch_and_request_budget(tmp_path):
    import asyncio
    from collections import Counter
    from travelops.net.limiter import Limiter, Rule

    launcher = FakeLauncher({"c": "1"})
    counts = Counter()
    limiter = Limiter(None, default=Rule(interval=0, jitter=0))
    sessions = BrowserSessions(tmp_path, exit_="", proxy=None, launcher=launcher, limiter=limiter, counts=counts)
    await asyncio.gather(*(sessions.get("x", "u", engine="camoufox") for _ in range(2)))
    assert launcher.calls == 1 and counts["x"] == 1


async def test_refused_navigation_does_not_harvest_a_session():
    from travelops.net.browser import _harvest

    class Page:
        async def evaluate(self, expression):
            return "test-agent"

        async def goto(self, *args, **kw):
            return type("Response", (), {"status": 403})()

    class Browser:
        async def new_page(self):
            return Page()

    with pytest.raises(Blocked, match="403"):
        await _harvest(Browser(), "camoufox", "https://example.test", None)


async def test_user_agent_is_read_before_redirect_can_replace_context():
    from travelops.net.browser import _harvest

    class Cookies:
        async def cookies(self):
            return [{"name": "ready", "value": "test"}]

    class Page:
        context = Cookies()
        navigated = False

        async def evaluate(self, expression):
            assert not self.navigated
            return "stable-agent"

        async def goto(self, *args, **kw):
            self.navigated = True
            return type("Response", (), {"status": 200})()

    class Browser:
        async def new_page(self):
            return Page()

    result = await _harvest(Browser(), "chromium", "https://example.test", "ready")
    assert result.user_agent == "stable-agent" and result.cookies == {"ready": "test"}


async def test_chrome_sandbox_is_asked_for_by_the_environment(monkeypatch):
    """Playwright starts Chrome with --no-sandbox unless told otherwise. In a container that allows it, the
    sandbox is turned on by TRAVELOPS_CHROME_SANDBOX=1; the default stays as it was."""
    import playwright.async_api as api

    from travelops.net import browser

    seen = []

    class Stop(Exception):
        pass

    class Chromium:
        async def launch(self, **kwargs):
            seen.append(kwargs)
            raise Stop

    class Playwright:
        chromium = Chromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(api, "async_playwright", lambda: Playwright())
    for value in (None, "1"):
        if value:
            monkeypatch.setenv("TRAVELOPS_CHROME_SANDBOX", value)
        with pytest.raises(Stop):
            await browser.launch("chromium", "https://example.test", None, None, True)
    assert [kw["chromium_sandbox"] for kw in seen] == [False, True]
    assert all(kw["channel"] == "chrome" for kw in seen)


class ProfileLauncher(FakeLauncher):
    def __init__(self, cookies):
        super().__init__(cookies)
        self.profiles = []

    async def __call__(self, engine, url, ready_cookie, proxy, headless, profile=None):
        self.profiles.append(profile)
        return await super().__call__(engine, url, ready_cookie, proxy, headless)


async def test_after_the_owner_signs_in_sessions_are_earned_in_their_profile_and_kept_apart(tmp_path):
    launcher = ProfileLauncher({"aws-waf-token": "t"})
    s = BrowserSessions(tmp_path, exit_="", proxy=None, launcher=launcher, clock=lambda: 100.0)
    await s.get("booking", "https://booking.example/", engine="chromium", ready_cookie="aws-waf-token")
    assert launcher.profiles == [None] and not s.signed_in("booking"), "nobody signed in: an anonymous session"
    opened = []

    async def window(url, profile, proxy):
        opened.append((url, profile))
        assert profile.is_dir() and profile.stat().st_mode & 0o077 == 0, "the profile is the user's alone"

    await s.login("booking", "https://booking.example/sign-in", opener=window)
    assert opened == [("https://booking.example/sign-in", s.profile("booking"))]
    assert s.signed_in("booking") and s.profile("booking") == tmp_path / "profiles" / "booking"
    await s.get("booking", "https://booking.example/", engine="chromium", ready_cookie="aws-waf-token")
    assert launcher.profiles == [None, s.profile("booking")], "the anonymous session is not reused once signed in"
    assert not s.signed_in("airbnb")


def camoufox_double(monkeypatch, tmp_path, download, needs_update=lambda: True):
    """Camoufox's own preparation, without its network and its browser."""
    import camoufox.utils
    from camoufox import geolocation

    base = tmp_path / "geoip.mmdb"
    monkeypatch.setattr(geolocation, "get_mmdb_path", lambda: base)
    monkeypatch.setattr(geolocation, "needs_update", needs_update)
    monkeypatch.setattr(geolocation, "download_mmdb", lambda **kw: download(base))
    monkeypatch.setattr(camoufox.utils, "launch_options", lambda **kw: kw)
    return base


async def test_two_browsers_starting_at_once_prepare_one_after_the_other(monkeypatch, tmp_path):
    """Two sources started together downloaded the GeoIP base through one temporary file, and both failed with
    FileNotFoundError when it was moved into place (2027-01-02)."""
    import asyncio
    import os
    import time

    from travelops.net.browser import camoufox_options

    downloads = []

    def download(base):
        downloads.append(1)
        tmp = base.with_name(f".{base.name}.{os.getpid()}.tmp")  # as camoufox.pkgman.write_atomic names it
        tmp.write_bytes(b"base")
        time.sleep(0.05)
        os.replace(tmp, base)

    base = tmp_path / "geoip.mmdb"
    camoufox_double(monkeypatch, tmp_path, download, needs_update=lambda: not base.exists())
    options = await asyncio.gather(*(asyncio.to_thread(camoufox_options, None, True) for _ in range(3)))
    assert len(downloads) == 1 and base.read_bytes() == b"base"
    assert all(o["geoip"] is True and o["proxy"] is None for o in options)


def test_an_old_geoip_base_serves_when_its_refresh_fails(monkeypatch, tmp_path):
    import os
    import time

    from travelops.net.browser import refresh_geoip

    def offline(base):
        raise OSError("no route to the download")

    base = camoufox_double(monkeypatch, tmp_path, offline)
    with pytest.raises(OSError, match="no route"):
        refresh_geoip()  # there is no base at all: nothing to serve
    base.write_bytes(b"old")
    os.utime(base, (0, 0))
    refresh_geoip()
    assert base.read_bytes() == b"old" and time.time() - base.stat().st_mtime < 60, "tried again in a day"


LIST_PAGE = "https://www.trip.example/flights/list?back=https%3A%2F%2Fverify.example"


@pytest.mark.parametrize(
    ("url", "title", "text", "box", "refused"),
    [
        (LIST_PAGE, "Flights from Ljubljana to Istanbul", "25 flights found", False, False),
        (LIST_PAGE, "Flights", "Please verify you are human", False, True),
        (LIST_PAGE, "Security check", "", False, True),
        (LIST_PAGE, "Flights", "25 flights found", True, True),
        (LIST_PAGE, "Trip.com-Verification", "Select icons in the correct order", False, True),
        ("https://verify.trip.example/static/page.html", "", "", False, True),
    ],
)
async def test_a_page_that_made_no_search_is_a_refusal_only_when_it_shows_a_check(url, title, text, box, refused):
    from travelops.net.browser import CHECK_BOX, HumanCheck, NoAnswer, unanswered

    class Page:
        async def title(self):
            return title

        async def evaluate(self, script):
            return box if script == CHECK_BOX else text

    page = Page()
    page.url = url
    assert type(await unanswered(page)) is (HumanCheck if refused else NoAnswer)


@pytest.mark.parametrize("redirected", [True, False])
async def test_a_check_in_place_of_the_search_box_is_blocked_not_our_error(monkeypatch, redirected):
    """Trip.com sent the hotels page to its verification page, and the run failed after 45 s as `TimeoutError:
    Locator.click` (2027-01-02): our bug by its looks, and the source was not rested."""
    from contextlib import asynccontextmanager

    from playwright.async_api import TimeoutError as PageTimeout

    from travelops.net import browser

    clicks = []

    class Field:
        async def click(self, timeout):
            clicks.append(1)
            raise PageTimeout("Locator.click: Timeout 45000ms exceeded.")

    class Page:
        url = "https://verify.trip.example/static/tripVerify.html" if redirected else "https://www.trip.example/hotels/"

        def on(self, *args):
            pass

        async def goto(self, *args, **kw):
            return type("Response", (), {"status": 200})()

        async def wait_for_load_state(self, *args, **kw):
            pass

        def locator(self, selector):
            return type("Found", (), {"first": Field()})()

        async def title(self):
            return "Trip.com-Verification"

        async def evaluate(self, script):
            return "To continue, please complete the verification test below."

    class Browser:
        async def new_page(self):
            return Page()

    @asynccontextmanager
    async def started(proxy, headless):
        yield Browser()

    monkeypatch.setattr(browser, "camoufox", started)
    with pytest.raises(Blocked, match="prove they are human"):
        await browser.capture("camoufox", "https://www.trip.example/hotels/", "x", None, True, typed=("input", "Town"))
    assert len(clicks) == (0 if redirected else 1), "a page that is a check by its address is not waited on"


async def test_a_page_that_made_no_search_does_not_rest_the_source(tmp_path):
    from travelops.net.browser import NoAnswer
    from travelops.net.limiter import Limiter, Rule

    async def silent(*args):
        raise NoAnswer("the page opened")

    limiter = Limiter(None, default=Rule(interval=0, jitter=0))
    sessions = BrowserSessions(tmp_path, exit_="", proxy=None, capturer=silent, limiter=limiter)
    with pytest.raises(NoAnswer):
        await sessions.search("tripcom", "https://trip.example", "List")
    assert limiter.state("tripcom").quarantined_until == 0
