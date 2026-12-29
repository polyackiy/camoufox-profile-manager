"""Exercise a disposable installed desktop and two real Camoufox profiles on loopback."""

import argparse
import hashlib
import os
import platform
import secrets
import socket
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil
from marionette_driver.marionette import Marionette
from playwright.sync_api import expect, sync_playwright
from scripts.installed_sync_acceptance import Device, desktop_package, install_copy, wait_for


class Site(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = b"""<!doctype html><body style="height:30000px" data-count="0">
        <button style="height:80px;width:160px" onclick="document.body.dataset.count++;document.body.dataset.single=String(event.isTrusted &amp;&amp; event.detail===1)">Click</button>
        <input style="width:160px"><em style="display:block;height:29000px">Scroll</em>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def profile(device, name):
    info = device.call(
        "/profiles",
        {
            "name": name,
            "fingerprint_preset": "windows:0",
            # Leave room for the menu bar and Dock on smaller desktops so
            # the OS need not clamp two otherwise identical windows differently.
            "browser_settings": {
                "window_width": 960,
                "window_height": 600,
                "geolocation": {"lat": 50.0, "lon": 10.0},
            },
        },
    )
    directory = Path(info["storage_path"]).resolve()
    assert directory.is_relative_to(device.work.resolve())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with (directory / "user.js").open("x") as preferences:
        preferences.write(f'user_pref("marionette.port", {port});\n')
    return info["id"], port


def connect(device, port, url):
    m = Marionette(host="127.0.0.1", port=port, startup_timeout=100)
    m.start_session(timeout=100)
    browser = psutil.Process(m.process_id)
    assert psutil.Process(device.process.pid) in browser.parents()
    with Path(browser.exe()).open("rb") as binary:
        print(
            "Browser",
            m.session["browserVersion"],
            hashlib.file_digest(binary, "sha256").hexdigest(),
        )
    m.navigate(url)
    assert m.get_url() == url
    print("Viewport", m.execute_script("return [innerWidth,innerHeight]"), flush=True)
    return m


def clicks(m):
    return m.execute_script("return document.body.dataset.count")


def position(m):
    return m.execute_script("return scrollY")


def wheel(m, dy):
    m.actions.perform(
        [
            {
                "type": "wheel",
                "id": "wheel",
                "actions": [
                    {
                        "type": "scroll",
                        "x": 400,
                        "y": 380,
                        "deltaX": 0,
                        "deltaY": dy,
                        "duration": 0,
                        "origin": "viewport",
                    }
                ],
            }
        ]
    )


def pointer(source, actions):
    source.actions.perform(
        [
            {
                "type": "pointer",
                "id": "mouse",
                "parameters": {"pointerType": "mouse"},
                "actions": actions,
            }
        ]
    )


def move_pointer(source, x, y):
    pointer(
        source, [{"type": "pointerMove", "origin": "viewport", "duration": 100, "x": x, "y": y}]
    )


def click_button(source):
    move_pointer(source, 64, 40)
    wait_for(lambda: source.execute_script("return !!document.querySelector('button:hover')"), 8)
    pointer(source, [{"type": "pointerDown", "button": 0}, {"type": "pointerUp", "button": 0}])
    assert source.execute_script("return document.body.dataset.single") == "true"


def exercise(d, url, screenshot, archives):
    leader, lp = profile(d, "Leader")
    follower, fp = profile(d, "Follower")
    d.call(f"/profiles/{follower}/launch", {"headless": False})
    target = connect(d, fp, url)
    ui = d.page
    ui.set_default_timeout(60000)
    ui.goto(d.origin)

    def button(name):
        return ui.get_by_role("button", name=name, exact=True)

    opener = button("Synchronize actions")
    opener.focus()
    opener.press("Enter")
    select = ui.get_by_label("Leader", exact=True)
    expect(select).to_be_focused()
    select.select_option(leader)
    selected = ui.locator(f'input[value="{follower}"]')
    selected.focus()
    expect(selected).to_be_focused()
    selected.press("Space")
    peer = ui.context.new_page()
    peer.goto(d.origin)
    for locale, language, label, action in (
        ("ru", "Language", "Ведущий", "Подготовить"),
        ("zh-CN", "Язык интерфейса", "主控", "准备"),
        ("en", "界面语言", "Leader", "Prepare"),
    ):
        peer.get_by_role("combobox", name=language, exact=True).select_option(locale, timeout=8000)
        ui.bring_to_front()
        expect(ui.get_by_label(label, exact=True)).to_have_value(leader)
        expect(selected).to_be_checked()
        expect(button(action)).to_be_enabled()
    peer.close()
    print("Keyboard and languages passed")
    with ui.expect_response(lambda r: r.url.endswith("/action-sync/prepare")) as req:
        button("Prepare").click()
    assert req.value.ok, req.value.status
    session_id = req.value.json()["id"]

    def report():
        state = d.call("/action-sync/status", {"id": session_id})
        row = state["followers"][0]
        print(
            "Phase",
            state["phase"],
            state.get("reason"),
            row["last_acknowledged"],
            row["in_flight"],
            row["uncertain"],
        )

    # Prepare only assigns a session ID. Marionette can accept a connection
    # before the SDK has finished configuring the initial tab and extension.
    # Wait for the installed manager to publish the ready browser context.
    def leader_ready():
        active = d.call("/browsers/active")["active_browsers"]
        return any(item["profile_id"] == leader for item in active)

    wait_for(leader_ready, 120)
    source = connect(d, lp, url)
    panel = ui.get_by_role("region", name="Review synchronized actions")
    status = panel.get_by_role("status")
    expect(status).to_have_text("Paused", timeout=60000)
    local = url.startswith("http://127.0.0.1:")
    expect(panel.get_by_role("button", name="Start")).to_be_disabled()
    if local:
        click_button(source)
        assert clicks(source) == "1" and clicks(target) == "0"
        move_pointer(source, 400, 380)
    panel.get_by_role("checkbox").check()
    panel.get_by_role("button", name="Start").click()
    try:
        expect(status).to_have_text("Running", timeout=35000)
    except AssertionError:
        report()
        raise
    print("Running", flush=True)
    # Separate paused and live pointer actions even on fast hosts.
    ui.wait_for_timeout(1000)
    wait_for(lambda: source.execute_script("return document.visibilityState === 'visible'"), 8)
    if local:
        assert clicks(target) == "0"
        click_button(source)
        assert clicks(source) == "2"
        print("Leader received trusted single click", flush=True)
        # Cold Intel Mac runners can spend tens of seconds opening a tab.
        # Distinguish delayed first delivery from no delivery. Only the test
        # observer waits longer. Never send another click or renew its expiry.
        started = time.monotonic()
        intel_mac = platform.system() == "Darwin" and platform.machine() == "x86_64"
        try:
            wait_for(lambda: clicks(target) == "1", 30 if intel_mac else 8)
        finally:
            print("First click observation (s)", round(time.monotonic() - started, 2))
            report()
        source.find_element("css selector", "input").click()
        time.sleep(0.5)
        assert not target.execute_script("return document.activeElement.matches('input')")
    move_pointer(source, 400, 380)
    if local:
        # Keep the pointer off the previously focused input. Require the
        # compositor to hit the intended region before sending a real burst.
        hover = "return !!document.querySelector('em:hover')"
        wait_for(lambda: source.execute_script(hover), 8)
        time.sleep(0.3)
        assert source.execute_script(hover)
    for dy in (96, -96, 96):
        before = position(source)
        for _ in range(24):
            wheel(source, dy)
            time.sleep(0.055)
        time.sleep(1)
        goal = position(source)

        assert (goal - before) * dy > 0
        try:
            wait_for(lambda goal=goal: abs(position(target) - goal) <= 0.5, 8)
        finally:
            print("Positions", goal, position(target), flush=True)
            report()
        expect(status).to_have_text("Running")
        if local:
            assert clicks(target) == "1"
    if screenshot:
        panel.screenshot(path=screenshot)
    panel.get_by_role("button", name="Stop").click()
    expect(status).to_have_text("Stopped", timeout=15000)
    wheel(source, 180)
    time.sleep(1)
    assert position(source) > goal and abs(position(target) - goal) <= 0.5
    print("Stop isolated", flush=True)
    if archives:
        from scripts.installed_action_archives import verify_archives

        cookie = secrets.token_hex(16)
        source.add_cookie(
            {"name": "action-test", "value": cookie, "expiry": int(time.time()) + 3600}
        )
        source.delete_session()
        target.delete_session()
        ui.goto("about:blank")
        d.call("/browsers/close-all", {})
        print(verify_archives(d, leader, cookie, markers=(session_id,)))


class ActionDevice(Device):
    """Start an unmodified install with disposable data and no relay certificate."""

    def __init__(self, work, browser, exe):
        self.work = self.startup_dir = Path(work)
        self.browser = browser
        self.password = secrets.token_urlsafe(24)
        self.executable = exe
        data = self.work / "data"
        data.mkdir(mode=0o700)
        self.environment = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("CPM_") and k not in ("PYTHONPATH", "PYTHONHOME")
        }
        self.environment.update(CPM_DB_PATH=str(data / "profiles.db"), MOZ_MARIONETTE="1")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("executable", nargs="?", type=Path)
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument(
        "--public", action="store_true", help="Scroll the Python documentation without clicking"
    )
    parser.add_argument(
        "--archives", action="store_true", help="Check stopped profile archives on loopback"
    )
    args = parser.parse_args()
    if args.archives and args.public:
        parser.error("Archive checks require disposable local data")
    with (
        tempfile.TemporaryDirectory() as work,
        ThreadingHTTPServer(("127.0.0.1", 0), Site) as site,
        sync_playwright() as pw,
    ):
        threading.Thread(target=site.serve_forever, daemon=True).start()
        root = Path(work).resolve()
        exe = args.executable
        if exe:
            exe = exe.resolve(strict=True)
        else:
            _, identity = desktop_package()
            print("Package", identity, flush=True)
            exe = install_copy(root / "installed", expected_package=identity)
        d = ActionDevice(root, pw.chromium.launch(), exe)
        try:
            d.start()
            d.call(
                "/access/users",
                {"username": "ci-admin", "password": d.password, "role": "administrator"},
            )
            d.login()
            url = (
                "https://docs.python.org/3/library/asyncio-task.html"
                if args.public
                else f"http://127.0.0.1:{site.server_port}/"
            )
            exercise(d, url, args.screenshot, args.archives)
        finally:
            site.shutdown()
            d.close()
            d.browser.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Playwright exceptions may embed the full UI including addresses.
        print(
            "Acceptance failed",
            type(exc).__name__,
            "line",
            next(
                (
                    frame.lineno
                    for frame in reversed(traceback.extract_tb(exc.__traceback__))
                    if frame.filename == __file__
                ),
                0,
            ),
        )
        raise SystemExit(1) from None
