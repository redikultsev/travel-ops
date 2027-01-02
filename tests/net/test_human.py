import json
from contextlib import asynccontextmanager

import pytest

from travelops.net.browser import CHECK_BOX, BrowserSessions
from travelops.net.human import DRAWN, WINDOW, HumanCheck, HumanChecks, Visitor
from travelops.net.limiter import Limiter, Rule

URL = "https://www.trip.example/hotels/list?city=2"
OPTIONS = {"env": {"CAMOU_CONFIG_1": "a browser", "HOME": "/home/someone"}, "firefox_user_prefs": {"x": 1}, "args": []}


class Mouse:
    def __init__(self, page):
        self.page = page

    async def move(self, x, y, steps=1):
        self.page.did.append(("move", x, y))

    async def click(self, x, y, delay=0):
        self.page.did.append(("click", x, y))
        if len([d for d in self.page.did if d[0] == "click"]) >= self.page.needs:
            self.page.url = URL

    async def down(self):
        self.page.did.append(("down",))

    async def up(self):
        self.page.did.append(("up",))


class Context:
    async def storage_state(self):
        return {"cookies": [{"name": "passed", "value": "1"}], "origins": []}


class Page:
    context = Context()

    def __init__(self, needs=3):
        self.url, self.needs, self.did = "https://verify.trip.example/static/check.html", needs, []
        self.mouse = Mouse(self)

    async def title(self):
        return "Verification" if "verify." in self.url else "Hotels"

    async def evaluate(self, script):
        if script == CHECK_BOX:
            return False
        if script in (DRAWN, WINDOW):
            return True if script == DRAWN else [1280, 720]
        return "" if "innerText" in script else [500, 300, 260, 200]

    async def wait_for_timeout(self, ms):
        pass

    async def wait_for_load_state(self, *args, **kw):
        pass

    async def screenshot(self, clip):
        self.clip = clip
        return b"png"


@pytest.fixture
def setup(tmp_path):
    limiter = Limiter(None, default=Rule(interval=0, jitter=0))
    sessions = BrowserSessions(tmp_path, exit_="", proxy=None, limiter=limiter)
    page, closed = Page(), []

    @asynccontextmanager
    async def opener(url, proxy, visitor):
        assert url == URL
        yield page, OPTIONS
        closed.append(1)

    return sessions, limiter, page, closed, HumanChecks(sessions, opener=opener)


async def refused(*args, **kw):
    raise HumanCheck("the site asks")


async def test_the_human_passes_the_check_and_the_source_is_asked_again_as_them(setup):
    sessions, limiter, page, closed, checks = setup
    sessions.capturer = refused
    with pytest.raises(HumanCheck):
        await sessions.search("tripcom", URL, "List")
    limiter.blocked("tripcom/lookup")
    limiter.blocked("booking")
    assert limiter.state("tripcom").quarantined_until > 0

    shown = await checks.open("tripcom")
    assert (shown.state, shown.width, shown.height, shown.picture) == ("asked", 308, 248, b"png")
    assert checks.shown(shown.id) is shown
    again = await checks.answer(shown.id, taps=[[10, 20]])
    assert again.state == "asked" and page.did[-1] == ("click", 486, 296), "the picture's pixels, moved to the page's"
    done = await checks.answer(shown.id, taps=[[30, 40], [300, 240]])
    assert done.state == "passed" and closed == [1]
    assert limiter.state("tripcom").quarantined_until == 0 == limiter.state("tripcom/lookup").quarantined_until
    assert limiter.state("booking").quarantined_until > 0, "another site's refusal stands"

    visitors = []

    async def found(*args, visitor=None):
        visitors.append(visitor)
        return [b"list"]

    sessions.capturer = found
    await sessions.search("tripcom", URL, "List")
    assert visitors[0].known() and json.loads(visitors[0].state.read_text())["cookies"][0]["name"] == "passed"
    with pytest.raises(ValueError, match="has shown no check"):
        await checks.open("tripcom")
    await checks.close()


async def test_a_drag_and_points_outside_the_picture(setup):
    sessions, _, page, closed, checks = setup
    with pytest.raises(ValueError, match="has shown no check"):
        await checks.open("tripcom")
    sessions.visitor("tripcom").ask(URL)
    shown = await checks.open("tripcom")
    for wrong in ({"taps": [[999, 5]]}, {"taps": ["5,5"]}, {}, {"taps": [[1, 1]], "drag": [[1, 1], [2, 2]]},
                  {"drag": [[1, 1]]}):
        with pytest.raises(ValueError):
            await checks.answer(shown.id, **wrong)
    assert page.did == [], "nothing was done on the page"
    await checks.answer(shown.id, drag=[[10, 10], [200, 10]])
    assert [d[0] for d in page.did] == ["move", "down", "move", "up"]
    await checks.close()
    assert closed == [1] and (await checks.answer(shown.id, taps=[[1, 1]])).state == "expired"


def test_a_visitor_keeps_the_browser_and_nothing_of_the_servers_environment(tmp_path):
    visitor = Visitor(tmp_path / "v")
    visitor.keep({"cookies": []}, OPTIONS)
    assert "someone" not in visitor.identity.read_text() and visitor.identity.stat().st_mode & 0o077 == 0
    new = {"env": {"CAMOU_CONFIG_1": "b", "CAMOU_CONFIG_2": "c", "HOME": "/x"}, "firefox_user_prefs": {}, "args": [1]}
    dressed = visitor.dress(new)
    assert dressed["env"]["CAMOU_CONFIG_1"] == "a browser" and "CAMOU_CONFIG_2" not in dressed["env"]
    assert dressed["env"]["HOME"] == "/x" and dressed["args"] == [1] and dressed["firefox_user_prefs"] == {"x": 1}
