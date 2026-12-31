#!/usr/bin/env python3
"""Public mini page for the car's parking place (a Home Assistant input_select) and the coffee maker (a switch with a timer).

Two listeners:
  PUBLIC_BIND (default 127.0.0.1:8099) - the only thing your tunnel/reverse proxy
      should point at. Everything lives under /<ACCESS_KEY>/; any other path is 404.
        GET  /<key>/        HTML page with one button per location
        GET  /<key>/state   {"state": "...", "options": [...], "previous": ..., "changed": ..., "coffee": ...}
        POST /<key>/set     form field or JSON "option" -> Home Assistant webhook
        POST /<key>/coffee  form field or JSON "coffee" ("on" or "off") -> Home Assistant webhook
  PUSH_BIND (default 0.0.0.0:8098) - LAN only. Home Assistant pushes the current
      state here (POST /push with header X-Push-Key), so this service never holds
      a Home Assistant token.

The proxy remembers when the value last changed (unix time, "changed") and what it
was before ("previous"), and shows both on the page.

The coffee maker is optional: it shows only if the pushes have "coffee". Home Assistant
sends when the timer ends, so the time left is worked out here without asking it. The
page reloads itself every minute.

Standard library only. Configuration comes from environment variables, see README.md.
"""
import datetime
import html
import json
import math
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def env(name, default=None):
    value = os.environ.get(name, default)
    if value is None or value == "":
        sys.exit(f"home-proxy: missing environment variable {name}")
    return value


HA_URL = env("HA_URL").rstrip("/")  # e.g. http://192.168.1.10:8123
HA_WEBHOOK_ID = env("HA_WEBHOOK_ID")
ACCESS_KEY = env("ACCESS_KEY")
PUSH_KEY = env("PUSH_KEY")
PUBLIC_BIND = env("PUBLIC_BIND", "127.0.0.1:8099")
PUSH_BIND = env("PUSH_BIND", "0.0.0.0:8098")
STATE_FILE = env("STATE_FILE", "/var/lib/home-proxy/state.json")
LANGUAGE = os.environ.get("LANGUAGE", "en").split(":")[0].split("_")[0].lower()

TEXTS = {
    "en": {
        "title": "Home",
        "parking": "Parking",
        "coffee": "Coffee",
        "on": "On",
        "off": "Off",
        "turn_on": "Turn on",
        "turn_off": "Turn off",
        "minutes_left": "{} min left",
        "off_at": "off at {}",
        "coffee_unknown": "State unknown",
        "no_answer": "The coffee maker hasn't answered yet.",
        "changed": "Changed",
        "previous": "Previous",
        "unknown": "Unknown",
        "waiting": "Waiting for Home Assistant…",
        "bad_option": "Unknown option.",
        "ha_down": "Couldn't reach Home Assistant.",
        "today": "today",
        "yesterday": "yesterday",
        "just_now": "just now",
        "minutes_ago": "{} min ago",
        "hours_ago": "{} h ago",
        "day_ago": "{} day ago",
        "days_ago": "{} days ago",
        "weekdays": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "months": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    },
    "sv": {
        "title": "Hem",
        "parking": "Parkering",
        "coffee": "Kaffe",
        "on": "På",
        "off": "Av",
        "turn_on": "Sätt på",
        "turn_off": "Stäng av",
        "minutes_left": "{} min kvar",
        "off_at": "stängs av {}",
        "coffee_unknown": "Okänt läge",
        "no_answer": "Kaffebryggaren har inte svarat än.",
        "changed": "Ändrad",
        "previous": "Förra",
        "unknown": "Okänd",
        "waiting": "Väntar på Home Assistant…",
        "bad_option": "Okänt val.",
        "ha_down": "Kunde inte nå Home Assistant.",
        "today": "idag",
        "yesterday": "igår",
        "just_now": "nyss",
        "minutes_ago": "{} min sedan",
        "hours_ago": "{} h sedan",
        "day_ago": "{} dag sedan",
        "days_ago": "{} dagar sedan",
        "weekdays": ["mån", "tis", "ons", "tors", "fre", "lör", "sön"],
        "months": ["jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec"],
    },
}
if LANGUAGE not in TEXTS:
    sys.exit(f"home-proxy: LANGUAGE must be one of {', '.join(sorted(TEXTS))}, not {LANGUAGE}")
T = TEXTS[LANGUAGE]
TITLE = os.environ.get("PAGE_TITLE") or T["title"]
try:
    ZONE = ZoneInfo(os.environ.get("TZ") or "UTC")
except (ZoneInfoNotFoundError, ValueError):
    sys.exit(f"home-proxy: unknown time zone TZ={os.environ.get('TZ')}")

for _name, _value in (("ACCESS_KEY", ACCESS_KEY), ("PUSH_KEY", PUSH_KEY)):
    if len(_value) < 24:
        sys.exit(f"home-proxy: {_name} must be at least 24 characters")

MAX_BODY = 8192
REFRESH = 60  # seconds between the page's own reloads
COFFEE_WAIT = 3  # seconds to wait for Home Assistant to confirm a coffee button

# --------------------------------------------------------------------- state --

_lock = threading.Condition()  # notified on every push


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _clean_coffee(coffee):
    """{"on": True/False/None (unknown), "until": unix time or None}, or None without a coffee maker."""
    if not isinstance(coffee, dict):
        return None
    on, until = coffee.get("on"), coffee.get("until")
    return {
        "on": on if isinstance(on, bool) else None,
        "until": until if on is True and _number(until) and 0 < until < 2**32 else None,
    }


def _clean(data):
    changed = data.get("changed")
    previous = data.get("previous")
    return {
        "state": data.get("state"),
        "options": list(data.get("options") or []),
        "previous": previous if isinstance(previous, str) else None,
        "changed": changed if isinstance(changed, (int, float)) else None,
        "coffee": _clean_coffee(data.get("coffee")),
    }


def _load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return _clean(data)
    except (OSError, ValueError):
        pass
    return _clean({})


_state = _load_state()


def get_state():
    with _lock:
        return dict(_state, options=list(_state["options"]))


_KEEP = object()


def set_state(state, options=None, coffee=_KEEP):
    global _state
    with _lock:
        new = dict(_state, state=state)
        if coffee is not _KEEP:
            new["coffee"] = _clean_coffee(coffee)
        if options is not None:
            new["options"] = list(options)
        if state != _state["state"]:
            new["previous"] = _state["state"]
            new["changed"] = int(time.time())
        _state = new
        _lock.notify_all()
        directory = os.path.dirname(STATE_FILE)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)


def wait_for_coffee(on):
    """Wait for a push that says the coffee maker is `on` (with its timer running), or not."""

    def confirmed():
        coffee = _state["coffee"]
        return coffee and coffee["on"] is on and (not on or coffee["until"] is not None)

    with _lock:
        _lock.wait_for(confirmed, COFFEE_WAIT)
        return bool(_state["coffee"]) and _state["coffee"]["on"] is on


# ---------------------------------------------------------------------- time --
# Local time in TZ (the image has the time zone data).


def to_local(ts):
    return datetime.datetime.fromtimestamp(ts, ZONE)


def format_changed(ts, now=None):
    """'today 14:32', 'yesterday 09:10', 'Tue 17 Dec 08:00', '3 Jan 2025 08:00' (or in Swedish)."""
    when = to_local(ts)
    today = to_local(now if now is not None else time.time()).date()
    clock = when.strftime("%H:%M")
    days = (today - when.date()).days
    if days == 0:
        return f"{T['today']} {clock}"
    if days == 1:
        return f"{T['yesterday']} {clock}"
    date = f"{when.day} {T['months'][when.month - 1]}"
    if 1 < days < 7:
        return f"{T['weekdays'][when.weekday()]} {date} {clock}"
    if when.year != today.year:
        date += f" {when.year}"
    return f"{date} {clock}"


def format_ago(ts, now=None):
    seconds = max(0, int((now if now is not None else time.time()) - ts))
    if seconds < 60:
        return T["just_now"]
    if seconds < 3600:
        return T["minutes_ago"].format(seconds // 60)
    if seconds < 86400:
        return T["hours_ago"].format(seconds // 3600)
    days = seconds // 86400
    return (T["day_ago"] if days == 1 else T["days_ago"]).format(days)


# ------------------------------------------------------------ home assistant --


def ha_call(payload):
    """Send {"option": ...} or {"coffee": "on"/"off"} to Home Assistant's local-only webhook."""
    req = urllib.request.Request(
        f"{HA_URL}/api/webhook/{HA_WEBHOOK_ID}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError) as exc:
        sys.stderr.write(f"home-proxy: webhook call failed: {exc}\n")
        return False


# ---------------------------------------------------------------------- html --
# Fits one screen without scrolling on a phone (iPhone 15, Galaxy S26) with about 11 options:
# low buttons in two columns. The reload is a meta refresh, so no script is needed; it goes to
# "./" because an error page is shown at /<key>/set or /<key>/coffee.

PAGE = """<!DOCTYPE html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex">
<meta http-equiv="refresh" content="{refresh};url=./">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<title>{title}</title>
<style>
  :root {{ color-scheme: light dark; --accent: #1e88e5; }}
  * {{ box-sizing: border-box; }}
  body {{ font: 16px/1.25 system-ui, -apple-system, sans-serif; margin: 0 auto; max-width: 480px;
         padding: max(12px, env(safe-area-inset-top)) max(12px, env(safe-area-inset-right))
                  max(12px, env(safe-area-inset-bottom)) max(12px, env(safe-area-inset-left)); }}
  section + section {{ margin-top: 20px; padding-top: 16px; border-top: 1px solid rgba(127, 127, 127, .3); }}
  h2 {{ font-size: .85rem; font-weight: 600; margin: 0; opacity: .6;
        text-transform: uppercase; letter-spacing: .04em; }}
  .current {{ font-size: 1.4rem; font-weight: 700; margin: 2px 0 4px; }}
  .meta {{ margin: 0; font-size: .9rem; opacity: .75; }}
  .meta b {{ font-weight: 600; }}
  .msg {{ padding: 8px 10px; border-radius: 8px; margin: 0 0 10px;
          background: rgba(229, 57, 53, .15); }}
  form {{ display: grid; grid-template-columns: 1fr 1fr; gap: 6px; margin-top: 10px; }}
  button {{ font: inherit; font-size: .9rem; padding: 4px 8px; border-radius: 8px; min-height: 40px;
            border: 1px solid rgba(127, 127, 127, .35); background: transparent; color: inherit;
            overflow-wrap: anywhere; }}
  button:last-child:nth-child(odd) {{ grid-column: span 2; }}
  button.cur {{ background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }}
</style>
</head>
<body>
{msg}
<section>
<h2>{parking}</h2>
<p class="current">{current}</p>
{meta}
<form method="post" action="{action}">
{buttons}
</form>
</section>
{coffee}
</body>
</html>
"""


def render_meta(st):
    parts = []
    if st["changed"] is not None:
        parts.append(
            "{} <b>{}</b> ({})".format(
                html.escape(T["changed"]),
                html.escape(format_changed(st["changed"])),
                html.escape(format_ago(st["changed"])),
            )
        )
    if st["previous"]:
        parts.append("{}: <b>{}</b>".format(html.escape(T["previous"]), html.escape(st["previous"])))
    return '<p class="meta">{}</p>'.format("<br>".join(parts)) if parts else ""


def format_left(until, now=None):
    """'23 min left (off at 14:32)', or '' if the timer should have ended long ago."""
    seconds = until - (now if now is not None else time.time())
    if seconds < -120:
        return ""
    minutes = max(1, math.ceil(seconds / 60))
    return "{} ({})".format(T["minutes_left"].format(minutes), T["off_at"].format(to_local(until).strftime("%H:%M")))


def render_coffee(coffee):
    if coffee is None:
        return ""
    on = coffee["on"]
    status = T["coffee_unknown"] if on is None else T["on"] if on else T["off"]
    left = format_left(coffee["until"]) if coffee["until"] is not None else ""
    # Unknown is normal after Home Assistant restarts, until the switch reports: offer both.
    choices = ["on", "off"] if on is None else ["off"] if on else ["on"]
    form = '<form method="post" action="{}">{}</form>'.format(
        html.escape(f"/{ACCESS_KEY}/coffee", quote=True),
        "".join(
            '<button name="coffee" value="{}"{}>{}</button>'.format(c, ' class="cur"' if on else "", html.escape(T["turn_" + c]))
            for c in choices
        ),
    )
    return '<section>\n<h2>{}</h2>\n<p class="current">{}</p>\n{}\n{}\n</section>'.format(
        html.escape(T["coffee"]),
        html.escape(status),
        f'<p class="meta">{html.escape(left)}</p>' if left else "",
        form,
    )


def render_page(st, msg=""):
    cur = st["state"]
    buttons = "\n".join(
        '<button name="option" value="{v}"{cls}>{t}</button>'.format(
            v=html.escape(o, quote=True),
            cls=' class="cur"' if o == cur else "",
            t=html.escape(o),
        )
        for o in st["options"]
    )
    if not st["options"]:
        buttons = "<p>{}</p>".format(html.escape(T["waiting"]))
    return PAGE.format(
        lang=LANGUAGE,
        title=html.escape(TITLE),
        refresh=REFRESH,
        parking=html.escape(T["parking"]),
        coffee=render_coffee(st["coffee"]),
        current=html.escape(cur) if cur else html.escape(T["unknown"]),
        meta=render_meta(st),
        msg=f'<p class="msg">{html.escape(msg)}</p>' if msg else "",
        action=html.escape(f"/{ACCESS_KEY}/set", quote=True),
        buttons=buttons,
    ).encode("utf-8")


# ------------------------------------------------------------------ handlers --


class Base(BaseHTTPRequestHandler):
    server_version = "home"
    sys_version = ""

    def log_request(self, code="-", size="-"):
        # Never log the path: it contains the access key.
        sys.stderr.write(f"{self.address_string()} {self.command} {code}\n")

    def log_message(self, fmt, *args):
        pass

    def reply(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
        )
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def reply_json(self, code, obj):
        self.reply(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            return None
        return self.rfile.read(length)


class Public(Base):
    def _sub_path(self):
        """Return the path after /<ACCESS_KEY>/, or None if the key is wrong."""
        path = urllib.parse.urlsplit(self.path).path
        parts = path.lstrip("/").split("/", 1)
        if not secrets.compare_digest(parts[0].encode("utf-8"), ACCESS_KEY.encode("utf-8")):
            return None
        return parts[1].strip("/") if len(parts) > 1 else ""

    def do_GET(self):
        sub = self._sub_path()
        if sub is None:
            return self.reply(404, b"Not found")
        if sub == "":
            if not urllib.parse.urlsplit(self.path).path.endswith("/"):
                return self.reply(301, extra={"Location": f"/{ACCESS_KEY}/"})
            return self.reply(200, render_page(get_state()), "text/html; charset=utf-8")
        if sub == "state":
            return self.reply_json(200, get_state())
        return self.reply(404, b"Not found")

    do_HEAD = do_GET

    def do_POST(self):
        sub = self._sub_path()
        if sub not in ("set", "coffee"):
            return self.reply(404, b"Not found")

        field = "option" if sub == "set" else "coffee"
        raw = self.read_body()
        if raw is None:
            return self.reply(413, b"Request too large")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        wants_json = ctype == "application/json"
        try:
            if wants_json:
                data = json.loads(raw.decode("utf-8") or "{}")
                option = data.get(field) if isinstance(data, dict) else None
            else:
                option = urllib.parse.parse_qs(raw.decode("utf-8")).get(field, [None])[0]
        except (ValueError, UnicodeDecodeError):
            option = None

        if sub == "coffee":
            return self.coffee(option, wants_json)

        st = get_state()
        if not isinstance(option, str) or (st["options"] and option not in st["options"]):
            if wants_json:
                return self.reply_json(400, {"ok": False, "error": "unknown option"})
            return self.reply(400, render_page(st, T["bad_option"]), "text/html; charset=utf-8")

        if not ha_call({"option": option}):
            if wants_json:
                return self.reply_json(502, {"ok": False, "error": "home assistant unreachable"})
            return self.reply(502, render_page(st, T["ha_down"]), "text/html; charset=utf-8")

        # Show the new value right away; Home Assistant's push confirms it shortly after.
        set_state(option)
        if wants_json:
            return self.reply_json(200, {"ok": True, "state": option})
        return self.reply(303, extra={"Location": f"/{ACCESS_KEY}/"})


    def coffee(self, value, wants_json):
        """Turn the coffee maker on or off, and answer once Home Assistant has confirmed it."""

        def answer(code, error, text):
            if wants_json:
                return self.reply_json(code, {"ok": False, "error": error})
            return self.reply(code, render_page(get_state(), text), "text/html; charset=utf-8")

        if value not in ("on", "off") or get_state()["coffee"] is None:
            return answer(400, "unknown option", T["bad_option"])
        if not ha_call({"coffee": value}):
            return answer(502, "home assistant unreachable", T["ha_down"])
        if not wait_for_coffee(value == "on"):
            return answer(202, "not confirmed yet", T["no_answer"])
        if wants_json:
            return self.reply_json(200, {"ok": True, "coffee": get_state()["coffee"]})
        return self.reply(303, extra={"Location": f"/{ACCESS_KEY}/"})


class Push(Base):
    def do_POST(self):
        if urllib.parse.urlsplit(self.path).path != "/push":
            return self.reply(404, b"Not found")
        key = self.headers.get("X-Push-Key") or ""
        if not secrets.compare_digest(key.encode("utf-8"), PUSH_KEY.encode("utf-8")):
            return self.reply(403, b"Forbidden")
        raw = self.read_body()
        if raw is None:
            return self.reply(413, b"Request too large")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self.reply(400, b"Bad JSON")
        state = data.get("state") if isinstance(data, dict) else None
        options = data.get("options") if isinstance(data, dict) else None
        if not isinstance(state, str) or not isinstance(options, list) or not all(isinstance(o, str) for o in options):
            return self.reply(400, b"Expected {\"state\": str, \"options\": [str]}")
        set_state(state, options, data.get("coffee"))
        return self.reply(204)


# ---------------------------------------------------------------------- main --


def make_server(bind, handler):
    host, _, port = bind.rpartition(":")
    return ThreadingHTTPServer((host or "0.0.0.0", int(port)), handler)


def main():
    public = make_server(PUBLIC_BIND, Public)
    push = make_server(PUSH_BIND, Push)
    threading.Thread(target=push.serve_forever, daemon=True).start()
    sys.stderr.write(f"home-proxy: public on {PUBLIC_BIND}, push on {PUSH_BIND}, language {LANGUAGE}, time zone {ZONE}\n")
    try:
        public.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
