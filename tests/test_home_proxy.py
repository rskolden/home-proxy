"""Tests for home_proxy.py. Run: python -m unittest -v"""
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ACCESS_KEY = "a" * 32
PUSH_KEY = "p" * 32


def load(**env):
    """Import home_proxy with these environment variables (it reads them at import)."""
    base = {
        "HA_URL": "http://127.0.0.1:9",
        "HA_WEBHOOK_ID": "test-webhook",
        "ACCESS_KEY": ACCESS_KEY,
        "PUSH_KEY": PUSH_KEY,
        "STATE_FILE": os.path.join(tempfile.mkdtemp(), "state.json"),
        "LANGUAGE": "en",
        "TZ": "Europe/Stockholm",
    }
    base.update(env)
    for key, value in base.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    if "home_proxy" in sys.modules:
        return importlib.reload(sys.modules["home_proxy"])
    return importlib.import_module("home_proxy")


class FakeHA(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        FakeHA.calls.append((self.path, json.loads(body)))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def request(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8")


class Formatting(unittest.TestCase):
    NOW = 1766570400  # 2025-12-24 10:00 UTC = 11:00 in Stockholm

    def test_english(self):
        pp = load(LANGUAGE="en")
        self.assertEqual(pp.format_changed(self.NOW - 3600, self.NOW), "today 10:00")
        self.assertEqual(pp.format_changed(self.NOW - 86400, self.NOW), "yesterday 11:00")
        self.assertEqual(pp.format_changed(self.NOW - 3 * 86400, self.NOW), "Sun 21 Dec 11:00")
        self.assertEqual(pp.format_ago(self.NOW - 30, self.NOW), "just now")
        self.assertEqual(pp.format_ago(self.NOW - 86400, self.NOW), "1 day ago")
        self.assertEqual(pp.format_ago(self.NOW - 3 * 86400, self.NOW), "3 days ago")
        self.assertEqual(pp.TITLE, "Home")

    def test_swedish(self):
        pp = load(LANGUAGE="sv")
        self.assertEqual(pp.format_changed(self.NOW - 3600, self.NOW), "idag 10:00")
        self.assertEqual(pp.format_changed(self.NOW - 3 * 86400, self.NOW), "sön 21 dec 11:00")
        self.assertEqual(pp.format_ago(self.NOW - 7200, self.NOW), "2 h sedan")
        self.assertEqual(pp.format_ago(self.NOW - 2 * 86400, self.NOW), "2 dagar sedan")
        self.assertEqual(pp.TITLE, "Hem")

    def test_summer_time(self):
        pp = load(TZ="Europe/Stockholm")
        july = 1752400800  # 2025-07-13 10:00 UTC = 12:00 CEST
        self.assertEqual(pp.to_local(july).strftime("%H:%M"), "12:00")

    def test_title_and_locale_style_language(self):
        pp = load(LANGUAGE="sv_SE.UTF-8", PAGE_TITLE="Bilen")
        self.assertEqual((pp.LANGUAGE, pp.TITLE), ("sv", "Bilen"))

    def test_bad_settings_stop_it(self):
        with self.assertRaises(SystemExit):
            load(LANGUAGE="xx")
        with self.assertRaises(SystemExit):
            load(TZ="Nowhere/Nothing")
        with self.assertRaises(SystemExit):
            load(ACCESS_KEY="short")
        with self.assertRaises(SystemExit):
            load(HA_URL=None)


class Servers(unittest.TestCase):
    def setUp(self):
        FakeHA.calls = []
        self.ha = ThreadingHTTPServer(("127.0.0.1", 0), FakeHA)
        ha_url = serve(self.ha)
        self.pp = load(HA_URL=ha_url)
        self.public = self.pp.make_server("127.0.0.1:0", self.pp.Public)
        self.push = self.pp.make_server("127.0.0.1:0", self.pp.Push)
        self.page = serve(self.public) + f"/{ACCESS_KEY}/"
        self.push_url = serve(self.push) + "/push"

    def tearDown(self):
        for s in (self.public, self.push, self.ha):
            s.shutdown()
            s.server_close()

    def do_push(self, state, options, key=PUSH_KEY):
        body = json.dumps({"state": state, "options": options}).encode()
        return request(self.push_url, body, {"X-Push-Key": key, "Content-Type": "application/json"}, "POST")

    def test_wrong_key_is_404_and_push_needs_its_key(self):
        base = self.page.rsplit("/", 2)[0]
        self.assertEqual(request(base + "/wrong-key/")[0], 404)
        self.assertEqual(request(base + "/")[0], 404)
        self.assertEqual(self.do_push("A", ["A"], key="x" * 32)[0], 403)

    def test_push_then_page_then_set(self):
        self.assertEqual(self.do_push("Home", ["Home", "Work <b>"])[0], 204)
        code, page = request(self.page)
        self.assertEqual(code, 200)
        self.assertIn('<html lang="en">', page)
        self.assertIn("Work &lt;b&gt;", page)  # options are escaped
        self.assertNotIn("Work <b>", page)

        code, _ = request(self.page + "set", b"option=Work+%3Cb%3E", {"Content-Type": "application/x-www-form-urlencoded"}, "POST")
        self.assertEqual(code, 303)
        self.assertEqual(FakeHA.calls, [("/api/webhook/test-webhook", {"option": "Work <b>"})])

        code, body = request(self.page + "state")
        state = json.loads(body)
        self.assertEqual((state["state"], state["previous"]), ("Work <b>", "Home"))
        self.assertIsInstance(state["changed"], int)
        with open(self.pp.STATE_FILE, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["state"], "Work <b>")

    def push_coffee(self, coffee):
        body = json.dumps({"state": "Home", "options": ["Home"], "coffee": coffee}).encode()
        return request(self.push_url, body, {"X-Push-Key": PUSH_KEY}, "POST")

    def press(self, value):
        return request(self.page + "coffee", f"coffee={value}".encode(), {"Content-Type": "application/x-www-form-urlencoded"}, "POST")

    def test_no_coffee_section_without_coffee(self):
        self.do_push("Home", ["Home"])
        self.assertNotIn("Coffee", request(self.page)[1])
        self.assertEqual(self.press("on")[0], 400)
        self.assertEqual(FakeHA.calls, [])

    def test_coffee_page(self):
        self.push_coffee({"on": False, "until": None})
        page = request(self.page)[1]
        self.assertIn("Turn on", page)
        self.assertIn('content="60;url=./"', page)
        self.push_coffee({"on": True, "until": time.time() + 22.5 * 60})
        page = request(self.page)[1]
        self.assertIn("23 min left", page)
        self.assertIn("Turn off", page)
        self.push_coffee({"on": None, "until": None})
        page = request(self.page)[1]
        self.assertIn("State unknown", page)
        self.assertIn("Turn on", page)
        self.assertIn("Turn off", page)

    def test_coffee_button_waits_for_home_assistant(self):
        self.push_coffee({"on": False, "until": None})
        timer = threading.Timer(0.3, self.push_coffee, [{"on": True, "until": time.time() + 1800}])
        timer.start()
        self.assertEqual(self.press("on")[0], 303)
        timer.join()
        self.assertEqual(FakeHA.calls, [("/api/webhook/test-webhook", {"coffee": "on"})])
        self.assertIn("30 min left", request(self.page)[1])

    def test_coffee_not_confirmed(self):
        self.pp.COFFEE_WAIT = 0.1
        self.push_coffee({"on": False, "until": None})
        code, page = self.press("on")
        self.assertEqual(code, 202)
        self.assertIn("answered yet", page)
        self.assertIn("Turn on", page)

    def test_bad_coffee_value_is_refused(self):
        self.push_coffee({"on": False, "until": None})
        self.assertEqual(self.press("toggle")[0], 400)
        self.assertEqual(FakeHA.calls, [])

    def test_unknown_option_is_refused(self):
        self.do_push("Home", ["Home"])
        code, body = request(self.page + "set", b'{"option": "Moon"}', {"Content-Type": "application/json"}, "POST")
        self.assertEqual((code, json.loads(body)["ok"]), (400, False))
        self.assertEqual(FakeHA.calls, [])

    def test_too_large_request(self):
        code, _ = request(self.page + "set", b"option=" + b"x" * 9000, {"Content-Type": "application/x-www-form-urlencoded"}, "POST")
        self.assertEqual(code, 413)

    def test_security_headers(self):
        req = urllib.request.Request(self.page)
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
            self.assertIn("default-src 'none'", resp.headers["Content-Security-Policy"])
            self.assertEqual(resp.headers["X-Frame-Options"], "DENY")


if __name__ == "__main__":
    unittest.main()
