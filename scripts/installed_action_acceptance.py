"""Exercise a disposable installed desktop and two real Camoufox profiles on loopback."""

import argparse
import hashlib
import os
import secrets
import socket
import tempfile
import threading
import time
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
        <button style="height:80px;width:160px" onclick="document.body.dataset.count++">Click</button>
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
            "browser_settings": {"geolocation": {"lat": 50.0, "lon": 10.0}},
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


def exercise(d, url, screenshot):
    leader, lp = profile(d, "Leader")
    follower, fp = profile(d, "Follower")
    d.call(f"/profiles/{follower}/launch", {"headless": False})
    target = connect(d, fp, url)
    ui = d.page
    ui.set_default_timeout(20000)
    ui.goto(d.origin)

    def button(name):
        return ui.get_by_role("button", name=name, exact=True)

    button("Synchronize actions").click(timeout=15000)
    ui.get_by_label("Leader", exact=True).select_option(leader)
    ui.locator(f'input[value="{follower}"]').check()
    with ui.expect_response(lambda r: r.url.endswith("/action-sync/prepare")) as req:
        button("Prepare").click()
    assert req.value.ok, req.value.status
    source = connect(d, lp, url)
    panel = ui.get_by_role("region", name="Review synchronized actions")
    status = panel.get_by_role("status")
    expect(status).to_have_text("Paused", timeout=30000)
    local = url.startswith("http://127.0.0.1:")
    expect(panel.get_by_role("button", name="Start")).to_be_disabled()
    if local:
        source.find_element("css selector", "button").click()
        assert clicks(source) == "1" and clicks(target) == "0"
    panel.get_by_role("checkbox").check()
    panel.get_by_role("button", name="Start").click()
    expect(status).to_have_text("Running", timeout=35000)
    print("Running", flush=True)
    time.sleep(3)
    for m in (source, target):
        print(
            m.execute_script(
                "return [document.scrollingElement.scrollHeight,document.elementFromPoint(400,380).localName,document.visibilityState]"
            )
        )
    if local:
        assert clicks(target) == "0"
        source.find_element("css selector", "button").click()
        wait_for(lambda: clicks(target) == "1", 8)
        source.find_element("css selector", "input").click()
        time.sleep(0.5)
        assert not target.execute_script("return document.activeElement.matches('input')")
    for dy in (96, -96, 96):
        before = position(source)
        for _ in range(24):
            wheel(source, dy)
            time.sleep(0.055)
        time.sleep(1)
        goal = position(source)
        print("Positions", goal, position(target), status.inner_text(), flush=True)
        assert (goal - before) * dy > 0
        wait_for(lambda goal=goal: abs(position(target) - goal) <= 0.5, 8)
        expect(status).to_have_text("Running")
    if screenshot:
        ui.screenshot(path=screenshot)
    panel.get_by_role("button", name="Stop").click()
    expect(status).to_have_text("Stopped", timeout=15000)
    wheel(source, 180)
    time.sleep(1)
    assert position(source) > goal and abs(position(target) - goal) <= 0.5
    print("Stop isolated", flush=True)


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
    args = parser.parse_args()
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
            exercise(d, url, args.screenshot)
        finally:
            site.shutdown()
            d.close()
            d.browser.close()


if __name__ == "__main__":
    main()
