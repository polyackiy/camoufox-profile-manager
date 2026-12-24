"""Exercise both checkout exceptions against loopback-only browser traffic."""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from camoufox_pm.core.browser_session import BrowserSessionManager
from camoufox_pm.core.models import Profile

_CHECKOUT = "checkout.example.com"
_SIBLING = "shop.example.com"
_OTHER = "other.example.org"


class _CheckoutProxy(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.hostname in {_CHECKOUT, _SIBLING, _OTHER} and url.path == "/checkout":
            body = b'<iframe src="http://frame.example.net/"></iframe>'
        elif url.hostname == "frame.example.net" and url.path == "/":
            body = b"""<script>
                async function fetchAllowed(url) {
                  try { await fetch(url, {mode: 'no-cors', cache: 'no-store'}); return true; }
                  catch { return false; }
                }

                async function probe() {
                  // EasyPrivacy blocks /collect?appName even on this synthetic
                  // origin. Firefox has no native block for this fixture URL.
                  // Wait for uBlock's lists before testing the Stripe rule.
                  while (await fetchAllowed('/collect?appName=cpm-readiness')) {
                    await new Promise(resolve => setTimeout(resolve, 200));
                  }
                  document.title = JSON.stringify(await Promise.all(endpoints.map(fetchAllowed)));
                }

                const endpoints = ['http://r.stripe.com/b', 'http://r.stripe.com/other',
                                   'http://tracker.example.net/inner.html'];
                probe();
            </script>"""
        elif url.hostname == "frame.example.net" and url.path == "/collect":
            body = b"uBlock readiness probe"
        elif url.hostname in {"r.stripe.com", "tracker.example.net"}:
            body = b"OK"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_CONNECT(self):
        self.send_error(403)

    def log_message(self, *_):
        pass


@contextmanager
def _checkout_proxy():
    with ThreadingHTTPServer(("127.0.0.1", 0), _CheckoutProxy) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.browser
async def test_stripe_checkout_stays_scoped_and_can_be_removed(tmp_path):
    profile = Profile(name="Checkout", storage_path=str(tmp_path / "checkout"))
    manager = BrowserSessionManager()

    async def probe(proxy, domain):
        options = profile.to_camoufox_launch_options(use_default_browser=False)
        options.update(
            geoip=False, headless=True, proxy={"server": proxy}, stripe_checkout_domain=domain
        )
        options["firefox_user_prefs"].update(
            {
                "network.stricttransportsecurity.preloadlist": False,
                "dom.security.https_first": False,
                "privacy.trackingprotection.fingerprinting.enabled": True,
                "urlclassifier.features.fingerprinting.blacklistHosts": "tracker.example.net",
            }
        )
        session = await manager.launch(profile.id, options)
        try:
            page = await session.context.new_page()
            results = []
            for site in (_CHECKOUT, _SIBLING, _OTHER):
                await page.goto(f"http://{site}/checkout", timeout=10000)
                frame = page.frames[1]
                await frame.wait_for_function("document.title.startsWith('[')", timeout=30000)
                results.append(json.loads(await frame.title()))
            return results
        finally:
            await manager.close(profile.id)

    with _checkout_proxy() as proxy:
        blocked = [False, False, False]
        assert await probe(proxy, None) == [blocked, blocked, blocked]
        assert await probe(proxy, _CHECKOUT) == [[True, False, True], blocked, blocked]
        assert await probe(proxy, None) == [blocked, blocked, blocked]
