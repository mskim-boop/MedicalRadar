"""Focused HTTP checks and optional Chromium mobile pairing/render tests."""
import argparse
import http.client
import ipaddress
import json
import ssl
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import mobile_preview as preview
from hub_api import serve


class MobileRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        server = preview.test_server(ipaddress.IPv4Interface("127.0.0.1/8"), 0, [], fixed=True)
        cls.base, cls.token = cls.enterClassContext(server)
        cls.port = urlsplit(cls.base).port

    def call(self, path, *, tls=True, token=None, method="GET"):
        conn = (http.client.HTTPSConnection("127.0.0.1", self.port, timeout=5,
                                            context=ssl._create_unverified_context())
                if tls else http.client.HTTPConnection("127.0.0.1", self.port, timeout=5))
        try:
            conn.request(method, path, headers={"Authorization": f"Bearer {token}"} if token else {})
            with conn.getresponse() as response:
                return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def test_assets_and_no_general_file_serving(self):
        for path, kind in (
            ("/m", "text/html"), ("/m/", "text/html"), ("/m/app.js", "text/javascript"),
            ("/m/app.css", "text/css"), ("/m/manifest.webmanifest", "application/manifest+json"),
            ("/m/icon.svg", "image/svg+xml"), ("/m/icon-192.png", "image/png"), ("/m/icon-512.png", "image/png"),
        ):
            with self.subTest(path=path):
                status, headers, body = self.call(path)
                self.assertEqual(status, 200)
                self.assertTrue(headers["Content-Type"].startswith(kind))
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
                self.assertTrue(body)
        for path in ("/m/hub.py", "/m/../hub.py", "/m/%2e%2e/hub.py", "/m/app.css/"):
            self.assertEqual(self.call(path)[0], 404)

    def test_untrusted_client_needs_tls_and_header(self):
        # Preview treats even 127.0.0.1 as an untrusted, non-local caller.
        self.assertEqual(self.call("/m/", tls=False)[0], 403)
        for path in ("/api/health", "/api/beds", "/api/live"):
            self.assertEqual(self.call(path, tls=False, token=self.token)[0], 403)
            self.assertEqual(self.call(path)[0], 401)
            self.assertEqual(self.call(path, token="bad")[0], 401)
            self.assertEqual(self.call(f"{path}?code={self.token}")[0], 401)
            self.assertEqual(self.call(path, token=self.token)[0], 200)
        _, _, data = self.call("/api/live", token=self.token)
        self.assertEqual(len(json.loads(data)), 3)
        self.assertEqual(self.call("/api/beds", token=self.token, method="POST")[0], 405)

    def test_fragment_only_url(self):
        code = "test+value?with=reserved#characters"
        parsed = urlsplit(preview.pairing_url(self.base, code))
        self.assertEqual(parsed.path, "/m/")
        self.assertEqual(parsed.query, "")
        self.assertEqual(parse_qs(parsed.fragment), {"code": [code]})

    def test_cidr_configuration_and_plain_api_compatibility(self):
        api = SimpleNamespace(get=lambda path, query: {"ok": path == "/api/health"})
        server = serve(api, 0, allow=["192.168.77.0/24"], trust_loopback=False)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        # A previously supported loopback API without a TLS configuration keeps its behavior.
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/m/")
        with conn.getresponse() as response:
            self.assertEqual(response.status, 403)
        conn.request("GET", "/api/health")
        with conn.getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(json.loads(response.read())["ok"])
        with self.assertRaises(ValueError):
            serve(None, 0, allow=["192.168.77.1/24"])

    def test_live_snapshot_advances(self):
        first = json.loads(self.call("/api/live", token=self.token)[2])[0]["ts"]
        for _ in range(12):
            current = json.loads(self.call("/api/live", token=self.token)[2])[0]["ts"]
            if current != first:
                break
            time.sleep(.2)
        self.assertGreater(current, first)


def browser_check(output, channel):
    """Use an installed Chromium browser. Insecure certs are bypassed only in the test context."""
    from playwright.sync_api import expect, sync_playwright

    output.mkdir(parents=True, exist_ok=True)
    interface = ipaddress.IPv4Interface("127.0.0.1/8")
    with preview.test_server(interface, 0, [], fixed=True) as (base, token), sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=channel, headless=True)
        for width, height in ((390, 844), (360, 800)):
            for theme in ("light", "dark"):
                context = browser.new_context(
                    viewport={"width": width, "height": height},
                    device_scale_factor=1, is_mobile=True, has_touch=True,
                    color_scheme=theme, ignore_https_errors=True,
                )
                page = context.new_page()
                errors, requests = [], []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("request", lambda request: requests.append(request))
                response = page.goto(preview.pairing_url(base, token), wait_until="load")
                assert response is not None and response.ok
                expect(page.locator(".bed")).to_have_count(3)
                expect(page.locator("#hub-state")).to_have_text("허브 연결됨")
                expect(page.locator("#alerts")).to_have_text("낙상 의심 1건")
                expect(page.locator(".bed").first.locator(".heart")).to_have_text("78")
                expect(page.locator(".bed").nth(1).locator(".heart")).to_have_text("측정 중")
                expect(page.locator(".bed").nth(2).locator(".presence")).to_have_text("부재")
                assert page.url == base
                assert page.evaluate("document.documentElement.scrollWidth") == width
                assert page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches") == (theme == "dark")
                assert not errors
                origin = urlsplit(base).netloc
                actual = set()
                for request in requests:
                    parsed = urlsplit(request.url)
                    assert parsed.netloc == origin and not parsed.query
                    assert request.method == "GET"
                    if parsed.path.startswith("/api/"):
                        assert request.header_value("authorization") == "Bearer " + token
                        assert not parsed.fragment
                        actual.add(parsed.path)
                assert actual == {"/api/beds", "/api/live"}
                page.screenshot(path=output / f"mobile-{width}x{height}-{theme}.png")
                if (width, theme) == (390, "light"):
                    page.reload(wait_until="load")
                    expect(page.locator("#hub-state")).to_have_text("허브 연결됨")
                    page.route("**/api/**", lambda route: route.abort())
                    expect(page.locator("#notice-title")).to_have_text("허브에 연결할 수 없습니다")
                    expect(page.locator(".bed").first.locator(".heart")).to_have_text("수신 없음")
                    expect(page.locator(".bed").first.locator(".fall")).to_have_text("마지막 수신 · 낙상 의심")
                    page.unroute("**/api/**")
                    expect(page.locator("#hub-state")).to_have_text("허브 연결됨")
                    expect(page.locator(".bed").first.locator(".heart")).to_have_text("78")
                    page.evaluate("localStorage.clear()")
                    page.reload(wait_until="load")
                    expect(page.locator("#notice-title")).to_have_text("접속 코드가 필요합니다")
                    expect(page.locator(".bed")).to_have_count(0)
                    page.goto(preview.pairing_url(base, token))  # same-document hash navigation
                    expect(page.locator("#hub-state")).to_have_text("허브 연결됨")
                    assert page.url == base
                    assert not errors
                context.close()
                print(f"Passed browser layout and pairing: {width}x{height} {theme}")
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--channel", default="msedge", help="installed Chromium channel, e.g. msedge or chrome")
    parser.add_argument("--out", type=Path, default=preview.DEFAULT_OUT)
    args = parser.parse_args()
    result = unittest.main(argv=[__file__], verbosity=2, exit=False).result
    if not result.wasSuccessful():
        raise SystemExit(1)
    if args.browser:
        browser_check(args.out, args.channel)
