"""Load the built 3D viewer in headless Chromium and check it runs cleanly.

Opt-in: needs `pip install playwright && playwright install chromium` and the output of
`python sim3d.py`. Run with `pytest -m browser`. Set CHROMIUM_PATH to use an existing
Chromium instead of Playwright's download.
"""

import functools
import os
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

SITE = Path("output/sim3d")
pytestmark = pytest.mark.browser


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def site_url():
    if not (SITE / "data.json").exists():
        pytest.skip("no viewer build: run `python sim3d.py` first")
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(SITE)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        # Software WebGL, so it also runs on CI machines without a GPU.
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None,
                                    args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
        yield browser
        browser.close()


@pytest.fixture(scope="module")
def page(site_url, browser):
    page = browser.new_page(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    page.problems = []
    page.on("pageerror", lambda e: page.problems.append(f"page error: {e}"))
    page.on("console", lambda m: m.type == "error" and page.problems.append(f"console: {m.text}"))
    page.goto(site_url)
    page.locator("body[data-state]").wait_for(timeout=90_000)
    # Stop the render loop so software WebGL cannot starve interaction tests.
    page.evaluate("() => { window.requestAnimationFrame = () => 0; }")
    yield page
    page.close()


# The startup-error tests come first: once the full viewer page is open, its software
# WebGL rendering can starve a new page in the same browser until it times out.
@pytest.fixture
def error_page(browser):
    page = browser.new_page()
    # No external network is necessary to test the startup error paths. Block
    # the CDN scripts and install only the dependency globals that are meant
    # to be available, before the real viewer scripts run.
    page.route("https://**/*", lambda route: route.abort())
    yield page
    page.close()


@pytest.mark.parametrize(("available", "message"), [
    ("window.deck = {MapboxOverlay: function () {}};", "MapLibre"),
    ("window.maplibregl = {Map: function () {}};", "deck.gl"),
])
def test_missing_library_shows_startup_error(error_page, site_url, available, message):
    error_page.add_init_script(available)
    error_page.goto(site_url)
    error_page.locator('body[data-state="error"]').wait_for(timeout=5000)
    assert error_page.is_visible("#loading")
    assert message in error_page.text_content("#loading-msg")


def test_unexpected_startup_error_is_visible(error_page, site_url):
    error_page.add_init_script("""
        window.maplibregl = {Map: function () {}};
        window.deck = {MapboxOverlay: function () {}};
    """)
    # A successful fetch with the wrong data shape fails after JSON parsing.
    error_page.route("**/data.json", lambda route: route.fulfill(json={}))
    error_page.goto(site_url)
    error_page.locator('body[data-state="error"]').wait_for(timeout=5000)
    assert error_page.is_visible("#loading")
    assert "Could not start the viewer" in error_page.text_content("#loading-msg")


def test_viewer_loads_without_errors(page):
    assert page.evaluate("document.body.dataset.state") == "ready", page.text_content("#loading-msg")
    assert page.is_hidden("#loading")
    assert page.problems == []


# Software WebGL renders this scene far too slowly to wait for animation frames, so the
# checks below use controls whose effects on the page are synchronous.

def test_controls_are_wired(page):
    assert page.evaluate("document.querySelectorAll('#scenarios button').length") == 3
    assert page.get_attribute("#scenarios button[data-key=waze]", "aria-pressed") == "true"
    assert page.text_content("#compare").count("%") == 3


def test_keyboard_switches_scenario_and_rides_along(page):
    page.evaluate("document.activeElement && document.activeElement.blur()")
    page.keyboard.press("1")
    assert page.get_attribute("#scenarios button[data-key=habitual]", "aria-pressed") == "true"
    page.keyboard.press("f")
    assert page.is_visible("#follow-card")
    assert page.get_attribute("#v-follow", "aria-pressed") == "true"
    page.keyboard.press("Escape")
    assert page.is_hidden("#follow-card")
    assert page.problems == []


def test_shortcuts_keep_working_after_moving_the_slider(page):
    page.locator("#scenarios button[data-key=waze]").click()
    slider = page.locator("#scrub")
    slider.focus()
    current_time = int(slider.input_value())
    slider.press("ArrowRight")
    assert int(slider.input_value()) > current_time
    play = page.locator("#play")
    assert play.get_attribute("aria-label") == "Play"
    slider.press("Space")
    assert play.get_attribute("aria-label") == "Pause"
    slider.press("Space")
    assert play.get_attribute("aria-label") == "Play"
    for key, scenario in (("1", "habitual"), ("2", "waze"), ("3", "coordinated")):
        slider.press(key)
        assert page.get_attribute(f"#scenarios button[data-key={scenario}]", "aria-pressed") == "true"

    page.locator("#speed").press("1")
    assert page.get_attribute("#scenarios button[data-key=coordinated]", "aria-pressed") == "true"


@pytest.mark.parametrize(
    ("key", "options"),
    [("f", {"ctrlKey": True}), ("1", {"metaKey": True}), ("3", {"altKey": True})],
)
def test_modified_keys_do_not_trigger_viewer_shortcuts(page, key, options):
    page.locator("#v-overview").click()
    page.locator("#scenarios button[data-key=waze]").click()
    event = {"key": key, "bubbles": True, "cancelable": True, **options}
    assert page.evaluate("(init) => document.body.dispatchEvent(new KeyboardEvent('keydown', init))", event)
    assert page.get_attribute("#scenarios button[data-key=waze]", "aria-pressed") == "true"
    assert page.is_hidden("#follow-card")


def test_uppercase_f_and_escape_work_from_the_slider(page):
    page.locator("#v-overview").click()
    page.locator("#scenarios button[data-key=habitual]").click()
    assert page.is_hidden("#follow-card")
    slider = page.locator("#scrub")
    slider.focus()
    # Caps Lock yields an uppercase key even when Shift is not pressed.
    slider.dispatch_event("keydown", {"key": "F", "code": "KeyF", "shiftKey": False})
    assert page.is_visible("#follow-card")
    slider.press("Escape")
    assert page.is_hidden("#follow-card")


def test_simulation_label_is_visible_at_phone_and_desktop_widths(page):
    assert "simulation" in page.title().lower()
    assert page.is_visible("#sim-note")
    page.set_viewport_size({"width": 390, "height": 844})
    try:
        assert page.is_visible("#sim-note")
        assert "not live traffic" in page.text_content("#sim-note")
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})
