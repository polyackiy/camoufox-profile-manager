"""Profile list acceptance against a local API and the built static UI."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
API_KEY = "local-profile-list-test-key"
EVENT_PATH = "/api/v1/profiles/events"


class ProfileLiveUpdatesUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.data.cleanup)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.close()
        cls.origin = f"http://127.0.0.1:{port}"
        cls.server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "camoufox_pm.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--timeout-graceful-shutdown",
                "2",
            ],
            cwd=ROOT,
            env={
                **os.environ,
                "CPM_DB_PATH": str(Path(cls.data.name).resolve() / "profiles.db"),
                "CPM_API_KEY": API_KEY,
                "CPM_WEBUI_DIR": str(ROOT / "web/out"),
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        cls.addClassCleanup(cls.stop_server)
        cls.api = httpx.Client(
            base_url=cls.origin + "/api/v1", headers={"X-API-Key": API_KEY}, timeout=5
        )
        cls.addClassCleanup(cls.api.close)
        for _ in range(100):
            try:
                if httpx.get(cls.origin + "/health", timeout=1).is_success:
                    break
            except httpx.TransportError:
                time.sleep(0.1)
        else:
            raise RuntimeError("The test API did not start")

        playwright = cls.enterClassContext(sync_playwright())
        cls.browser = playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    @classmethod
    def stop_server(cls):
        cls.server.terminate()
        try:
            cls.server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.server.kill()
            cls.server.wait(timeout=5)

    def json(self, method, path, **kwargs):
        response = self.api.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    def test_two_tabs_reconnect_and_preserve_draft(self):
        profile = self.json(
            "POST", "/profiles", json={"name": "Original", "generate_fingerprint": False}
        )
        path = f"/profiles/{profile['id']}"
        context = self.browser.new_context()
        self.addCleanup(context.close)
        context.add_init_script(f"localStorage.setItem('camoufox-pm.api-key', '{API_KEY}')")
        context.add_init_script("""
            const fetch = window.fetch.bind(window)
            window.fetch = (url, options) => {
              if (typeof url !== "string" || !url.endsWith("/profiles/events")) return fetch(url, options)
              const connection = new AbortController()
              window.disconnectProfileStream = () => connection.abort()
              return fetch(url, {
                ...options,
                signal: AbortSignal.any([options.signal, connection.signal]),
              })
            }
        """)
        first, second = context.new_page(), context.new_page()
        for tab in (first, second):
            with tab.expect_response(lambda response: EVENT_PATH in response.url and response.ok):
                tab.goto(self.origin)
            expect(tab.get_by_role("cell", name="Original", exact=True)).to_be_visible()

        search = first.get_by_role("textbox", name="Search profiles")
        first.keyboard.press("Control+k")
        expect(search).to_be_focused()
        search.fill("Orig")
        first.keyboard.press("Meta+k")
        first.keyboard.type("Original")
        expect(search).to_have_value("Original")
        search.fill("")
        first.get_by_role("checkbox", name="Select Original").check()
        first.get_by_role("button", name="Actions for Original").click()
        first.get_by_role("menuitem", name="Edit", exact=True).click()
        name = first.get_by_label("Name", exact=True)
        name.fill("Local draft")
        first.keyboard.press("Control+k")
        expect(name).to_be_focused()
        expect(name).to_have_value("Local draft")

        second.get_by_role("button", name="Actions for Original").click()
        second.get_by_role("menuitem", name="Edit", exact=True).click()
        second.get_by_label("Name", exact=True).fill("External edit")
        second.get_by_role("button", name="Save changes").click()
        expect(
            first.get_by_role("alert").filter(has_text="Someone else changed this profile")
        ).to_be_visible()
        expect(name).to_have_value("Local draft")
        expect(name).to_be_focused()
        expect(first.get_by_role("checkbox", name="Select External edit")).to_be_checked()

        with first.expect_response(
            lambda response: response.request.method == "PUT" and response.status == 409
        ):
            first.get_by_role("button", name="Save changes").click()
        expect(name).to_have_value("Local draft")
        name.focus()

        # Force the browser's current stream to disconnect, edit during the
        # outage and rely on the first frame of the new connection to catch up.
        context.set_offline(True)
        first.evaluate("window.disconnectProfileStream()")
        self.json("PUT", path, json={"name": "While disconnected", "status": "inactive"})
        with first.expect_response(
            lambda response: EVENT_PATH in response.url and response.ok, timeout=25000
        ):
            context.set_offline(False)
        expect(first.get_by_role("checkbox", name="Select While disconnected")).to_be_checked()
        expect(name).to_have_value("Local draft")
        expect(name).to_be_focused()

        self.api.delete(path).raise_for_status()
        expect(
            first.get_by_text("This profile is no longer available for editing.", exact=False)
        ).to_be_visible()
        expect(name).to_have_value("Local draft")
        expect(first.get_by_role("button", name="Save changes")).to_be_disabled()

    def test_browser_exit_ip_marks_the_previous_proxy(self):
        profile = self.json(
            "POST",
            "/profiles",
            json={
                "name": "Launch IP",
                "generate_fingerprint": False,
                "proxy_config": {"type": "http", "server": "first.example:8080"},
            },
        )
        context = self.browser.new_context()
        self.addCleanup(context.close)
        context.add_init_script(f"localStorage.setItem('camoufox-pm.api-key', '{API_KEY}')")
        tab = context.new_page()
        with tab.expect_response(lambda response: EVENT_PATH in response.url and response.ok):
            tab.goto(self.origin)
        row = tab.get_by_role("row").filter(
            has=tab.get_by_role("cell", name="Launch IP", exact=True)
        )
        expect(tab.get_by_role("columnheader", name="Last successful launch IP")).to_be_visible()
        expect(row).to_be_visible()

        def measured(ip, measured_at):
            # Persist a synthetic result at the same boundary as a successful launch.
            with closing(sqlite3.connect(Path(self.data.name) / "profiles.db")) as db, db:
                db.execute(
                    "UPDATE profiles SET last_browser_exit = json_set(?, '$.proxy_revision', proxy_revision) WHERE id = ?",
                    (json.dumps({"ip": ip, "measured_at": measured_at}), profile["id"]),
                )

        measured("198.51.100.40", "2026-01-02T03:04:05Z")
        expect(row.get_by_text("198.51.100.40", exact=True)).to_be_visible()
        expect(row.locator("time")).to_have_attribute("datetime", "2026-01-02T03:04:05Z")

        self.json(
            "PUT",
            f"/profiles/{profile['id']}",
            json={"proxy_config": {"type": "http", "server": "second.example:8080"}},
        )
        expect(row.get_by_text("Proxy changed since this launch")).to_be_visible()
        expect(row.get_by_text("198.51.100.40", exact=True)).to_be_visible()

        measured("198.51.100.41", "2026-01-02T03:05:06Z")
        expect(row.get_by_text("198.51.100.41", exact=True)).to_be_visible()
        expect(row.get_by_text("Proxy changed since this launch")).to_have_count(0)

    def test_active_subscription_loses_a_grant_and_session(self):
        profile = self.json(
            "POST", "/profiles", json={"name": "Granted", "generate_fingerprint": False}
        )
        hidden = self.json(
            "POST", "/profiles", json={"name": "Hidden", "generate_fingerprint": False}
        )
        for username, role in (("admin", "administrator"), ("viewer", "viewer")):
            self.json(
                "POST",
                "/access/users",
                json={
                    "username": username,
                    "password": "test-password",
                    "role": role,
                },
            )
        grant = f"/access/users/viewer/profiles/{profile['id']}"
        self.json("PUT", grant, json={"can_export": False})
        context = self.browser.new_context()
        self.addCleanup(context.close)
        login = context.request.post(
            self.origin + "/api/v1/auth/login",
            data={
                "username": "viewer",
                "password": "test-password",
            },
        )
        self.assertTrue(login.ok, login.text())
        tab = context.new_page()
        with tab.expect_response(lambda response: EVENT_PATH in response.url and response.ok):
            tab.goto(self.origin)
        expect(tab.get_by_role("cell", name="Granted", exact=True)).to_be_visible()
        expect(tab.get_by_role("cell", name="Hidden", exact=True)).to_have_count(0)

        cookie = next(cookie for cookie in context.cookies() if cookie["name"] == "cpm_session")
        with httpx.stream(
            "GET", self.origin + EVENT_PATH, headers={"Cookie": f"cpm_session={cookie['value']}"}
        ) as stream:
            assert stream.status_code == 200
            lines = stream.iter_lines()
            assert [next(lines) for _ in range(3)] == ["event: invalidate", "data: viewer", ""]
            self.json("PUT", f"/profiles/{hidden['id']}", json={"notes": "private edit"})
            assert next(lines) == ": keep-alive"

        self.api.delete(grant).raise_for_status()
        expect(tab.get_by_role("cell", name="Granted", exact=True)).to_have_count(0)
        expect(
            tab.get_by_text("Ask an administrator to grant you access to profiles.")
        ).to_be_visible()
        self.json("PUT", grant, json={"can_export": False})
        expect(tab.get_by_role("cell", name="Granted", exact=True)).to_be_visible()

        self.json("PATCH", "/access/users/viewer", json={"password": "new-password"})
        expect(tab.get_by_role("heading", name="Sign in")).to_be_visible()


if __name__ == "__main__":
    unittest.main()
