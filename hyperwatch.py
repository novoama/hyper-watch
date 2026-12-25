#!/usr/bin/env python3
"""
Hyper Watch: on every run it prices EVERY day in a travel window (not a sample),
from all your home airports to all the destination airports at once, any airline,
and emails you when a fare is exceptionally cheap.

Settings live in hyperwatch.toml. GitHub Actions runs this on a schedule
(.github/workflows/hyperwatch.yml). What it has seen so far is saved on the
repo's "hyperwatch-data" branch: state.json (its memory) and latest.md (a
readable price table you can open on GitHub).

A day is a steal when ANY of these is true:
  1. the one-way out is at or under steal_one_way
  2. out + back (two one-ways) is at or under steal_round_trip
  3. it is under_60_day_low_percent below the lowest price Google has recorded
     for that exact day over the previous 60 days
  4. it drops sudden_drop_percent below what that same day cost over the last
     day or so, to a price lower than 3 out of 4 days in the past two months

A watch with email_settings = true can be changed by email: reply to any of its
emails with lines like "steal 850" or "airlines Korean Air" (see SETTINGS BY EMAIL).

  python hyperwatch.py             normal run
  python hyperwatch.py --dry-run   search and print only; no email, nothing saved
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import email
import email.policy
import imaplib
import json
import os
import random
import smtplib
import re
import statistics
import sys
import time
import tomllib
import traceback
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from html import escape
from urllib.parse import quote
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "hyperwatch.toml"
DATA_DIR = ROOT / "hyperwatch_data"  # lives on the hyperwatch-data branch, not on main
STATE_PATH = DATA_DIR / "state.json"
LATEST_PATH = DATA_DIR / "latest.md"
HEALTH_PATH = DATA_DIR / "health.json"  # a small public status file a chat routine reads (no emails)
WORKFLOW_FILE = "hyperwatch.yml"
URL = "https://www.google.com/travel/flights"

SETTINGS_DEFAULTS = {
    "workers": 6,              # searches running at once
    "tries": 7,                # Google withholds results on about 4 in 10 loads; retrying fixes it
    "budget_seconds": 24,      # stop starting searches after this, so a run stays under a minute
    "out_every_minutes": 0,    # trips out are re-priced this often (0 = every run)
    "back_every_minutes": 90,  # trips home are re-priced this often
    "max_searches_per_run": 0, # at most this many searches per run, stalest first (0 = no limit)
    "retry_after_minutes": 0,  # a search Google blocked waits at least this long (and its usual gap) before a retry
    "monthly_run_cap": 0,      # pause after this many runs in a month (0 = no limit)
    "timezone": "America/New_York",
    "hidden_every_minutes": 180,   # each travel day's skiplag search at most this often (it slows down by itself)
    "hidden_max_per_run": 6,       # skiplag searches per check, across all watches together
    "hidden_budget_seconds": 12,
    "paused_until": "",        # "2026-12-28 08:00" (your time): no Google searches at all before then
    "check_every_minutes": 0,  # search at most this often, however often the workflow wakes (0 = every check)
    "tracked_prices_mail": False,  # also read Google Flights' own Track prices emails (see tracked_prices.py)
    "google_searches": True,       # false = no searches of Google's pages at all, only the emails above
}
WATCH_DEFAULTS = {
    "nights": [2, 10],
    "max_stops": 1,
    "max_hours": 12,
    "steal_one_way": None,
    "steal_round_trip": None,
    "under_60_day_low_percent": 10,
    "sudden_drop_percent": 35,
    "depart_days": [],        # e.g. ["Thu", "Fri", "Sat"]; empty = any day
    "return_days": [],
    "active_from": None,      # this watch only runs from / until these dates (your local dates)
    "active_until": None,
    "summary_at": [],         # send a "where prices stand" email at these times, e.g. ["2026-11-19 18:00"]
    "note": "",               # a line of your own that goes at the top of its emails
    "prefer_airport": None,   # e.g. "EWR": round trips from/to here come first
    "prefer_margin": 50,      # a round trip using other airports only alerts if it's this much cheaper
    "email_to_secret": None,  # e.g. "EMAIL_TO_KOREA": this watch's emails go to the address(es) in that
                              # GitHub secret instead of EMAIL_TO (falls back to EMAIL_TO while it's empty)
    "airlines": [],           # only these airlines, e.g. ["Korean Air", "Asiana"]; empty = any airline
    "avoid_airlines": [],     # never these airlines
    "paused": False,          # true = this watch skips its checks and sends nothing
    "email_settings": False,  # true = whoever gets this watch's emails can change it by email (see SETTINGS BY EMAIL)
    "send_test": "",          # any new text here sends one [TEST] copy of the watch's hello email on the next check
    "use_own_address": True,  # false = keep sending to EMAIL_TO even once email_to_secret is set (until it's confirmed)
    "test_to_own_address": False,  # true = send_test goes to the email_to_secret address instead
    "hidden_city": True,      # also look for skiplag (hidden-city) tickets on trips out
    "hidden_city_beyond": [], # cities past the destination to try; empty = the built-in list for it
    "hidden_city_margin": 40, # only when that many dollars under the regular fare
    "out_every_minutes": None,   # re-price each day out this often (empty = the [settings] value)
    "back_every_minutes": None,  # re-price each day home this often (empty = the [settings] value)
    "round_trip_search": None,   # also price real round trips (Google's round-trip fare, often far
                                 # cheaper than two one-ways abroad); empty = on when 6 date pairs or fewer
}
WATCH_REQUIRED = ("name", "origins", "destinations", "depart_between", "return_between")
AIRPORT_NAMES = {
    "EWR": "Newark", "JFK": "JFK", "LGA": "LaGuardia", "HPN": "Westchester", "SWF": "Stewart",
    "ISP": "Islip", "TTN": "Trenton", "ACY": "Atlantic City", "PHL": "Philadelphia",
    "SJU": "San Juan", "BQN": "Aguadilla", "PSE": "Ponce",
    "ICN": "Seoul Incheon", "GMP": "Seoul Gimpo", "MSP": "Minneapolis–St. Paul",
    "RST": "Rochester, MN", "DLH": "Duluth",
}
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
HISTORY_HOURS = 96      # hourly price memory per day, for the sudden-drop rule
DROP_WINDOW_HOURS = 36
DROP_MIN_POINTS = 4
DROP_MIN_DOLLARS = 25
FRESH_HOURS = 6         # only act on prices seen this recently
BASELINE_HOURS = 20     # how often each day's 60-day price history is re-read
MAX_CARDS = 6


# ───────────────────────────── config ─────────────────────────────

class ConfigError(Exception):
    """Something in hyperwatch.toml needs fixing (the message says what)."""


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _airports(value, where):
    if not (isinstance(value, list) and value):
        raise ConfigError(f'{where} should be a list like ["EWR", "JFK"]')
    out = []
    for a in value:
        code = str(a).strip().upper()
        if not (len(code) == 3 and code.isalpha()):
            raise ConfigError(f'{where}: "{a}" isn\'t a 3-letter airport code')
        out.append(code)
    if len(out) > 7:
        raise ConfigError(f"{where}: Google Flights takes at most 7 airports at once")
    return out


def _window(value, where):
    if not (isinstance(value, list) and len(value) == 2):
        raise ConfigError(f'{where} should look like ["2026-12-01", "2026-12-31"]')
    try:
        start, end = (v if isinstance(v, date) else date.fromisoformat(str(v).strip()) for v in value)
    except ValueError:
        raise ConfigError(f'{where}: dates should look like "2026-12-01"') from None
    if end < start:
        raise ConfigError(f"{where}: the end date is before the start date")
    return start, end


def _one_date(value, where):
    try:
        return value if isinstance(value, date) and not isinstance(value, datetime) else date.fromisoformat(str(value).strip())
    except ValueError:
        raise ConfigError(f'{where} should be a date like "2026-11-20"') from None


def _weekdays(value, where):
    if not isinstance(value, list):
        raise ConfigError(f'{where} should be a list like ["Thu", "Fri", "Sat"]')
    out = []
    for item in value:
        short = str(item).strip()[:3].title()
        if short not in WEEKDAYS:
            raise ConfigError(f'{where}: "{item}" isn\'t a weekday (use Mon, Tue ... Sun)')
        out.append(short)
    return out


def _moments(value, where, tz):
    if not isinstance(value, list):
        raise ConfigError(f'{where} should be a list like ["2026-11-19 18:00"]')
    out = []
    for item in value:
        try:
            out.append(datetime.strptime(str(item).strip(), "%Y-%m-%d %H:%M").replace(tzinfo=tz))
        except ValueError:
            raise ConfigError(f'{where}: "{item}" should look like "2026-11-19 18:00"') from None
    return out


def slug(text):
    return "-".join("".join(c if c.isalnum() else " " for c in text.lower()).split())


def load_config(path=None, overrides=None, strict=False):
    """overrides: {watch id: {option: value}} changed by email (only for watches with email_settings).
    strict: raise when those don't fit, instead of ignoring them."""
    path = path or CONFIG_PATH
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"can't find {path.name}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"typo in {path.name}: {e}. Check that line for a missing quote, "
                          f"bracket, or comma.") from None

    user = raw.get("settings", {})
    unknown = sorted(set(user) - set(SETTINGS_DEFAULTS))
    if unknown:
        raise ConfigError(f"[settings] has unknown option(s): {', '.join(unknown)} (typo?)")
    settings = {**SETTINGS_DEFAULTS, **user}
    for key in ("workers", "tries", "budget_seconds", "back_every_minutes", "hidden_every_minutes",
                "hidden_budget_seconds"):
        if not (_num(settings[key]) and settings[key] >= 1):
            raise ConfigError(f"[settings] {key} should be a number, 1 or more")
    for key in ("out_every_minutes", "max_searches_per_run", "monthly_run_cap", "hidden_max_per_run",
                "retry_after_minutes"):
        if not (_num(settings[key]) and settings[key] >= 0):
            raise ConfigError(f"[settings] {key} should be a number, 0 or more")
    if not (_num(settings["check_every_minutes"]) and settings["check_every_minutes"] >= 0):
        raise ConfigError("[settings] check_every_minutes should be a number, 0 or more")
    try:
        settings["tz"] = ZoneInfo(str(settings["timezone"]))
    except Exception:
        raise ConfigError(f'[settings] timezone "{settings["timezone"]}" isn\'t one I know') from None
    settings["paused_until_utc"] = None
    if str(settings["paused_until"]).strip():
        try:
            local = datetime.strptime(str(settings["paused_until"]).strip(), "%Y-%m-%d %H:%M")
        except ValueError:
            raise ConfigError('[settings] paused_until should look like "2026-12-28 08:00"') from None
        settings["paused_until_utc"] = local.replace(tzinfo=settings["tz"]).astimezone(timezone.utc)

    watches = []
    for n, w in enumerate(raw.get("watch", []), 1):
        extra = (overrides or {}).get(slug(str(w.get("name", "")))) if w.get("email_settings") else None
        if extra:
            try:
                watch = check_watch({**w, **extra}, n, settings)
            except ConfigError as e:
                if strict:
                    raise
                print(f"! Ignoring the emailed settings for \"{w.get('name')}\" ({e})")
                watch = check_watch(w, n, settings)
            watch["changed_by_email"] = sorted(extra)
        else:
            watch = check_watch(w, n, settings)
        if watch["id"] in {x["id"] for x in watches}:
            raise ConfigError(f'two watches are named "{w["name"]}"')
        watches.append(watch)
    if not watches:
        raise ConfigError("no [[watch]] block yet")
    return settings, watches


def _names(value, where):
    if not (isinstance(value, list) and all(isinstance(a, str) and a.strip() for a in value)):
        raise ConfigError(f'{where} should be a list of airline names like ["Korean Air", "Asiana"]')
    return [a.strip() for a in value]


def check_watch(w, n, settings):
    """One [[watch]] block, checked and filled in with defaults."""
    if True:
        where = f"Watch #{n}" + (f' "{w["name"]}"' if w.get("name") else "")
        unknown = sorted(set(w) - set(WATCH_DEFAULTS) - set(WATCH_REQUIRED))
        if unknown:
            raise ConfigError(f"{where} has unknown option(s): {', '.join(unknown)} (typo?)")
        missing = [k for k in WATCH_REQUIRED if k not in w]
        if missing:
            raise ConfigError(f"{where} is missing: {', '.join(missing)}")
        watch = {**WATCH_DEFAULTS, **w}
        watch["id"] = slug(str(w["name"]))
        if not watch["id"]:
            raise ConfigError(f"{where} needs a name")
        watch["origins"] = _airports(w["origins"], f"{where} origins")
        watch["destinations"] = _airports(w["destinations"], f"{where} destinations")
        watch["depart"] = _window(w["depart_between"], f"{where} depart_between")
        watch["back"] = _window(w["return_between"], f"{where} return_between")
        nights = watch["nights"]
        if not (isinstance(nights, list) and len(nights) == 2 and all(_num(x) for x in nights)
                and 1 <= nights[0] <= nights[1]):
            raise ConfigError(f"{where} nights should look like [2, 10]")
        for key in ("steal_one_way", "steal_round_trip"):
            if watch[key] is not None and not (_num(watch[key]) and watch[key] > 0):
                raise ConfigError(f"{where} {key} should be a dollar amount like 75")
        for key in ("under_60_day_low_percent", "sudden_drop_percent"):
            if not (_num(watch[key]) and 0 <= watch[key] < 100):
                raise ConfigError(f"{where} {key} should be between 1 and 99, or 0 to turn it off")
        for key in ("out_every_minutes", "back_every_minutes"):
            if watch[key] is not None and not (_num(watch[key]) and watch[key] >= 0):
                raise ConfigError(f"{where} {key} should be a number of minutes like 60")
        if watch["round_trip_search"] is not None and not isinstance(watch["round_trip_search"], bool):
            raise ConfigError(f"{where} round_trip_search should be true or false")
        if not (_num(watch["max_stops"]) and watch["max_stops"] in (0, 1, 2)):
            raise ConfigError(f"{where} max_stops should be 0 (nonstop only), 1, or 2")
        if not (_num(watch["max_hours"]) and watch["max_hours"] > 0):
            raise ConfigError(f"{where} max_hours should be a number of hours like 12")
        watch["depart_days"] = _weekdays(watch["depart_days"], f"{where} depart_days")
        watch["return_days"] = _weekdays(watch["return_days"], f"{where} return_days")
        for key in ("active_from", "active_until"):
            if watch[key] is not None:
                watch[key] = _one_date(watch[key], f"{where} {key}")
        if watch["active_from"] and watch["active_until"] and watch["active_until"] < watch["active_from"]:
            raise ConfigError(f"{where}: active_until is before active_from")
        if watch["prefer_airport"] is not None:
            pref = str(watch["prefer_airport"]).strip().upper()
            if pref not in watch["origins"]:
                raise ConfigError(f"{where} prefer_airport should be one of its origins")
            watch["prefer_airport"] = pref
        if not (_num(watch["prefer_margin"]) and watch["prefer_margin"] >= 0):
            raise ConfigError(f"{where} prefer_margin should be a dollar amount like 50")
        if watch["email_to_secret"] is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(watch["email_to_secret"])):
            raise ConfigError(f'{where} email_to_secret should be a secret name like "EMAIL_TO_KOREA"')
        watch["summary_at"] = _moments(watch["summary_at"], f"{where} summary_at", settings["tz"])
        watch["note"] = str(watch["note"]).strip()
        watch["send_test"] = str(watch["send_test"]).strip()
        watch["airlines"] = _names(watch["airlines"], f"{where} airlines")
        watch["avoid_airlines"] = _names(watch["avoid_airlines"], f"{where} avoid_airlines")
        if watch["hidden_city_beyond"]:
            watch["hidden_city_beyond"] = _airports(watch["hidden_city_beyond"], f"{where} hidden_city_beyond")
        if not (_num(watch["hidden_city_margin"]) and watch["hidden_city_margin"] >= 0):
            raise ConfigError(f"{where} hidden_city_margin should be a dollar amount like 40")
        for key in ("paused", "email_settings", "use_own_address", "test_to_own_address", "hidden_city"):
            if not isinstance(watch[key], bool):
                raise ConfigError(f"{where} {key} should be true or false")
    return watch


# ─────────────────────── asking Google Flights ───────────────────────
# One search = one page load. The search itself travels in the "tfs" address
# parameter, a small protobuf message. Building it by hand lets one search cover
# several origin AND destination airports at once (the fast-flights library sends
# one of each), and reading the page ourselves picks up both of Google's result
# lists. Google's 60-day price history for a day only comes with a plain search of
# one airport pair, so that is read separately (see refresh_baselines).

def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def _bytes_field(field, payload):
    return _varint((field << 3) | 2) + _varint(len(payload)) + payload


def _int_field(field, value):
    return _varint(field << 3) + _varint(value)


def one_way_tfs(day, origins, destinations, max_stops=None, hide_self_transfer=True):
    """The tfs value for: one adult, economy, one way on `day`."""
    leg = _bytes_field(2, day.isoformat().encode())
    if max_stops is not None:
        leg += _int_field(5, int(max_stops))
    leg += b"".join(_bytes_field(13, _bytes_field(2, a.encode())) for a in origins)
    leg += b"".join(_bytes_field(14, _bytes_field(2, a.encode())) for a in destinations)
    body = _bytes_field(3, leg)
    body += _bytes_field(8, bytes([1]))  # one adult
    body += _int_field(9, 1)             # economy
    if hide_self_transfer:
        body += _int_field(17, 1)        # hide separate-ticket / self-transfer trips
    body += _int_field(19, 2)            # one way
    return base64.b64encode(body).decode()


def _leg(day, origins, destinations, max_stops):
    leg = _bytes_field(2, day.isoformat().encode())
    if max_stops is not None:
        leg += _int_field(5, int(max_stops))
    leg += b"".join(_bytes_field(13, _bytes_field(2, a.encode())) for a in origins)
    leg += b"".join(_bytes_field(14, _bytes_field(2, a.encode())) for a in destinations)
    return _bytes_field(3, leg)


def round_trip_tfs(out_day, back_day, origins, destinations, max_stops=None, hide_self_transfer=True):
    """The tfs value for: one adult, economy, round trip. The page lists the flights out, each
    priced as the whole round trip with the cheapest matching flight home."""
    body = _leg(out_day, origins, destinations, max_stops) + _leg(back_day, destinations, origins, max_stops)
    body += _bytes_field(8, bytes([1])) + _int_field(9, 1)
    if hide_self_transfer:
        body += _int_field(17, 1)
    body += _int_field(19, 1)            # round trip
    return base64.b64encode(body).decode()


def round_trip_url(out_day, back_day, origin, destination, max_stops=None):
    return (f"{URL}/search?tfs={round_trip_tfs(out_day, back_day, [origin], [destination], max_stops)}"
            f"&hl=en&curr=USD")


def search_url(day, origin, destination, max_stops=None):
    return f"{URL}/search?tfs={one_way_tfs(day, [origin], [destination], max_stops)}&hl=en&curr=USD"


class Withheld(Exception):
    """Google answered but left the results out (it does this to a share of automated loads)."""


def parse_page(html):
    from selectolax.lexbor import LexborHTMLParser

    node = LexborHTMLParser(html).css_first(r"script.ds\:1")
    if node is None:
        raise Withheld("the page had no results block")
    js = node.text()
    if "data:" not in js:
        raise Withheld("the results block was empty")
    data = js.split("data:", 1)[1].rsplit(",", 1)[0]
    if data.endswith("errorHasStatus: true"):
        raise Withheld("Google withheld the results")
    return json.loads(data)


def fetch_payload(tfs):
    from primp import Client

    client = Client(impersonate="chrome_145", impersonate_os="macos", referer=True, cookie_store=True)
    res = client.get(URL, params={"tfs": tfs, "hl": "en-US", "curr": "USD"})
    return parse_page(res.text)


def _hm(value):
    """Google drops zero parts of a time: [7] is 7:00, [None, 36] is 0:36."""
    padded = [*(value or []), None, None]
    return padded[0] or 0, padded[1] or 0


def options(payload):
    """Every priced itinerary on the page: Google's "best" list (2) and "other" list (3)."""
    found = []
    for idx in (2, 3):
        try:
            block = payload[idx][0] or []
        except (IndexError, TypeError):
            continue
        for item in block:
            try:
                flight, price = item[0], item[1][0][1]
                legs = flight[2]
                if not (isinstance(price, (int, float)) and 15 <= price < 20000 and legs):
                    continue
                minutes = flight[9] if isinstance(flight[9], int) else sum(l[11] for l in legs)
                found.append({
                    "price": int(round(price)),
                    "airlines": list(dict.fromkeys(flight[1] or [])),
                    "origin": legs[0][3],
                    "destination": legs[-1][6],
                    "via": [l[6] for l in legs[:-1]],
                    "stops": len(legs) - 1,
                    "minutes": minutes,
                    "leaves": list(_hm(legs[0][8])),
                    "lands": list(_hm(legs[-1][10])),
                    "next_day": tuple(legs[-1][21]) != tuple(legs[0][20]),
                    "legs": [{"to": l[6], "lands": list(_hm(l[10])), "minutes": l[11] or 0,
                              "next_day": tuple(l[21]) != tuple(legs[0][20])} for l in legs],
                })
            except Exception:  # one odd row shouldn't sink the page
                continue
    return found


def price_history(payload):
    """Google's own record of this search's lowest price on each of the previous 60 days.
    It only comes with a plain search of ONE airport pair, so it's read separately."""
    try:
        box = payload[5]
        series = box[10][0]
        prices = sorted(p for _, p in series[:-1] if isinstance(p, (int, float)) and p > 0)  # last point = today
        if len(prices) < 20:
            return None
        usual = box[2][1] if isinstance(box[2], list) and len(box[2]) > 1 else None
        return {"low": int(prices[0]), "p25": int(prices[len(prices) // 4]),
                "median": int(statistics.median(prices)), "days": len(prices),
                "usual": int(usual) if isinstance(usual, (int, float)) and usual > 0 else None}
    except Exception:
        return None


def _same_airline(name, wanted):
    a, b = name.lower().strip(), wanted.lower().strip()
    return a == b or (len(b) >= 3 and (b in a or a in b))


def airlines_ok(o, watch):
    """Every airline on the trip is one of the watch's airlines (if it names any), and none is avoided."""
    names = o.get("airlines") or []
    if watch.get("airlines") and not (names and all(any(_same_airline(n, w) for w in watch["airlines"]) for n in names)):
        return False
    return not any(_same_airline(n, w) for n in names for w in watch.get("avoid_airlines") or [])


def summarize(payload, watch, direction):
    """The cheapest sensible itinerary, the cheapest nonstop, and the cheapest into the main airport."""
    allowed = [o for o in options(payload)
               if o["stops"] <= watch["max_stops"] and o["minutes"] <= watch["max_hours"] * 60
               and airlines_ok(o, watch)]
    rank = lambda o: (o["price"], o["stops"], o["minutes"])  # noqa: E731
    best = min(allowed, key=rank, default=None)
    nonstop = min((o for o in allowed if o["stops"] == 0), key=rank, default=None)
    end = "destination" if direction == "out" else "origin"  # the far-away end of the trip
    main = min((o for o in allowed if o[end] == watch["destinations"][0]), key=rank, default=None)
    near = "origin" if direction == "out" else "destination"  # the home end of the trip
    pref = (min((o for o in allowed if o[near] == watch["prefer_airport"]), key=rank, default=None)
            if watch.get("prefer_airport") else None)
    return {"best": best, "nonstop": nonstop["price"] if nonstop else None,
            "main": main["price"] if main else None, "pref": pref}


def load_one(tfs, tries, fetch, deadline=None):
    """-> (payload or None, the problem if it never loaded)"""
    problem = None
    for attempt in range(1, int(tries) + 1):
        if deadline is not None and time.monotonic() > deadline:
            return None, problem or "ran out of time this run"
        try:
            return fetch(tfs), None
        except Withheld as e:
            problem = str(e)
        except Exception as e:  # network hiccup, layout change, ...
            problem = f"{type(e).__name__}: {str(e)[:120]}"
        time.sleep(random.uniform(0.15, 0.4) * attempt)
    return None, problem


def with_flights(fetch):
    """Since Dec 16 Google often answers automated loads with a normal-looking page that has no
    flights on it. For a real route that's a withheld answer, not "no flights": try again."""
    def get(tfs):
        payload = fetch(tfs)
        if not options(payload):
            raise Withheld("the page loaded with no flights on it")
        return payload
    return get


def sweep(tasks, watch, settings, fetch, deadline):
    """Run every (direction, day) search, a few at a time. -> [(task, summary|None, problem|None)]"""
    fetch = with_flights(fetch)

    def one(task):
        direction, day = task
        a, b = watch["origins"], watch["destinations"]
        pair = (a, b) if direction == "out" else (b, a)
        payload, problem = load_one(one_way_tfs(day, *pair, watch["max_stops"]),
                                    settings["tries"], fetch, deadline)
        if payload is None:
            return task, None, problem
        try:
            return task, summarize(payload, watch, direction), None
        except Exception as e:
            return task, None, f"couldn't read the page ({type(e).__name__}: {str(e)[:80]})"

    with ThreadPoolExecutor(max_workers=int(settings["workers"])) as pool:
        return list(pool.map(one, tasks))


# ───────────────────────── memory (state.json) ─────────────────────────

def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None


def load_state():
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError:
        print("! state.json was unreadable; starting fresh")
        return {}


def save_state(state):
    DATA_DIR.mkdir(exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    tmp.replace(STATE_PATH)


def days_between(start, end):
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def on_days(day, allowed):
    return not allowed or WEEKDAYS[day.weekday()] in allowed


def phase(watch, today):
    """-> "early" (not started yet), "on", or "done" (its active dates have passed)"""
    if watch["active_from"] and today < watch["active_from"]:
        return "early"
    if watch["active_until"] and today > watch["active_until"]:
        return "done"
    return "on"


def window_days(watch, today):
    """-> (days out still ahead of us, days home), keeping only days that can pair up
    within the allowed trip lengths and weekdays"""
    lo, hi = (int(n) for n in watch["nights"])
    stays = range(lo, hi + 1)
    homes = {d for d in days_between(*watch["back"]) if on_days(d, watch["return_days"])}
    out_days = [d for d in days_between(*watch["depart"])
                if d > today and on_days(d, watch["depart_days"])
                and any(d + timedelta(days=n) in homes for n in stays)]
    reachable = {d + timedelta(days=n) for d in out_days for n in stays}
    return out_days, sorted(homes & reachable)


def plan(watch, memory, today, now, settings):
    """This run's searches, most overdue first. A run that's cut short, or capped by
    max_searches_per_run, picks up where it left off next time."""
    out_days, back_days = window_days(watch, today)
    seen = memory.get("days", {})
    every = {d: watch.get(f"{d}_every_minutes") if watch.get(f"{d}_every_minutes") is not None
             else settings[f"{d}_every_minutes"] for d in ("out", "back")}
    due = []
    for direction, days in (("out", out_days), ("back", back_days)):
        for day in days:
            if blocked_recently(memory, f"{direction}|{day.isoformat()}", now, settings, every[direction]):
                continue
            checked = parse_iso(seen.get(f"{direction}|{day.isoformat()}", {}).get("checked"))
            age = float("inf") if checked is None else (now - checked).total_seconds() / 60
            if age >= every[direction]:
                due.append((-age / max(every[direction], 5), direction == "back", day, direction))
    due.sort()
    tasks = [(direction, day) for _, _, day, direction in due]
    cap = int(settings["max_searches_per_run"])
    return (tasks[:cap] if cap else tasks), out_days, back_days


def blocked_recently(memory, key, now, settings, every=0):
    """True when Google blocked this search recently, so it waits its usual gap (and at least
    retry_after_minutes) instead of being hammered again on every 5-minute check. A blocked
    search never comes round faster than a priced one."""
    tried = parse_iso(memory.get("blocked", {}).get(key))
    wait = max(settings.get("retry_after_minutes", 0), every or 0)
    return tried is not None and (now - tried).total_seconds() / 60 < wait


def note_blocked(memory, key, now):
    memory.setdefault("blocked", {})[key] = iso(now)


def remember(memory, results, now):
    """Fold this run's results into memory. -> how many searches came back."""
    days = memory.setdefault("days", {})
    hour = now.strftime("%Y-%m-%dT%H")
    cutoff = (now - timedelta(hours=HISTORY_HOURS)).strftime("%Y-%m-%dT%H")
    ok = 0
    for (direction, day), summary, _ in results:
        if summary is None:
            note_blocked(memory, f"{direction}|{day.isoformat()}", now)
            continue
        memory.get("blocked", {}).pop(f"{direction}|{day.isoformat()}", None)
        ok += 1
        rec = days.setdefault(f"{direction}|{day.isoformat()}", {})
        rec["checked"] = iso(now)
        rec["best"], rec["nonstop"], rec["main"] = summary["best"], summary["nonstop"], summary["main"]
        rec["pref"] = summary.get("pref")
        rec["new_low"] = False
        if summary["best"]:
            price = summary["best"]["price"]
            hourly = rec.setdefault("hourly", {})
            hourly[hour] = min(price, hourly.get(hour, price))
            rec["hourly"] = {h: p for h, p in hourly.items() if h >= cutoff}
            rec["new_low"] = "low" in rec and price < rec["low"]
            rec["low"] = min(price, rec.get("low", price))
    return ok


def forget_past(memory, today):
    stamp = today.isoformat()
    memory["days"] = {k: v for k, v in memory.get("days", {}).items() if k.split("|")[1] > stamp}
    memory["alerts"] = {k: v for k, v in memory.get("alerts", {}).items() if k > stamp}
    memory["hidden_alerts"] = {k: v for k, v in memory.get("hidden_alerts", {}).items() if k > stamp}
    memory["blocked"] = {k: v for k, v in memory.get("blocked", {}).items() if k.split("|")[1] > stamp}


def recent_usual(rec, now):
    """What this day has cost lately (median of earlier hourly checks), or None if too new."""
    this_hour = now.strftime("%Y-%m-%dT%H")
    since = (now - timedelta(hours=DROP_WINDOW_HOURS)).strftime("%Y-%m-%dT%H")
    earlier = [p for h, p in rec.get("hourly", {}).items() if since <= h < this_hour]
    return statistics.median(earlier) if len(earlier) >= DROP_MIN_POINTS else None


def fresh(rec, now, hours=FRESH_HOURS):
    checked = parse_iso(rec.get("checked")) if rec else None
    return bool(rec and rec.get("best")) and checked is not None and (now - checked) <= timedelta(hours=hours)


def coverage(memory, days_by_direction, now):
    """-> share of the window's days whose page has loaded recently (priced or confirmed empty)."""
    total = have = 0
    for direction, days in days_by_direction:
        for d in days:
            total += 1
            rec = memory.get("days", {}).get(f"{direction}|{d.isoformat()}")
            checked = parse_iso(rec.get("checked")) if rec else None
            have += bool(checked and (now - checked) <= timedelta(hours=FRESH_HOURS))
    return have / total if total else 0.0


def pair_of(option):
    return f"{option['origin']}-{option['destination']}"


def baseline(rec):
    """The 60-day history for the airport pair of this day's current best fare, if we have it."""
    if not rec or not rec.get("best"):
        return {}
    return (rec.get("bases") or {}).get(pair_of(rec["best"])) or {}


def refresh_baselines(watch, memory, out_days, now, settings, fetch, deadline, back_days=()):
    """About once a day per travel day, read Google's 60-day price history for that day's
    cheapest airport pair. back_days: also for these trips home (used to suggest a steal price).
    -> (how many were read, how many were due)"""
    stale = now - timedelta(hours=BASELINE_HOURS)
    todo = []
    for key in [f"out|{d.isoformat()}" for d in out_days] + [f"back|{d.isoformat()}" for d in back_days]:
        rec = memory.get("days", {}).get(key)
        d = date.fromisoformat(key.split("|")[1])
        if not fresh(rec, now):
            continue
        bases = rec.setdefault("bases", {})
        for pair in [k for k, b in bases.items() if (parse_iso(b.get("at")) or now) < now - timedelta(hours=48)]:
            del bases[pair]
        at = parse_iso(bases.get(pair_of(rec["best"]), {}).get("at"))
        if at is None or at < stale:
            todo.append((d, rec))

    def one(item):
        d, rec = item
        o = rec["best"]
        tfs = one_way_tfs(d, [o["origin"]], [o["destination"]], watch["max_stops"], hide_self_transfer=False)
        return item, load_one(tfs, settings["tries"], fetch, deadline)[0]

    read = 0
    with ThreadPoolExecutor(max_workers=int(settings["workers"])) as pool:
        for (d, rec), payload in pool.map(one, todo):
            if payload is not None:  # "no history offered" is an answer too: don't ask again until tomorrow
                rec["bases"][pair_of(rec["best"])] = {"at": iso(now), **(price_history(payload) or {})}
                read += 1
    return read, len(todo)


def rt_pairs(watch, out_days, back_days):
    """The (out, back) date pairs to price as real round trips, or [] when the watch has too many."""
    lo, hi = (int(n) for n in watch["nights"])
    homes = set(back_days)
    pairs = [(d, d + timedelta(days=n)) for d in out_days for n in range(lo, hi + 1)
             if d + timedelta(days=n) in homes]
    on = watch["round_trip_search"]
    if on is False or (on is None and len(pairs) > 6):
        return []
    return pairs


def check_round_trips(watch, memory, pairs, now, settings, fetch, deadline):
    """Price each pair as one round-trip ticket, and about once a day read Google's 60-day
    round-trip price history for the cheapest airport pair. -> (keys priced, problems)"""
    days, hour = memory.setdefault("days", {}), now.strftime("%Y-%m-%dT%H")
    every = watch.get("out_every_minutes") if watch.get("out_every_minutes") is not None else settings["out_every_minutes"]
    todo = []
    for d_out, d_back in pairs:
        rec = days.get(f"rt|{d_out.isoformat()}|{d_back.isoformat()}", {})
        checked = parse_iso(rec.get("checked"))
        if blocked_recently(memory, f"rt|{d_out.isoformat()}|{d_back.isoformat()}", now, settings, every):
            continue
        if checked is None or (now - checked).total_seconds() / 60 >= every:
            todo.append((d_out, d_back))
    get = with_flights(fetch)

    def one(pair):
        tfs = round_trip_tfs(*pair, watch["origins"], watch["destinations"], watch["max_stops"])
        return pair, load_one(tfs, settings["tries"], get, deadline)

    priced, problems = set(), []
    with ThreadPoolExecutor(max_workers=int(settings["workers"])) as pool:
        for (d_out, d_back), (payload, problem) in pool.map(one, todo):
            key = f"rt|{d_out.isoformat()}|{d_back.isoformat()}"
            if payload is None:
                problems.append(problem)
                note_blocked(memory, key, now)
                continue
            memory.get("blocked", {}).pop(key, None)
            rec = days.setdefault(key, {})
            best = summarize(payload, watch, "out")["best"]
            rec.update(checked=iso(now), best=best, new_low=False)
            if best:
                price = best["price"]
                hourly = rec.setdefault("hourly", {})
                hourly[hour] = min(price, hourly.get(hour, price))
                cutoff = (now - timedelta(hours=HISTORY_HOURS)).strftime("%Y-%m-%dT%H")
                rec["hourly"] = {h: v for h, v in hourly.items() if h >= cutoff}
                rec["new_low"] = "low" in rec and price < rec["low"]
                rec["low"] = min(price, rec.get("low", price))
                priced.add(key)
    # Google's 60-day history comes only with a plain search of ONE airport pair
    stale = now - timedelta(hours=BASELINE_HOURS)
    for key in sorted(priced):
        rec = days[key]
        bases = rec.setdefault("bases", {})
        at = parse_iso(bases.get(pair_of(rec["best"]), {}).get("at"))
        if at is not None and at >= stale:
            continue
        _, a, b = key.split("|")
        o = rec["best"]
        tfs = round_trip_tfs(date.fromisoformat(a), date.fromisoformat(b), [o["origin"]], [o["destination"]],
                             watch["max_stops"], hide_self_transfer=False)
        payload, _ = load_one(tfs, settings["tries"], fetch, deadline)
        if payload is None:
            continue
        hist = price_history(payload)
        if hist:
            bases[pair_of(o)] = {"at": iso(now), **hist}
        else:  # no history on this load: try again within the hour, and log what came back
            bases[pair_of(o)] = {"at": iso(now - timedelta(hours=BASELINE_HOURS) + timedelta(hours=1))}
            print(f"  ? no round-trip price history for {pair_of(o)}: {describe_box(payload)}")
    return priced, problems


def describe_box(payload):
    """A short sketch of where Google's price-history box should be, for the run log."""
    def sketch(x, depth=0):
        if isinstance(x, list):
            if depth >= 2:
                return f"[{len(x)}]"
            return "[" + ",".join(sketch(y, depth + 1) for y in x[:12]) + ("…" if len(x) > 12 else "") + "]"
        return "n" if x is None else type(x).__name__[0]
    try:
        return f"len {len(payload)}; [5]={sketch(payload[5])}"
    except Exception as e:
        return f"unreadable ({type(e).__name__})"


def rt_baseline(rec):
    if not rec or not rec.get("best"):
        return {}
    return (rec.get("bases") or {}).get(pair_of(rec["best"])) or {}


def find_rt_steals(watch, memory, now, just_priced):
    """Real round-trip fares that are a steal. Only fares priced in THIS run can trigger."""
    steals = []
    for key in sorted(just_priced):
        rec = memory["days"][key]
        _, a, b = key.split("|")
        best, price, base, reasons = rec["best"], rec["best"]["price"], rt_baseline(rec), []
        cap = watch["steal_round_trip"]
        if cap and price <= cap:
            reasons.append(f"round trip at or under your {money(cap)} round-trip steal price")
        low = base.get("low")
        if watch["under_60_day_low_percent"] and low and price <= low * (1 - watch["under_60_day_low_percent"] / 100):
            reasons.append(f"{round((1 - price / low) * 100)}% under the lowest round-trip price Google recorded "
                           f"for these dates in the previous {base['days']} days ({money(low)})")
        usual = recent_usual(rec, now)
        if (watch["sudden_drop_percent"] and usual and rec.get("new_low") and usual - price >= DROP_MIN_DOLLARS
                and price <= usual * (1 - watch["sudden_drop_percent"] / 100)
                and (not base.get("p25") or price <= base["p25"])):
            reasons.append(f"round trip dropped {round((1 - price / usual) * 100)}% in the last day or so "
                           f"(it had been about {money(usual)})")
        if reasons:
            steals.append({"day": date.fromisoformat(a), "back": date.fromisoformat(b), "price": price,
                           "best": best, "nonstop": None, "main": None, "base": base, "reasons": reasons,
                           "home": [], "total": price, "rt_only": True, "real_rt": True})
    return steals


# ───────────────────────────── judging ─────────────────────────────

def money(p):
    return f"${p:,.0f}"


def ways_home(watch, memory, out_day, now, key="best"):
    """Recent one-way prices home within the allowed trip lengths, cheapest first.
    key="pref" uses only flights home to the preferred airport."""
    lo, hi = watch["nights"]
    first, last = watch["back"]
    found = []
    for n in range(int(lo), int(hi) + 1):
        day = out_day + timedelta(days=n)
        rec = memory.get("days", {}).get(f"back|{day.isoformat()}")
        if first <= day <= last and on_days(day, watch["return_days"]) and fresh(rec, now) and rec.get(key):
            found.append((rec[key]["price"], day, rec[key]))
    return sorted(found, key=lambda x: (x[0], x[1]))


def find_steals(watch, memory, out_days, now, just_checked):
    """Every outbound day that is a steal right now. Only days priced in THIS run can trigger."""
    steals = []
    for day in out_days:
        key = f"out|{day.isoformat()}"
        rec = memory.get("days", {}).get(key)
        if key not in just_checked or not rec or not rec.get("best"):
            continue
        best, price, base, reasons = rec["best"], rec["best"]["price"], baseline(rec), []
        if watch["steal_one_way"] and price <= watch["steal_one_way"]:
            reasons.append(f"at or under your {money(watch['steal_one_way'])} one-way steal price")
        low = base.get("low")
        if watch["under_60_day_low_percent"] and low and price <= low * (1 - watch["under_60_day_low_percent"] / 100):
            reasons.append(f"{round((1 - price / low) * 100)}% under the lowest price Google recorded for this "
                           f"day in the previous {base['days']} days ({money(low)})")
        usual = recent_usual(rec, now)
        if (watch["sudden_drop_percent"] and usual and rec.get("new_low") and usual - price >= DROP_MIN_DOLLARS
                and price <= usual * (1 - watch["sudden_drop_percent"] / 100)
                and (not base.get("p25") or price <= base["p25"])):
            reasons.append(f"dropped {round((1 - price / usual) * 100)}% in the last day or so (it had been about "
                           f"{money(usual)})" + (", and it's now cheaper than on 3 of every 4 days in the past "
                                                 "two months" if base.get("p25") else ""))
        home = ways_home(watch, memory, day, now)
        total = price + home[0][0] if home else None
        cap, pref, rt_only = watch["steal_round_trip"], watch.get("prefer_airport"), False
        if pref and cap:
            # Round trips from and back to the preferred airport come first. Any other airport
            # only counts when it beats the best preferred round trip by prefer_margin.
            p_out, p_home = rec.get("pref"), ways_home(watch, memory, day, now, key="pref")
            p_total = p_out["price"] + p_home[0][0] if p_out and p_home else None
            if p_total and p_total <= cap:
                why = (f"round trip from {place(pref)} for {money(p_total)}, at or under your "
                       f"{money(cap)} round-trip steal price")
                if not reasons:
                    best, price, home, total, rt_only = p_out, p_out["price"], p_home, p_total, True
                reasons.append(why)
            elif total and total <= cap and (not p_total or total <= p_total - watch["prefer_margin"]):
                reasons.append(f"round trip for {money(total)}, at or under your {money(cap)} round-trip "
                               f"steal price, and " + (
                                   f"{money(p_total - total)} less than the best {place(pref)} round trip "
                                   f"({money(p_total)})" if p_total else f"no {place(pref)} round trip found"))
                rt_only = len(reasons) == 1
        elif total and cap and total <= cap:
            reasons.append(f"round trip for {money(total)}, at or under your "
                           f"{money(cap)} round-trip steal price")
            rt_only = len(reasons) == 1
        if reasons:
            steals.append({"day": day, "price": price, "best": best, "nonstop": rec.get("nonstop"),
                           "main": rec.get("main"), "base": base, "reasons": reasons,
                           "home": home[:3], "total": total, "rt_only": rt_only})
    if steals and all(s["rt_only"] for s in steals):
        return sorted(steals, key=lambda s: (s["total"], s["day"]))
    return sorted(steals, key=lambda s: (s["price"], s["day"]))


def is_news(memory, steal):
    """Alert once per day of travel, then again only if it gets meaningfully cheaper."""
    prev = memory.get("alerts", {}).get(steal["day"].isoformat())
    if not prev:
        return True
    if steal["price"] <= prev["price"] - max(10, 0.1 * prev["price"]):
        return True
    return bool(steal["total"] and prev.get("total")
                and steal["total"] <= prev["total"] - max(15, 0.1 * prev["total"]))


def still_there(steal, watch, settings, fetch):
    """Load that exact airport pair once more before emailing, so a one-off glitch can't
    set off an alert. -> True (seen again), False (gone), None (couldn't load the page)."""
    o = steal["best"]
    if steal.get("real_rt"):
        tfs = round_trip_tfs(steal["day"], steal["back"], [o["origin"]], [o["destination"]], watch["max_stops"])
    else:
        tfs = one_way_tfs(steal["day"], [o["origin"]], [o["destination"]], watch["max_stops"])
    payload, _ = load_one(tfs, settings["tries"], with_flights(fetch))
    if payload is None:
        return None
    again = summarize(payload, watch, "out")["best"]
    return bool(again and again["price"] <= steal["price"] * 1.05 + 2)


# ───────────────────────────── wording ─────────────────────────────

def day_str(d):
    return f"{d:%a}, {d:%b} {d.day}"


def clock(hm):
    h, m = hm
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def length(minutes):
    return f"{minutes // 60}h {minutes % 60:02d}m"


def place(code):
    name = AIRPORT_NAMES.get(code)
    return f"{name} ({code})" if name and name != code else code


def stops_word(o):
    return "nonstop" if o["stops"] == 0 else f"{o['stops']} stop{'s' if o['stops'] > 1 else ''}"


def stops_str(o):
    return stops_word(o) if o["stops"] == 0 else f"{stops_word(o)} ({', '.join(o['via'])})"


def airline(o):
    return ", ".join(o["airlines"]) or "airline not listed"


def flight_line(o):
    lands = clock(o["lands"]) + (" next day" if o["next_day"] else "")
    return (f"{o['origin']} → {o['destination']} · {airline(o)} · {stops_str(o)} · "
            f"{clock(o['leaves'])} → {lands} ({length(o['minutes'])})")


def local_str(dt, tz):
    t = dt.astimezone(tz)
    return f"{t:%a}, {t:%b} {t.day} at {t.strftime('%I:%M %p').lstrip('0')} {t.tzname()}"


def rules_text(watch):
    lines = []
    if watch["steal_one_way"]:
        lines.append(f"a one-way out at {money(watch['steal_one_way'])} or less")
    if watch["steal_round_trip"]:
        lo, hi = watch["nights"]
        lines.append(f"a round trip (two one-ways, {lo:g} to {hi:g} nights) at "
                     f"{money(watch['steal_round_trip'])} or less")
    if watch["under_60_day_low_percent"]:
        lines.append(f"any day priced {watch['under_60_day_low_percent']:g}% or more under its own lowest price "
                     f"of the past 60 days")
    if watch["sudden_drop_percent"]:
        lines.append(f"any day that suddenly drops {watch['sudden_drop_percent']:g}% or more to an unusually "
                     f"low price")
    return lines


def cheapest_days(memory, direction, days, now, count=None):
    rows = []
    for d in days:
        rec = memory.get("days", {}).get(f"{direction}|{d.isoformat()}")
        if fresh(rec, now):
            rows.append((rec["best"]["price"], d, rec))
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows[:count] if count else rows


def rt_records(memory, now, out_days=None):
    """Fresh real round-trip fares: [(price, out day, back day, rec)]"""
    found = []
    for key, rec in memory.get("days", {}).items():
        if not key.startswith("rt|") or not fresh(rec, now):
            continue
        _, a, b = key.split("|")
        d_out, d_back = date.fromisoformat(a), date.fromisoformat(b)
        if out_days is None or d_out in out_days:
            found.append((rec["best"]["price"], d_out, d_back, rec))
    return sorted(found, key=lambda x: (x[0], x[1]))


def best_round_trips(watch, memory, out_days, now, count=3):
    """Cheapest round trips: Google's real round-trip fare where we search it (the flight home
    is then None: Google prices it in but lists it on the next page), else two one-ways."""
    combos = [(p, d, r, rec["best"], None) for p, d, r, rec in rt_records(memory, now, set(out_days))]
    for d in out_days:
        rec = memory.get("days", {}).get(f"out|{d.isoformat()}")
        if not fresh(rec, now):
            continue
        home = ways_home(watch, memory, d, now)
        if home:
            combos.append((rec["best"]["price"] + home[0][0], d, home[0][1], rec["best"], home[0][2]))
    combos.sort(key=lambda c: (c[0], c[1], c[4] is not None))
    seen, keep = set(), []
    for c in combos:  # one line per pair of dates, the cheaper way of booking it
        if (c[1], c[2]) not in seen:
            seen.add((c[1], c[2]))
            keep.append(c)
    return keep[:count]


FONT = ("font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,"
        "sans-serif;max-width:560px;color:#1a1a1a;line-height:1.45")
CARD = "border:1px solid #e2e2e2;border-radius:10px;padding:14px 16px;margin:0 0 12px"
MUTED = "color:#666;font-size:13px"
GOOD = "color:#0b7a34"
BUTTON = ("display:inline-block;background:#1a73e8;color:#fff;text-decoration:none;"
          "padding:8px 14px;border-radius:6px;font-weight:600")
FINE_PRINT = ("The lowest fares are usually basic economy, so a carry-on or checked bag can cost "
              "extra. Fares move fast: confirm the price before you book.")


def steal_email(watch, steals, now, tz, memory=None, out_days=()):
    """-> (subject, text, html) for one email covering every new steal."""
    top = steals[0]
    o = top["best"]
    if all(s.get("rt_only") for s in steals):
        back = top["home"][0][1] if top["home"] else top.get("back")
        subject = (f"🚨 Round trip {money(top['total'])}: {o['origin']}→{o['destination']} {day_str(top['day'])}"
                   + (f" to {day_str(back)}" if back else "") + f" ({airline(o)})")
        if len(steals) > 1:
            subject += f", plus {len(steals) - 1} more"
    elif len(steals) == 1:
        subject = (f"🚨 Flight steal: {money(top['price'])} one-way {o['origin']}→{o['destination']} "
                   f"{day_str(top['day'])} ({airline(o)}, {stops_word(o)})")
    else:
        subject = f"🚨 {len(steals)} flight steals from {money(top['price'])} one-way: {watch['name']}"
    main_airport = watch["destinations"][0]
    text = [watch["name"], ""]
    html = [f'<div style="{FONT}"><p style="margin:0 0 12px"><b>{escape(watch["name"])}</b></p>']
    for s in steals[:MAX_CARDS]:
        o = s["best"]
        link = (round_trip_url(s["day"], s["back"], o["origin"], o["destination"], watch["max_stops"])
                if s.get("real_rt") else search_url(s["day"], o["origin"], o["destination"], watch["max_stops"]))
        extra = []
        if s.get("real_rt") and s["base"].get("low"):
            extra.append(f"These dates over the past {s['base']['days']} days ({o['origin']}⇄{o['destination']}, "
                         f"round trip): lowest {money(s['base']['low'])}, typically {money(s['base']['median'])}.")
        elif s["base"].get("low"):
            extra.append(f"This day over the past {s['base']['days']} days ({o['origin']}→{o['destination']}): "
                         f"lowest {money(s['base']['low'])}, typically {money(s['base']['median'])}.")
        if s["nonstop"] and o["stops"]:
            extra.append(f"Nonstop that day from {money(s['nonstop'])}.")
        if o["destination"] != main_airport and s["main"]:
            extra.append(f"Into {place(main_airport)} that day from {money(s['main'])}.")
        home = [f"{day_str(d)} {money(p)} ({b['origin']}→{b['destination']}, {airline(b)}, {stops_word(b)})"
                for p, d, b in s["home"]]
        if home:
            extra.append("Cheapest ways home: " + "; ".join(home) + ".")
            extra.append(f"Round trip from {money(s['total'])} as two one-ways.")
        headline = (f"{day_str(s['day'])} → {day_str(s['back'])}: {money(s['price'])} round trip to "
                    f"{place(o['destination'])}" if s.get("real_rt")
                    else f"{day_str(s['day'])}: {money(s['price'])} one way to {place(o['destination'])}")
        text += [headline, flight_line(o), *("Why: " + r for r in s["reasons"]), *extra,
                 f"Google Flights: {link}", ""]
        html.append(
            f'<div style="{CARD}">'
            f'<div style="font-size:15px;font-weight:600">{escape(day_str(s["day"]))} '
            + (f'→ {escape(day_str(s["back"]))} ' if s.get("real_rt") else "")
            + f'to {escape(place(o["destination"]))}</div>'
            f'<div style="font-size:30px;font-weight:700;margin:2px 0">'
            f'{money(s["total"] if s.get("rt_only") else s["price"])} '
            f'<span style="font-size:14px;font-weight:400;color:#666">'
            f'{"round trip" if s.get("rt_only") else "one way"}</span></div>'
            f'<div>{escape(flight_line(o))}</div>'
            f'<div style="{GOOD};margin-top:6px">{"<br>".join("✔ " + escape(r) for r in s["reasons"])}</div>'
            + "".join(f'<div style="margin-top:6px">{escape(x)}</div>' for x in extra)
            + f'<div style="margin-top:12px"><a href="{escape(link)}" style="{BUTTON}">'
              f"Open in Google Flights</a></div></div>")
    rest = steals[MAX_CARDS:]
    if rest:
        line = "Also at steal prices: " + "; ".join(
            f"{day_str(s['day'])} {money(s['price'])} ({s['best']['origin']}→{s['best']['destination']})"
            for s in rest) + "."
        text += [line, ""]
        html.append(f"<p>{escape(line)}</p>")
    foot = f"Checked {local_str(now, tz)}. {FINE_PRINT}"
    if watch["email_settings"]:
        more_text, more_html = settings_block(watch, memory or {}, list(out_days), now)
        text += more_text + ["", foot]
        rows = [_section("Deal found" if len(steals) == 1 else f"{len(steals)} deals found", "".join(html[1:])),
                more_html,
                f'<tr><td style="padding:14px 22px 20px;color:{SOFT};font-size:12px;border-top:1px solid {LINE}">'
                f"{escape(foot)}</td></tr>"]
        return subject, "\n".join(text), _shell(watch, "Deal alert", rows)
    text.append(foot)
    html.append(f'<p style="{MUTED}">{escape(foot)}</p></div>')
    return subject, "\n".join(text), "".join(html)


def table_url(repo):
    return f"https://github.com/{repo}/blob/hyperwatch-data/latest.md" if repo else ""


def airline_scope(watch):
    if watch.get("airlines"):
        words = "only " + ", ".join(watch["airlines"])
    else:
        words = "any airline"
    if watch.get("avoid_airlines"):
        words += ", never " + ", ".join(watch["avoid_airlines"])
    return words


def scope_text(watch, out_days, back_days):
    which = "every day" if not watch["depart_days"] else "every " + "/".join(watch["depart_days"])
    home = f" on {'/'.join(watch['return_days'])}" if watch["return_days"] else ""
    lo, hi = watch["nights"]
    places = f"{'/'.join(watch['origins'])} to {'/'.join(watch['destinations'])}"
    return (f"It prices {which} from {day_str(out_days[0])} to {day_str(out_days[-1])} ({places}, {airline_scope(watch)}), "
            f"plus trips home{home} through {day_str(back_days[-1])}, for trips of {lo:g} to {hi:g} nights.")


def overview_email(kind, watch, memory, out_days, back_days, now, tz, repo):
    """kind "launch": the hello when a watch starts. kind "summary": where prices stand."""
    if watch["email_settings"]:
        return trip_email(kind, watch, memory, out_days, back_days, now, tz, repo)
    if kind == "launch":
        subject = f"✈️ Now watching: {watch['name']}"
        intro = (scope_text(watch, out_days, back_days)
                 + " You'll hear from it only when something is exceptionally cheap.")
    else:
        subject = f"✈️ Price check: {watch['name']}"
        intro = "Here's where prices stand right now. " + scope_text(watch, out_days, back_days)
    cheap = cheapest_days(memory, "out", out_days, now, count=5)
    trips = best_round_trips(watch, memory, out_days, now, count=3 if kind == "launch" else 6)
    text, html = [], [f'<div style="{FONT}">']
    if watch["note"]:
        text += [watch["note"], ""]
        html.append(f'<p style="background:#fff4d6;padding:10px 12px;border-radius:8px">{escape(watch["note"])}</p>')
    text += [intro, "", "Cheapest one-ways out right now:"]
    html += [f"<p>{escape(intro)}</p>",
             f'<div style="{CARD}"><div style="font-weight:600;margin-bottom:6px">'
             f"Cheapest one-ways out right now</div>"]
    for price, d, rec in cheap:
        base = baseline(rec)
        past = ""
        if base.get("low") and price < base["low"]:
            past = f" (its lowest in {base['days']} days; the previous low was {money(base['low'])})"
        elif base.get("low") and price == base["low"]:
            past = f" (ties its lowest of the past {base['days']} days)"
        elif base.get("low"):
            past = f" (lowest in the past {base['days']} days: {money(base['low'])})"
        text.append(f"  {day_str(d)}: {money(price)}{past} · {flight_line(rec['best'])}")
        html.append(f'<div style="margin:4px 0"><b>{escape(day_str(d))}: {money(price)}</b>{escape(past)}<br>'
                    f'<span style="{MUTED}">{escape(flight_line(rec["best"]))}</span></div>')
    html.append("</div>")
    if trips:
        text += ["", "Cheapest round trips right now:"]
        html.append(f'<div style="{CARD}"><div style="font-weight:600;margin-bottom:6px">'
                    f"Cheapest round trips right now</div>")
        for total, d_out, d_back, a, b in trips:
            nights = (d_back - d_out).days
            line = f"{day_str(d_out)} → {day_str(d_back)} ({nights} nights): {money(total)}"
            legs = (f"One round-trip ticket · out {a['origin']}→{a['destination']} {airline(a)}, {stops_word(a)}"
                    if b is None else
                    f"Two one-ways · out {money(a['price'])} {a['origin']}→{a['destination']} {airline(a)}, "
                    f"{stops_word(a)} · back {money(b['price'])} {b['origin']}→{b['destination']} {airline(b)}, "
                    f"{stops_word(b)}")
            text += ["  " + line, "    " + legs]
            html.append(f'<div style="margin:4px 0"><b>{escape(line)}</b><br>'
                        f'<span style="{MUTED}">{escape(legs)}</span></div>')
        html.append("</div>")
    if hidden_beyond(watch):
        h_text, h_html = skiplag_summary(watch, memory, out_days, now)
        text += ["", "Skiplag (hidden-city):"] + h_text
        html.append(f'<div style="{CARD}"><div style="font-weight:600;margin-bottom:6px">Skiplag (hidden-city)</div>'
                    f"{h_html}</div>")
    text += ["", "You'll get an alert for:"] + ["  - " + r for r in rules_text(watch)]
    html.append(f'<div style="{CARD}"><div style="font-weight:600;margin-bottom:6px">'
                f"You'll get an alert for</div>"
                + "".join(f'<div style="margin:4px 0">• {escape(r)}</div>' for r in rules_text(watch))
                + "</div>")
    foot = f"Sent {local_str(now, tz)}. {FINE_PRINT}"
    text += ["", foot]
    html.append(f'<p style="{MUTED}">{escape(foot)}')
    if repo:
        text.append(f"Every day's current price: {table_url(repo)}")
        html.append(f' <a href="{escape(table_url(repo))}">See every day\'s current price</a>.')
    html.append("</p></div>")
    return subject, "\n".join(text), "".join(html)


def plain_email(subject, paragraphs):
    html = f'<div style="{FONT}">' + "".join(f"<p>{escape(p)}</p>" for p in paragraphs) + "</div>"
    return subject, "\n\n".join(paragraphs), html


def latest_markdown(watches, state, now, tz):
    out = ["# Hyper Watch: latest prices", "", f"Updated {local_str(now, tz)}. Prices are one way, per person.", ""]
    today = now.astimezone(tz).date()
    for watch in watches:
        stage = phase(watch, today)
        if stage == "done":
            continue
        if stage == "early":
            out += [f"## {watch['name']}", "", f"Starts {day_str(watch['active_from'])}.", ""]
            continue
        if watch["paused"]:
            out += [f"## {watch['name']}", "", "Paused.", ""]
            continue
        memory = state.get("watches", {}).get(watch["id"], {})
        out_days, back_days = window_days(watch, today)
        out += [f"## {watch['name']}", ""]
        trips = best_round_trips(watch, memory, out_days, now, count=5)
        if trips:
            out += ["### Cheapest round trips", "",
                    "| Out | Back | Total | Out flight | Back flight |", "|---|---|---|---|---|"]
            for total, d_out, d_back, a, b in trips:
                out.append(f"| {day_str(d_out)} | {day_str(d_back)} | **{money(total)}** | "
                           + (f"{flight_line(a)} | one round-trip ticket |" if b is None else
                              f"{money(a['price'])} {flight_line(a)} | {money(b['price'])} {flight_line(b)} |"))
            out.append("")
        deals = hidden_deals(watch, memory, out_days, now) if hidden_beyond(watch) else []
        if deals:
            out += ["### Skiplag (hidden-city) tickets out", "", "| Out | Price | Saves | Flight |", "|---|---|---|---|"]
            out += [f"| {day_str(d['day'])} | **{money(d['best']['price'])}** | {money(d['save'])} | "
                    f"{hidden_line(d['best'])} |" for d in deals[:10]]
            out.append("")
        for direction, days, title in (("out", out_days, "One-way out, by day"),
                                       ("back", back_days, "One-way home, by day")):
            history = direction == "out"
            out += [f"### {title}", "",
                    "| Day | Lowest | Flight | Nonstop from |"
                    + (" Past 60 days: lowest | Past 60 days: typical |" if history else "") + " Checked |",
                    "|---|---|---|---|" + ("---|---|" if history else "") + "---|"]
            for d in days:
                rec = memory.get("days", {}).get(f"{direction}|{d.isoformat()}")
                blank = " | |" if history else ""
                if not rec or not rec.get("best"):
                    out.append(f"| {day_str(d)} | no price yet | | |{blank} |")
                    continue
                base = baseline(rec)
                past = (f" {money(base['low'])} | {money(base['median'])} |" if base.get("low") else blank) if history else ""
                checked = parse_iso(rec.get("checked"))
                when = checked.astimezone(tz).strftime("%b %d, %I:%M %p") if checked else ""
                nonstop = money(rec["nonstop"]) if rec.get("nonstop") else "–"
                out.append(f"| {day_str(d)} | **{money(rec['best']['price'])}** | {flight_line(rec['best'])} | "
                           f"{nonstop} |{past} {when} |")
            out.append("")
    return "\n".join(out) + "\n"


# ───────────────────────────── telling you ─────────────────────────────

def github_api(method, path, body=None):
    """Call this repo's GitHub API with the run's own token. -> the reply (parsed), or None"""
    token, repo = os.environ.get("GITHUB_TOKEN", ""), os.environ.get("GITHUB_REPOSITORY", "")
    if not (token and repo):
        raise RuntimeError("not running on GitHub")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}" + (f"/{path}" if path else ""), method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "hyperwatch"})
    with urllib.request.urlopen(req, timeout=20) as res:
        raw = res.read()
    return json.loads(raw) if raw.strip() else None


def smtp_settings():
    """-> (sender, password, recipients) when the email secrets are set, else None"""
    sender = os.environ.get("EMAIL_FROM", "").strip()
    password = "".join(os.environ.get("EMAIL_APP_PASSWORD", "").split())  # app passwords show with spaces
    to = [a.strip() for a in os.environ.get("EMAIL_TO", "").split(",") if a.strip()]
    return (sender, password, to) if sender and password and to else None


def watch_recipients(watch):
    """The addresses in this watch's own secret, or None to use EMAIL_TO."""
    name = watch.get("email_to_secret")
    if not name:
        return None
    to = [a.strip() for a in os.environ.get(name, "").split(",") if a.strip()]
    return to or None


def send_email(subject, text, html, to=None, in_reply_to=None):
    sender, password, default_to = smtp_settings()
    to = to or default_to
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["X-Hyper-Watch"] = "1"  # so the settings reader never mistakes our own mail for a reply
    if in_reply_to:
        msg["In-Reply-To"] = msg["References"] = in_reply_to
    msg["From"] = formataddr(("Flight Watch", sender))
    msg["To"] = ", ".join(to)
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    host = os.environ.get("SMTP_HOST", "").strip() or "smtp.gmail.com"
    chosen = os.environ.get("SMTP_PORT", "").strip()
    problem = None
    for port in ([int(chosen)] if chosen.isdigit() else [465, 587]):
        try:
            # 465 is encrypted from the first byte; 587 starts plain and upgrades (STARTTLS)
            server = smtplib.SMTP_SSL(host, port, timeout=30) if port == 465 else smtplib.SMTP(host, port, timeout=30)
            with server:
                if port != 465:
                    server.starttls()
                server.login(sender, password)
                server.send_message(msg)
            return
        except smtplib.SMTPAuthenticationError:
            raise  # a wrong password won't get better on another port
        except (smtplib.SMTPException, OSError) as e:
            problem = e
    raise problem


# ─────────────────────── skiplag (hidden-city) fares ───────────────────────
# A ticket to a city PAST your destination is sometimes cheaper than a ticket to the
# destination itself, even though it stops there. You'd fly the first part and leave
# the airport at the stop. Hyper Watch looks for these on trips out only (book the way
# home separately, as it already prices trips as two one-ways), on its own slower
# schedule shared by every watch, so the regular checks always come first. If Google
# starts turning more regular searches away, it searches for these less often, and
# stops for a while if that isn't enough. It never emails about any of that.

HIDDEN_BEYOND = {   # cities a ticket might continue to after stopping at the destination
    "MSP": ["FAR", "FSD", "BIS", "GFK", "RAP", "BIL", "BZN"],
    "SJU": ["STT", "STX", "SXM", "EIS", "ANU", "SKB"],
    "ICN": ["NRT", "KIX", "TPE", "BKK", "MNL", "SGN", "HAN"],
}
HIDDEN_FRESH_HOURS = 8
HIDDEN_MAX_EVERY = 12 * 60     # slowest it throttles down to before pausing
HIDDEN_PAUSE_HOURS = 12
THROTTLE_LOW, THROTTLE_OK = 0.85, 0.90   # share of regular searches that came back
THROTTLE_WINDOW = 6                       # checks averaged
THROTTLE_COOLDOWN = timedelta(hours=1)


def hidden_beyond(watch):
    if not watch["hidden_city"]:
        return []
    if watch["hidden_city_beyond"]:
        return watch["hidden_city_beyond"]
    return HIDDEN_BEYOND.get(watch["destinations"][0], [])


def hidden_options(payload, watch):
    """Tickets that stop at one of the watch's destinations on the way somewhere else.
    -> the cheapest one, described as the trip you'd actually fly (to the stop), or None"""
    found = []
    for o in options(payload):
        stops = o["via"]
        hit = next((i for i, a in enumerate(stops) if a in watch["destinations"]), None)
        if hit is None or hit > watch["max_stops"] or not airlines_ok(o, watch):
            continue
        leg = o["legs"][hit]
        found.append({**o, "ticket_to": o["destination"], "destination": stops[hit], "via": stops[:hit],
                      "stops": hit, "lands": leg["lands"], "next_day": leg["next_day"],
                      "minutes": sum(l["minutes"] for l in o["legs"][:hit + 1]), "hidden": True})
    return min(found, key=lambda o: (o["price"], o["stops"], o["minutes"]), default=None)


def hidden_due(watches, state, now, settings):
    """Every (watch, day) whose skiplag search is due, stalest first."""
    throttle = state.get("hidden_throttle", {})
    paused = parse_iso(throttle.get("paused_until"))
    if paused and now < paused:
        return []
    every = max(settings["hidden_every_minutes"], throttle.get("every", 0))
    due = []
    for watch in watches:
        if watch["paused"] or not hidden_beyond(watch):
            continue
        tz = settings["tz"]
        if phase(watch, now.astimezone(tz).date()) != "on":
            continue
        memory = state.get("watches", {}).get(watch["id"], {})
        out_days, _ = window_days(watch, now.astimezone(tz).date())
        for day in out_days:
            checked = parse_iso(memory.get("days", {}).get(f"hid|{day.isoformat()}", {}).get("checked"))
            age = float("inf") if checked is None else (now - checked).total_seconds() / 60
            if age >= every:
                due.append((-age, day, watch))
    due.sort(key=lambda x: (x[0], x[1]))
    return [(watch, day) for _, day, watch in due[:int(settings["hidden_max_per_run"])]]


def check_hidden(watches, state, now, settings, fetch):
    """This run's skiplag searches, all watches together. -> (came back, tried, {watch id: days checked})"""
    tasks = hidden_due(watches, state, now, settings)
    if not tasks:
        return 0, 0, {}
    deadline = time.monotonic() + settings["hidden_budget_seconds"]

    def one(task):
        watch, day = task
        tfs = one_way_tfs(day, watch["origins"], hidden_beyond(watch), watch["max_stops"] + 1)
        payload, problem = load_one(tfs, settings["tries"], fetch, deadline)
        if payload is None:
            return task, False, None
        try:
            return task, True, hidden_options(payload, watch)
        except Exception:
            return task, False, None

    ok, checked = 0, {}
    with ThreadPoolExecutor(max_workers=int(settings["workers"])) as pool:
        for (watch, day), loaded, best in pool.map(one, tasks):
            if not loaded:
                continue
            ok += 1
            memory = state.setdefault("watches", {}).setdefault(watch["id"], {})
            memory.setdefault("days", {})[f"hid|{day.isoformat()}"] = {"checked": iso(now), "best": best}
            checked.setdefault(watch["id"], set()).add(day)
    print(f"\nSkiplag: {ok} of {len(tasks)} searches came back")
    return ok, len(tasks), checked


def hidden_deals(watch, memory, out_days, now, only=None):
    """Days where a skiplag ticket beats that day's regular one-way out by the watch's margin.
    only: just these days (the ones checked in this run). Cheapest first."""
    deals = []
    for day in out_days:
        if only is not None and day not in only:
            continue
        hid = memory.get("days", {}).get(f"hid|{day.isoformat()}")
        reg = memory.get("days", {}).get(f"out|{day.isoformat()}")
        if not (fresh(hid, now, HIDDEN_FRESH_HOURS) and fresh(reg, now)):
            continue
        h, r = hid["best"], reg["best"]
        if h["price"] > r["price"] - watch["hidden_city_margin"]:
            continue
        home = ways_home(watch, memory, day, now)
        total = h["price"] + home[0][0] if home else None
        deals.append({"day": day, "best": h, "regular": r, "save": r["price"] - h["price"],
                      "home": home[:1], "total": total})
    return sorted(deals, key=lambda d: (d["total"] or d["best"]["price"], d["day"]))


def hidden_alert_worthy(watch, deal):
    cap = watch["steal_round_trip"]
    return not cap or (deal["total"] is not None and deal["total"] <= cap)


def hidden_is_news(memory, deal):
    prev = memory.get("hidden_alerts", {}).get(deal["day"].isoformat())
    return not prev or deal["best"]["price"] <= prev["price"] - max(10, 0.1 * prev["price"])


SKIPLAG_CATCHES = ("Skiplag catches: carry-on only (a checked bag goes on to the ticket's last city), "
                   "book it one way, never as part of a round trip, and don't add your airline account number "
                   "(airlines forbid this and can cancel miles). If the airline reroutes you through another "
                   "city, you'd miss your stop. On an international ticket you'd also have to be allowed to "
                   "leave at the stop.")


def hidden_line(o):
    lands = clock(o["lands"]) + (" next day" if o["next_day"] else "")
    return (f"{o['origin']} → {o['destination']} · {airline(o)} · {stops_str(o)} · {clock(o['leaves'])} → {lands}"
            f" · ticket continues to {place(o['ticket_to'])}")


def hidden_email(watch, deals, now, tz, memory, out_days):
    top = deals[0]
    o = top["best"]
    subject = (f"🚨 Skiplag fare {money(o['price'])}: {o['origin']}→{o['destination']} {day_str(top['day'])}, "
               f"{money(top['save'])} under the regular fare")
    text, cards = [watch["name"], ""], []
    for d in deals[:MAX_CARDS]:
        o, r = d["best"], d["regular"]
        link = search_url(d["day"], o["origin"], o["ticket_to"], watch["max_stops"] + 1)
        lines = [f"{day_str(d['day'])}: {money(o['price'])} one way to {place(o['destination'])} on a ticket to "
                 f"{place(o['ticket_to'])} ({money(d['save'])} under the regular {money(r['price'])})",
                 hidden_line(o), f"Book a one-way ticket to {o['ticket_to']} and leave the airport at "
                                 f"{o['destination']}."]
        if d["home"]:
            p, back_day, b = d["home"][0]
            lines.append(f"With the cheapest way home ({day_str(back_day)}, {money(p)}): {money(d['total'])} round trip.")
        text += lines + [f"Google Flights: {link}", ""]
        cards.append(
            f'<div style="{CARD}"><div style="font-size:15px;font-weight:600">{escape(day_str(d["day"]))} to '
            f'{escape(place(o["destination"]))}</div><div style="font-size:30px;font-weight:700;margin:2px 0">'
            f'{money(o["price"])} <span style="font-size:14px;font-weight:400;color:#666">one way, skiplag</span></div>'
            f'<div>{escape(hidden_line(o))}</div>'
            f'<div style="{GOOD};margin-top:6px">✔ {money(d["save"])} under the regular fare ({money(r["price"])})</div>'
            + "".join(f'<div style="margin-top:6px">{escape(x)}</div>' for x in lines[2:])
            + f'<div style="margin-top:12px"><a href="{escape(link)}" style="{BUTTON}">Open in Google Flights</a>'
              f"</div></div>")
    text += [SKIPLAG_CATCHES, ""]
    cards.append(f'<div style="background:#fff4d6;border-radius:8px;padding:10px 12px;font-size:13px">'
                 f"{escape(SKIPLAG_CATCHES)}</div>")
    foot = f"Checked {local_str(now, tz)}. {FINE_PRINT}"
    if watch["email_settings"]:
        more_text, more_html = settings_block(watch, memory, out_days, now)
        text += more_text + ["", foot]
        rows = [_section("Skiplag deal" if len(deals) == 1 else f"{len(deals)} skiplag deals", "".join(cards)),
                more_html, f'<tr><td style="padding:14px 22px 20px;color:{SOFT};font-size:12px;'
                           f'border-top:1px solid {LINE}">{escape(foot)}</td></tr>']
        return subject, "\n".join(text), _shell(watch, "Skiplag alert", rows)
    text.append(foot)
    return subject, "\n".join(text), (f'<div style="{FONT}"><p><b>{escape(watch["name"])}</b></p>' + "".join(cards)
                                       + f'<p style="{MUTED}">{escape(foot)}</p></div>')


def skiplag_summary(watch, memory, out_days, now):
    """-> (text lines, html) for the skiplag part of a "where prices stand" email."""
    deals = hidden_deals(watch, memory, out_days, now)[:3]
    if not deals:
        line = (f"No skiplag ticket is {money(watch['hidden_city_margin'])} or more under the regular fare right "
                f"now. You'll get an email when one is.")
        return ["  " + line], f'<div style="color:#5f6b7a">{escape(line)}</div>'
    text, html = [], []
    for d in deals:
        o = d["best"]
        line = (f"{day_str(d['day'])}: {money(o['price'])}, {money(d['save'])} under the regular "
                f"{money(d['regular']['price'])}")
        text += ["  " + line, "    " + hidden_line(o)]
        html.append(f'<div style="margin:4px 0"><b>{escape(line)}</b><br>'
                    f'<span style="color:#5f6b7a;font-size:13px">{escape(hidden_line(o))}</span></div>')
    text.append("  " + SKIPLAG_CATCHES)
    html.append(f'<div style="margin-top:6px;color:#5f6b7a;font-size:12px">{escape(SKIPLAG_CATCHES)}</div>')
    return text, "".join(html)


def send_hidden_alerts(watches, state, now, settings, checked, fetch):
    tz = settings["tz"]
    for watch in watches:
        days = checked.get(watch["id"])
        if not days:
            continue
        memory = state["watches"][watch["id"]]
        out_days, _ = window_days(watch, now.astimezone(tz).date())
        deals = [d for d in hidden_deals(watch, memory, out_days, now, only=days)
                 if hidden_alert_worthy(watch, d) and hidden_is_news(memory, d)]
        for d in deals:
            print(f"  ★ skiplag {day_str(d['day'])} {money(d['best']['price'])} "
                  f"({money(d['save'])} under the regular fare): {hidden_line(d['best'])}")
        if not deals:
            continue
        to = watch_recipients(watch) if watch["use_own_address"] else None
        if tell(*hidden_email(watch, deals, now, tz, memory, out_days), to=to):
            for d in deals:
                memory.setdefault("hidden_alerts", {})[d["day"].isoformat()] = {"price": d["best"]["price"],
                                                                                "at": iso(now)}


def throttle_hidden(state, ok, tried, h_ok, h_tried, now, settings):
    """Search for skiplag fares less often while Google turns more regular searches away."""
    t = state.setdefault("hidden_throttle", {})
    base = settings["hidden_every_minutes"]
    t.setdefault("every", base)
    if tried >= 5:
        t["recent"] = (t.get("recent", []) + [round(ok / tried, 3)])[-THROTTLE_WINDOW:]
    if h_tried:
        t["skiplag_recent"] = (t.get("skiplag_recent", []) + [round(h_ok / h_tried, 3)])[-THROTTLE_WINDOW:]
    recent = t.get("recent", [])
    if len(recent) < THROTTLE_WINDOW:
        return
    rate = sum(recent) / len(recent)
    changed = parse_iso(t.get("changed_at"))
    if changed and now - changed < THROTTLE_COOLDOWN:
        return
    note = None
    if rate < THROTTLE_LOW:
        if t["every"] < HIDDEN_MAX_EVERY:
            t["every"] = min(HIDDEN_MAX_EVERY, t["every"] * 2)
            note = f"regular searches at {rate:.0%}, skiplag now every {t['every'] // 60:g} h"
        elif not t.get("paused_until") or parse_iso(t["paused_until"]) < now:
            t["paused_until"] = iso(now + timedelta(hours=HIDDEN_PAUSE_HOURS))
            note = f"regular searches still at {rate:.0%}, skiplag paused for {HIDDEN_PAUSE_HOURS} h"
    elif rate >= THROTTLE_OK and (t["every"] > base or t.get("paused_until")):
        t.pop("paused_until", None)
        t["every"] = max(base, t["every"] // 2)
        note = f"regular searches back to {rate:.0%}, skiplag now every {t['every'] // 60:g} h"
    if note:
        t["changed_at"] = iso(now)
        t["log"] = (t.get("log", []) + [{"at": iso(now), "note": note}])[-20:]
        print(f"Skiplag pace: {note}")


# ─────────────────────────── settings by email ───────────────────────────
# On a watch with email_settings = true, whoever gets its emails can change it by
# replying (or writing to the address the alerts come from) with lines like
# "steal 850" or "airlines Korean Air, Asiana". Each check reads the mailbox the
# alerts are sent from (same Gmail app password, over IMAP), applies what it
# understood, saves it in state.json under "by_email", and answers with the
# watch's settings as they now stand. Only mail that Gmail itself verified as
# coming from one of the watch's own addresses (or EMAIL_TO) is acted on.

NAMED_PLACES = {"nyc": ["EWR", "JFK", "LGA"], "new york": ["EWR", "JFK", "LGA"],
                "seoul": ["ICN", "GMP"], "korea": ["ICN", "GMP"],
                "minneapolis": ["MSP"], "minnesota": ["MSP"], "twin cities": ["MSP"]}
OUR_SUBJECT_STARTS = ("✈️", "🚨", "✅", "⚠️", "⏸️", "ℹ️", "[TEST]")
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
SETTINGS_HELP = [
    ("steal 850", "alert me when a round trip is $850 or less (steal off to stop)"),
    ("one way steal 450", "alert me when a one-way out is $450 or less"),
    ("airlines Delta, United", "only watch these airlines (airlines any to undo)"),
    ("avoid Spirit", "never show this airline (avoid none to undo)"),
    ("dates Jan 21 to Jan 31", "the trip: the day out and the day back"),
    ("leave Jan 20 to Jan 22", "any day out in this range (return works the same way)"),
    ("from EWR, JFK", "home airports (to works the same way; city names like nyc work too)"),
    ("nonstop only", "or stops 1 to allow one stop"),
    ("max hours 20", "skip trips longer than this, each way"),
    ("drop alerts off", "turn off the unusual-drop alerts (on to turn back on)"),
    ("skiplag off", "stop looking for skiplag (hidden-city) tickets (on to turn back on)"),
    ("prices", "send me where prices stand right now"),
    ("pause", "stop checking and emailing (resume to start again)"),
    ("reset", "go back to the original settings"),
]


def _day_from(text, today, like=None):
    """"Jan 21", "January 21, 2027", "21 Jan", "1/21", "2027-01-21", or "22" after like=Jan 20.
    A date without a year is the next one on or after today."""
    t = text.strip().strip(".,").lower()
    t = re.sub(r"^(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+", "", t)
    try:
        return date.fromisoformat(t)
    except ValueError:
        pass
    year = None
    m = re.search(r",?\s*(20\d\d)$", t)
    if m:
        year, t = int(m.group(1)), t[:m.start()].strip()
    month = day = None
    if m := re.fullmatch(r"([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?", t):
        month, day = MONTHS.get(m.group(1)), int(m.group(2))
    elif m := re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3})[a-z]*", t):
        month, day = MONTHS.get(m.group(2)), int(m.group(1))
    elif m := re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", t):
        month, day = int(m.group(1)), int(m.group(2))
        if m.group(3):
            year = int(m.group(3)) + (2000 if len(m.group(3)) == 2 else 0)
    elif like and (m := re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?", t)):
        month, day, year = like.month, int(m.group(1)), year or like.year
    if not month:
        raise ValueError(f'"{text.strip()}" isn\'t a date I can read (try "Jan 21")')
    for y in ([year] if year else [today.year, today.year + 1]):
        try:
            d = date(y, month, day)
        except ValueError:
            raise ValueError(f'"{text.strip()}" isn\'t a real date') from None
        if year or d >= today:
            return d
    return d


def _range_from(text, today):
    parts = re.split(r"\s+(?:to|through|thru|until|till|and)\s+|\s*[–—]\s*|\s+-\s+|(?<=\d)-(?=\d|[a-z])", text.strip(),
                     maxsplit=1, flags=re.I)
    first = _day_from(parts[0], today)
    last = _day_from(parts[1], today, like=first) if len(parts) > 1 else first
    if last < first:
        raise ValueError(f'"{text.strip()}" ends before it starts')
    return first, last


def _airport_list(text):
    out = []
    for part in re.split(r"\s*(?:,|/|;|\band\b|\s)\s*", text.strip(), flags=re.I):
        if not part:
            continue
        if part.lower() in NAMED_PLACES:
            out += NAMED_PLACES[part.lower()]
        elif re.fullmatch(r"[A-Za-z]{3}", part):
            out.append(part.upper())
        else:
            raise ValueError(f'"{part}" isn\'t a 3-letter airport code')
    if not out:
        raise ValueError("no airports given")
    return list(dict.fromkeys(out))


def _airline_list(text):
    if text.strip().lower() in ("any", "all", "none", "clear", "off", "no preference"):
        return []
    return [a.strip().strip(".") for a in re.split(r"\s*(?:,|;|/|\band\b|\bor\b)\s*", text, flags=re.I) if a.strip(" .")]


def _dollars(text):
    m = re.fullmatch(r"\$?\s*([\d,]+)(?:\.\d\d)?(?:\s*dollars)?", text.strip())
    if not m:
        raise ValueError(f'"{text.strip()}" isn\'t a dollar amount like 850')
    return int(m.group(1).replace(",", ""))


def reply_lines(msg):
    """The lines someone typed in a reply: the plain-text part, stopping at the quoted email."""
    try:
        part = msg.get_body(preferencelist=("plain", "html"))
        body = part.get_content() if part else ""
        if part and part.get_content_type() == "text/html":
            body = re.sub(r"<(?:br|/p|/div)[^>]*>", "\n", body, flags=re.I)
            body = re.sub(r"<[^>]+>", "", body)
    except Exception:
        body = ""
    lines = []
    raw = body.replace("\r", "").split("\n")
    for i, line in enumerate(raw):
        s = line.strip()
        ahead = " ".join(x.strip() for x in raw[i:i + 3])
        if (s.startswith(">") or re.match(r"^-+\s*(?:original message|forwarded message)", s, re.I)
                or re.match(r"^(?:from|sent):\s", s, re.I)
                or (re.match(r"^on\s", s, re.I) and re.search(r"\bwrote:", ahead, re.I))
                or s in ("--", "-- ")):
            break
        if s:
            lines.append(s)
    return lines[:30]


def parse_settings(lines, today):
    """-> (changes {option: value}, flags {"prices", "reset", "show"}, lines not understood, problems)"""
    changes, flags, unknown, problems = {}, set(), [], []
    for original in lines:
        line = re.sub(r"^[\s\-*•·]+", "", original).strip().rstrip(".!")
        low = line.lower()
        m = None
        try:
            if re.fullmatch(r"(?:show |my |current )?(?:settings|options|help|menu|\?)", low):
                flags.add("show")
            elif re.fullmatch(r"(?:send )?(?:prices?|price check|summary|status|update|where (?:do )?prices stand)(?: now)?", low):
                flags.add("prices")
            elif re.fullmatch(r"reset(?: settings)?|(?:back to |use )?(?:the )?(?:defaults?|original settings)", low):
                flags.add("reset")
            elif re.fullmatch(r"pause(?: alerts| watching| emails)?|stop(?: alerts| watching| emails)?", low):
                changes["paused"] = True
            elif re.fullmatch(r"resume|unpause|restart|start(?: again)?|(?:turn )?(?:alerts )?(?:back )?on", low):
                changes["paused"] = False
            elif m := re.fullmatch(r"one[- ]?way steal(?: price)?(?: at| to| is|:|=)?\s*(.+)", low):
                changes["steal_one_way"] = None if m.group(1) in ("off", "none", "no") else _dollars(m.group(1))
            elif m := re.fullmatch(r"(?:round[- ]?trip )?steal(?: price)?(?: at| to| is|:|=)?\s*(.+)", low):
                changes["steal_round_trip"] = None if m.group(1) in ("off", "none", "no") else _dollars(m.group(1))
            elif m := re.fullmatch(r"(?:only |preferred |prefer )?airlines?(?: only)?\s*[:=]?\s+(.+)", line, re.I):
                changes["airlines"] = _airline_list(m.group(1))
            elif m := re.fullmatch(r"(?:avoid|skip|block|never)(?: airlines?)?\s*[:=]?\s+(.+)", line, re.I):
                changes["avoid_airlines"] = _airline_list(m.group(1))
            elif m := re.fullmatch(r"(?:dates?|trip|flights?)\s*[:=]?\s+(.+)", low):
                d_out, d_back = _range_from(m.group(1), today)
                if d_back == d_out:
                    raise ValueError("give the day out and the day back, like dates Jan 21 to Jan 31")
                changes["depart_between"], changes["return_between"] = [d_out.isoformat()] * 2, [d_back.isoformat()] * 2
            elif m := re.fullmatch(r"(?:leave|leaving|depart|departing|departure|out|go|going|outbound)"
                                   r"(?: on| between| dates?| days?)?\s*[:=]?\s+(.+)", low):
                changes["depart_between"] = [d.isoformat() for d in _range_from(m.group(1), today)]
            elif m := re.fullmatch(r"(?:return|returning|back|come back|coming back|home|inbound)"
                                   r"(?: on| between| dates?| days?)?\s*[:=]?\s+(.+)", low):
                changes["return_between"] = [d.isoformat() for d in _range_from(m.group(1), today)]
            elif m := re.fullmatch(r"(?:from|home airports?|origins?)\s*[:=]?\s+(.+)", low):
                changes["origins"] = _airport_list(m.group(1))
            elif m := re.fullmatch(r"(?:to|destinations?|going to)\s*[:=]?\s+(.+)", low):
                changes["destinations"] = _airport_list(m.group(1))
            elif m := re.fullmatch(r"(?:skip ?lag(?:ging)?|hidden[- ]city)(?: fares| search(?:es)?)?\s*[:=]?\s*(on|off)", low):
                changes["hidden_city"] = m.group(1) == "on"
            elif re.fullmatch(r"(?:nonstops?|direct)(?: only| flights only)?|no stops|0 stops", low):
                changes["max_stops"] = 0
            elif m := re.fullmatch(r"(?:max )?stops?\s*[:=]?\s*(\d)|(?:up to |max )?(\d) stops?(?: max)?", low):
                changes["max_stops"] = int(m.group(1) or m.group(2))
            elif m := re.fullmatch(r"(?:max(?:imum)? )?(?:hours|travel time|flight time|trip length)\s*[:=]?\s*(\d+)(?:\s*h(?:ours?|rs?)?)?"
                                   r"|max(?:imum)? (\d+)\s*h(?:ours?|rs?)?", low):
                changes["max_hours"] = int(m.group(1) or m.group(2))
            elif m := re.fullmatch(r"(?:price )?drop(?:s)?(?: alerts?)?\s*[:=]?\s*(on|off)", low):
                on = m.group(1) == "on"
                changes["under_60_day_low_percent"] = WATCH_DEFAULTS["under_60_day_low_percent"] if on else 0
                changes["sudden_drop_percent"] = WATCH_DEFAULTS["sudden_drop_percent"] if on else 0
            elif re.search(r"\d", low) or len(low.split()) <= 4:
                unknown.append(original.strip())
        except ValueError as e:
            problems.append(f"{original.strip()}: {e}")
    return changes, flags, unknown[:5], problems


def mail_is_genuine(msg, address, our_address):
    """Gmail's own verdict, from the Authentication-Results header it puts on top."""
    domain = address.rsplit("@", 1)[-1].lower()
    for header in msg.get_all("Authentication-Results") or []:
        h = str(header).lower()
        if not h.strip().startswith("mx.google.com"):
            continue  # anything else could have been written by the sender
        return bool(re.search(r"\bdmarc=pass\b.*header\.from=" + re.escape(domain) + r"\b", h, re.S)
                    or re.search(r"\bdkim=pass header\.i=@" + re.escape(domain) + r"\b", h))
    # no verdict at all: only mail that never left this mailbox (sent to itself)
    return address == our_address and not msg.get_all("Received")


def nights_for(depart, back):
    (d1, d2), (r1, r2) = depart, back
    lo, hi = max(1, (r1 - d2).days), (r2 - d1).days
    if hi < 1:
        raise ConfigError("the day back has to be after the day out")
    return [lo, max(lo, hi)]


def suggested_steal(watch, memory, out_days, now):
    """A round-trip price worth jumping on, from Google's last 60 days of prices for the
    cheapest trip right now: halfway between those days' lowest and the price that beat
    3 of every 4 of them, so only the cheapest stretch of days gets there.
    -> {"price", "typical", "low"} or None while the histories are still loading"""
    trips = best_round_trips(watch, memory, out_days, now, count=1)
    if not trips:
        return None
    _, d_out, d_back, _, home = trips[0]
    days = memory.get("days", {})
    if home is None:  # a real round-trip fare: use Google's round-trip history for those dates
        base = rt_baseline(days.get(f"rt|{d_out.isoformat()}|{d_back.isoformat()}"))
        if not base.get("p25"):
            return None
        return {"price": int((base["low"] + base["p25"]) / 2 // 10 * 10), "typical": base["median"],
                "low": base["low"], "now": trips[0][0], "out": d_out, "back": d_back}
    a, b = baseline(days.get(f"out|{d_out.isoformat()}")), baseline(days.get(f"back|{d_back.isoformat()}"))
    if not (a.get("p25") and b.get("p25")):
        return None
    low, quarter = a["low"] + b["low"], a["p25"] + b["p25"]
    return {"price": int((low + quarter) / 2 // 10 * 10), "typical": a["median"] + b["median"],
            "low": low, "now": trips[0][0], "out": d_out, "back": d_back}


def current_settings(watch):
    """The watch's settings as plain lines, for the email."""
    (d1, d2), (r1, r2) = watch["depart"], watch["back"]
    span = lambda a, b: day_str(a) if a == b else f"{day_str(a)} to {day_str(b)}"  # noqa: E731
    stops = "nonstop only" if watch["max_stops"] == 0 else f"up to {watch['max_stops']} stop" + (
        "s" if watch["max_stops"] > 1 else "")
    drops = watch["under_60_day_low_percent"] or watch["sudden_drop_percent"]
    return [
        f"Trip: out {span(d1, d2)}, back {span(r1, r2)}",
        f"Airports: from {', '.join(watch['origins'])} to {', '.join(watch['destinations'])}",
        "Steal price (round trip): " + (money(watch["steal_round_trip"]) if watch["steal_round_trip"] else "not set"),
        "Steal price (one way out): " + (money(watch["steal_one_way"]) if watch["steal_one_way"] else "not set"),
        f"Airlines: {airline_scope(watch)}",
        f"Stops: {stops}, at most {watch['max_hours']:g} hours each way",
        "Unusual-drop alerts: " + ("on" if drops else "off"),
        *(["Paused: yes, nothing is being checked"] if watch["paused"] else []),
    ]


# Look of the emails for watches with email_settings: built from tables with inline styles,
# which is what Gmail, Outlook and phone mail apps all draw the same way.
INK, SOFT, LINE, PANEL, ACCENT = "#1b1f24", "#5f6b7a", "#e6e9ee", "#f6f8fb", "#1a73e8"
PAGE = ("font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
        f"color:{INK};line-height:1.45;font-size:15px")
LABEL = f"font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:{SOFT};font-weight:600"


def _btn(label, href, primary=True):
    look = (f"background:{ACCENT};color:#ffffff;border:1px solid {ACCENT}" if primary
            else f"background:#ffffff;color:{ACCENT};border:1px solid #c6d8f7")
    return (f'<a href="{escape(href)}" style="display:inline-block;{look};text-decoration:none;'
            f'padding:9px 14px;border-radius:8px;font-weight:600;font-size:14px;margin:0 6px 8px 0">'
            f"{escape(label)}</a>")


def _section(title, inner):
    return (f'<tr><td style="padding:18px 22px 4px"><div style="{LABEL}">{escape(title)}</div></td></tr>'
            f'<tr><td style="padding:6px 22px 8px">{inner}</td></tr>')


def _shell(watch, kicker, rows):
    """One email: a coloured band with the watch's trip, then the sections."""
    (d1, d2), (r1, r2) = watch["depart"], watch["back"]
    span = lambda a, b: day_str(a) if a == b else f"{day_str(a)} – {day_str(b)}"  # noqa: E731
    trip = (f"{'/'.join(watch['origins'])} → {'/'.join(watch['destinations'])} · out {span(d1, d2)} · "
            f"back {span(r1, r2)}")
    return (f'<div style="background:#eef1f5;padding:16px 8px"><table role="presentation" width="100%" '
            f'cellpadding="0" cellspacing="0" style="max-width:600px;margin:0 auto;background:#ffffff;'
            f'border-radius:14px;overflow:hidden;border:1px solid {LINE};{PAGE}">'
            f'<tr><td style="background:#0f3d7a;padding:18px 22px;color:#ffffff">'
            f'<div style="font-size:12px;letter-spacing:.08em;text-transform:uppercase;opacity:.8">{escape(kicker)}</div>'
            f'<div style="font-size:21px;font-weight:700;margin-top:2px">{escape(watch["name"])}</div>'
            f'<div style="font-size:13px;opacity:.85;margin-top:4px">{escape(trip)}</div></td></tr>'
            + "".join(rows) + "</table></div>")


def _leg_html(label, o, day, watch):
    link = search_url(day, o["origin"], o["destination"], watch["max_stops"])
    lands = clock(o["lands"]) + (" +1" if o["next_day"] else "")
    return (f'<tr><td style="padding:8px 0;border-top:1px solid {LINE};vertical-align:top;width:58px;'
            f'color:{SOFT};font-size:13px">{escape(label)}</td>'
            f'<td style="padding:8px 0;border-top:1px solid {LINE}">'
            f'<div style="font-weight:600">{escape(day_str(day))} · {escape(o["origin"])} → {escape(o["destination"])}'
            f' · {money(o["price"])}</div>'
            f'<div style="color:{SOFT};font-size:13px">{escape(airline(o))} · {escape(stops_str(o))} · '
            f'{escape(clock(o["leaves"]))} → {escape(lands)} · {escape(length(o["minutes"]))}</div></td>'
            f'<td style="padding:8px 0;border-top:1px solid {LINE};text-align:right;vertical-align:middle">'
            f'<a href="{escape(link)}" style="color:{ACCENT};font-weight:600;font-size:13px;text-decoration:none">'
            f"View&nbsp;→</a></td></tr>")


def _rt_leg_html(o, d_out, d_back, watch):
    link = round_trip_url(d_out, d_back, o["origin"], o["destination"], watch["max_stops"])
    lands = clock(o["lands"]) + (" +1" if o["next_day"] else "")
    return (f'<tr><td style="padding:8px 0;border-top:1px solid {LINE};vertical-align:top;width:58px;'
            f'color:{SOFT};font-size:13px">Out</td>'
            f'<td style="padding:8px 0;border-top:1px solid {LINE}">'
            f'<div style="font-weight:600">{escape(day_str(d_out))} · {escape(o["origin"])} → {escape(o["destination"])}</div>'
            f'<div style="color:{SOFT};font-size:13px">{escape(airline(o))} · {escape(stops_str(o))} · '
            f'{escape(clock(o["leaves"]))} → {escape(lands)} · {escape(length(o["minutes"]))}</div></td>'
            f'<td rowspan="2" style="padding:8px 0;border-top:1px solid {LINE};text-align:right;vertical-align:middle">'
            f'<a href="{escape(link)}" style="color:{ACCENT};font-weight:600;font-size:13px;text-decoration:none">'
            f"View&nbsp;→</a></td></tr>"
            f'<tr><td style="padding:8px 0;border-top:1px solid {LINE};color:{SOFT};font-size:13px">Back</td>'
            f'<td style="padding:8px 0;border-top:1px solid {LINE}"><div style="font-weight:600">'
            f'{escape(day_str(d_back))} · {escape(o["destination"])} → {escape(o["origin"])}</div>'
            f'<div style="color:{SOFT};font-size:13px">Pick the flight home on Google Flights; '
            f"the price above includes it</div></td></tr>")


def _mailer(watch):
    smtp = smtp_settings()
    if not smtp:
        return None
    subject = quote(f"Settings: {watch['name']}")
    return lambda body: f"mailto:{smtp[0]}?subject={subject}&body={quote(body)}"  # noqa: E731


def _stats_html(tip, now_price):
    cells = [("Now", money(now_price), INK)]
    if tip:
        cells += [("60-day low", money(tip["low"]), "#0b7a34"), ("Typical", money(tip["typical"]), SOFT)]
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:10px">'
            "<tr>" + "".join(
                f'<td style="background:{PANEL};border-radius:10px;padding:10px 12px;width:33%">'
                f'<div style="{LABEL};font-size:11px">{escape(k)}</div>'
                f'<div style="font-size:18px;font-weight:700;color:{c}">{escape(v)}</div></td>'
                + ('<td style="width:8px"></td>' if i < len(cells) - 1 else "")
                for i, (k, v, c) in enumerate(cells)) + "</tr></table>")


def settings_block(watch, memory, out_days, now):
    """-> (text lines, html table rows) for the "steal price / quick actions / your settings" part."""
    mail = _mailer(watch)
    tip = suggested_steal(watch, memory, out_days, now) if out_days else None
    rows, text = [], []
    # steal price
    cap = watch["steal_round_trip"]
    if cap:
        now_line = f"You'll get an email when a round trip is {money(cap)} or less."
    elif watch["under_60_day_low_percent"] or watch["sudden_drop_percent"]:
        now_line = "Not set yet, so for now you'll only hear about unusual price drops."
    else:
        now_line = "Not set yet, so you won't get alerts until you pick one."
    tip_line = ""
    if tip:
        tip_line = (f"Suggested: {money(tip['price'])}. That's halfway between the 60-day low ({money(tip['low'])}) "
                    f"and a better-than-usual price, so it only triggers on a real deal.")
    elif out_days:
        tip_line = "A suggested price appears once 60 days of price history has loaded for both flights."
    inner = (f'<div style="font-size:26px;font-weight:700">{money(cap) if cap else "Not set"}'
             f'<span style="font-size:14px;font-weight:400;color:{SOFT}"> round trip</span></div>'
             f'<div style="margin-top:2px">{escape(now_line)}</div>'
             + (f'<div style="margin-top:8px;color:#0b7a34">{escape(tip_line)}</div>' if tip_line else ""))
    if mail:
        inner += '<div style="margin-top:12px">' + (
            _btn(f"Use {money(tip['price'])}", mail(f"steal {tip['price']}")) if tip and tip["price"] != cap else "") + _btn(
            "Pick my own price", mail(f"steal {cap or (tip['price'] if tip else '')}"), primary=not (tip and tip["price"] != cap)) + "</div>"
    rows.append(_section("Steal price", inner))
    text += ["", "STEAL PRICE: " + (money(cap) + " round trip" if cap else "not set"), now_line]
    if tip_line:
        text.append(tip_line)
    # quick actions
    if mail:
        acts = [("Send prices now", "prices"), ("Resume alerts" if watch["paused"] else "Pause alerts",
                                                "resume" if watch["paused"] else "pause")]
        acts.append(("Allow 1 stop", "stops 1") if watch["max_stops"] == 0 else ("Nonstop only", "nonstop only"))
        acts.append(("Turn drop alerts " + ("off" if watch["under_60_day_low_percent"] or watch["sudden_drop_percent"]
                                            else "on"),
                     "drop alerts " + ("off" if watch["under_60_day_low_percent"] or watch["sudden_drop_percent"] else "on")))
        rows.append(_section("Quick actions", "".join(_btn(l, mail(b), primary=False) for l, b in acts)))
    # settings table with a change link on each row
    (d1, d2), (r1, r2) = watch["depart"], watch["back"]
    span = lambda a, b: day_str(a) if a == b else f"{day_str(a)} – {day_str(b)}"  # noqa: E731
    short = lambda d: f"{d:%b} {d.day}"  # noqa: E731
    dates_cmd = (f"dates {short(d1)} to {short(r1)}" if d1 == d2 and r1 == r2
                 else f"leave {short(d1)} to {short(d2)}\nreturn {short(r1)} to {short(r2)}")
    drops = watch["under_60_day_low_percent"] or watch["sudden_drop_percent"]
    table = [
        ("Dates", f"Out {span(d1, d2)}, back {span(r1, r2)}", dates_cmd),
        ("Airports", f"{', '.join(watch['origins'])} → {', '.join(watch['destinations'])}",
         f"from {', '.join(watch['origins'])}\nto {', '.join(watch['destinations'])}"),
        ("Airlines", airline_scope(watch)[:1].upper() + airline_scope(watch)[1:],
         "airlines " + (", ".join(watch["airlines"]) if watch["airlines"] else "Delta, United")),
        ("Avoid", ", ".join(watch["avoid_airlines"]) or "Nothing", "avoid " + (", ".join(watch["avoid_airlines"]) or "")),
        ("Stops", "Nonstop only" if watch["max_stops"] == 0 else f"Up to {watch['max_stops']}",
         "nonstop only" if watch["max_stops"] else "stops 1"),
        ("Longest trip", f"{watch['max_hours']:g} hours each way", f"max hours {watch['max_hours']:g}"),
        ("One-way steal", money(watch["steal_one_way"]) if watch["steal_one_way"] else "Not set",
         f"one way steal {watch['steal_one_way'] or ''}"),
        ("Drop alerts", "On" if drops else "Off", "drop alerts " + ("off" if drops else "on")),
        ("Skiplag", "On" if hidden_beyond(watch) else "Off", "skiplag " + ("off" if watch["hidden_city"] else "on")),
        ("Status", "Paused" if watch["paused"] else "Watching", "resume" if watch["paused"] else "pause"),
    ]
    cells = "".join(
        f'<tr><td style="padding:8px 0;border-top:1px solid {LINE};color:{SOFT};font-size:13px;width:110px">{escape(k)}</td>'
        f'<td style="padding:8px 0;border-top:1px solid {LINE};font-weight:600">{escape(v)}</td>'
        f'<td style="padding:8px 0;border-top:1px solid {LINE};text-align:right">'
        + (f'<a href="{escape(mail(cmd))}" style="color:{ACCENT};font-size:13px;font-weight:600;text-decoration:none">'
           f"Change</a>" if mail else "") + "</td></tr>"
        for k, v, cmd in table)
    rows.append(_section("Your settings", '<table role="presentation" width="100%" cellpadding="0" '
                                         f'cellspacing="0">{cells}</table>'))
    text += ["", "YOUR SETTINGS"] + [f"  {k}: {v}" for k, v, _ in table]
    # how it works
    how = ("Every button and Change link opens a reply that's already written: edit it if you like and press "
           "send. You can also just reply with one setting per line. The next check, within about 5 minutes, "
           "uses it and answers with your updated settings.")
    cmds = "".join(f'<div style="margin:2px 0"><code style="background:{PANEL};padding:1px 5px;border-radius:4px;'
                   f'color:{INK}">{escape(c)}</code> <span style="color:{SOFT}">{escape(w)}</span></div>'
                   for c, w in SETTINGS_HELP)
    rows.append(_section("Changing things", f'<div style="color:{SOFT};font-size:13px;margin-bottom:8px">'
                                            f'{escape(how)}</div><div style="font-size:13px">{cmds}</div>'))
    text += ["", "CHANGING THINGS", how] + [f"  {c}  -> {w}" for c, w in SETTINGS_HELP]
    return text, "".join(rows)


def trip_email(kind, watch, memory, out_days, back_days, now, tz, repo):
    """The "now watching" and "price check" emails for watches with email_settings."""
    subject = (f"✈️ Now watching: {watch['name']}" if kind == "launch" else f"✈️ Price check: {watch['name']}")
    trips = best_round_trips(watch, memory, out_days, now, count=4)
    tip = suggested_steal(watch, memory, out_days, now)
    rows, text = [], [watch["name"], ""]
    if watch["note"]:
        rows.append(f'<tr><td style="padding:14px 22px 0"><div style="background:#fff4d6;padding:10px 12px;'
                    f'border-radius:8px">{escape(watch["note"])}</div></td></tr>')
        text += [watch["note"], ""]
    intro = ("I'm checking every few minutes and will email you only when a fare is a real deal."
             if kind == "launch" else "Here's where prices stand right now.")
    rows.append(f'<tr><td style="padding:16px 22px 0;color:{SOFT}">{escape(intro)}</td></tr>')
    text.append(intro)
    if trips:
        total, d_out, d_back, a, b = trips[0]
        hero = (f'<div style="font-size:34px;font-weight:800;letter-spacing:-.01em">{money(total)}'
                f'<span style="font-size:14px;font-weight:500;color:{SOFT}"> round trip, per person</span></div>'
                f'<div style="color:{SOFT};font-size:13px">{(d_back - d_out).days} nights · '
                + ("one round-trip ticket" if b is None else "booked as two one-ways") + '</div>'
                f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:10px">'
                + (_rt_leg_html(a, d_out, d_back, watch) if b is None
                   else _leg_html("Out", a, d_out, watch) + _leg_html("Back", b, d_back, watch)) + '</table>'
                + _stats_html(tip, total))
        rows.append(_section("Cheapest right now", hero))
        if b is None:
            text += ["", f"CHEAPEST RIGHT NOW: {money(total)} round trip ({(d_back - d_out).days} nights, one ticket)",
                     f"  Out  {day_str(d_out)}: {flight_line(a)}", f"  Back {day_str(d_back)}"]
        else:
            text += ["", f"CHEAPEST RIGHT NOW: {money(total)} round trip ({(d_back - d_out).days} nights, two one-ways)",
                     f"  Out  {day_str(d_out)}: {money(a['price'])} {flight_line(a)}",
                     f"  Back {day_str(d_back)}: {money(b['price'])} {flight_line(b)}"]
        if tip:
            text.append(f"  60-day low {money(tip['low'])}, typical {money(tip['typical'])}")
        if len(trips) > 1:
            more = "".join(
                f'<tr><td style="padding:7px 0;border-top:1px solid {LINE}">{escape(day_str(o))} → {escape(day_str(r))}'
                f' <span style="color:{SOFT};font-size:13px">({escape(airline(x))}'
                f'{"" if y is None else " / " + escape(airline(y))})</span></td>'
                f'<td style="padding:7px 0;border-top:1px solid {LINE};text-align:right;font-weight:700">{money(t)}</td></tr>'
                for t, o, r, x, y in trips[1:])
            rows.append(_section("Other dates", f'<table role="presentation" width="100%" cellpadding="0" '
                                                f'cellspacing="0">{more}</table>'))
            text += ["", "OTHER DATES"] + [f"  {day_str(o)} → {day_str(r)}: {money(t)}" for t, o, r, _, _ in trips[1:]]
    else:
        rows.append(_section("Cheapest right now", "<div>Prices are still loading.</div>"))
    if hidden_beyond(watch):
        h_text, h_html = skiplag_summary(watch, memory, out_days, now)
        rows.append(_section("Skiplag (hidden-city)", h_html))
        text += ["", "SKIPLAG (HIDDEN-CITY)"] + h_text
    more_text, more_html = settings_block(watch, memory, out_days, now)
    rows.append(more_html)
    text += more_text
    foot = f"Sent {local_str(now, tz)}. {FINE_PRINT}"
    rows.append(f'<tr><td style="padding:14px 22px 20px;color:{SOFT};font-size:12px;border-top:1px solid {LINE}">'
                f'{escape(foot)}' + (f' <a href="{escape(table_url(repo))}" style="color:{ACCENT}">Every day\'s price</a>.'
                                     if repo else "") + "</td></tr>")
    text += ["", foot]
    kicker = "Now watching" if kind == "launch" else "Price check"
    return subject, "\n".join(text), _shell(watch, kicker, rows)


def answer_settings_mail(watch, state, now, settings, to, msg_id, said, problems, unknown, notes=()):
    """The reply after a settings email: what changed, then where everything stands."""
    memory = state.get("watches", {}).get(watch["id"], {})
    out_days, _ = window_days(watch, now.astimezone(settings["tz"]).date())
    if problems:
        title = f"⚠️ Some of that didn't work: {watch['name']}"
    elif said:
        title = f"✅ Settings updated: {watch['name']}"
    else:
        title = f"ℹ️ Your settings: {watch['name']}"
    paras = []
    if said:
        paras.append("Changed: " + "; ".join(said) + ". The next check, within about 5 minutes, uses them.")
    for p in problems:
        paras.append("Couldn't use " + p)
    if unknown:
        paras.append("I didn't understand: " + "; ".join(f'"{u}"' for u in unknown) + ".")
    paras += list(notes)
    if not (said or problems or unknown):
        paras.append("Here's how this watch is set up.")
    text_lines, block = settings_block(watch, memory, out_days, now)
    text = "\n\n".join(paras) + "\n" + "\n".join(text_lines)
    lead = "".join(f'<div style="margin:0 0 8px">{escape(p)}</div>' for p in paras)
    tone = "#fdecea" if problems else ("#e8f5ec" if said else PANEL)
    html = _shell(watch, "Your settings", [
        f'<tr><td style="padding:16px 22px 0"><div style="background:{tone};border-radius:10px;padding:12px 14px">'
        f"{lead}</div></td></tr>", block])
    send_email(title, text, html, to=[to], in_reply_to=msg_id)


def describe(changes):
    words = []
    for key, value in changes.items():
        if key == "steal_round_trip":
            words.append(f"round-trip steal price {money(value)}" if value else "round-trip steal price off")
        elif key == "steal_one_way":
            words.append(f"one-way steal price {money(value)}" if value else "one-way steal price off")
        elif key == "airlines":
            words.append("airlines: only " + ", ".join(value) if value else "airlines: any")
        elif key == "avoid_airlines":
            words.append("never: " + ", ".join(value) if value else "no airlines avoided")
        elif key in ("depart_between", "return_between"):
            a, b = (date.fromisoformat(x) for x in value)
            words.append(("out " if key == "depart_between" else "back ") + (day_str(a) if a == b else f"{day_str(a)} to {day_str(b)}"))
        elif key in ("origins", "destinations"):
            words.append(("from " if key == "origins" else "to ") + ", ".join(value))
        elif key == "max_stops":
            words.append("nonstop only" if value == 0 else f"up to {value} stop" + ("s" if value > 1 else ""))
        elif key == "max_hours":
            words.append(f"at most {value} hours each way")
        elif key == "under_60_day_low_percent":
            words.append("unusual-drop alerts " + ("on" if value else "off"))
        elif key == "paused":
            words.append("paused" if value else "resumed")
        elif key == "hidden_city":
            words.append("skiplag search " + ("on" if value else "off"))
    return words


def check_tracked_mail(watches, state, now, settings):
    """Google Flights' Track prices emails in the EMAIL_FROM mailbox -> steal emails, under
    each watch's own rules. -> how many fares were read"""
    import tracked_prices as tp
    smtp = smtp_settings()
    if not (settings.get("tracked_prices_mail") and smtp):
        return 0
    sender, password, _ = smtp
    today = now.astimezone(settings["tz"]).date()
    live = [w for w in watches if phase(w, today) == "on" and not w["paused"]]
    try:
        box = imaplib.IMAP4_SSL(os.environ.get("IMAP_HOST", "").strip() or "imap.gmail.com", 993, timeout=30)
        box.login(sender, password)
    except Exception as e:
        print(f"! Couldn't open the mailbox for Track prices emails ({type(e).__name__}: {str(e)[:150]})")
        return 0
    read = 0
    try:
        box.select("INBOX")
        since = (now - timedelta(days=3)).strftime("%d-%b-%Y")
        _, found = box.search(None, "UNSEEN", "SINCE", since, "FROM", tp.GOOGLE_SENDERS[0])
        for num in (found[0].split() if found and found[0] else [])[-25:]:
            _, parts = box.fetch(num, "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            if not raw:
                continue
            box.store(num, "+FLAGS", "\\Seen")
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            if not tp.from_google(msg, mail_is_genuine):
                print("! A Track prices email failed Gmail's sender check; ignored")
                continue
            fares = tp.fares_in(tp.html_of(msg))
            read += len(fares)
            print(f"Track prices email: {len(fares)} fare(s) read")
            for watch in live:
                alert_tracked(watch, tp.steals(fares, watch, today), state, now)
    except Exception as e:
        traceback.print_exc()
        print(f"! Track prices emails: {type(e).__name__}: {str(e)[:150]}")
    finally:
        with contextlib.suppress(Exception):
            box.logout()
    return read


def alert_tracked(watch, found, state, now):
    """One email per watch for new steals from Track prices emails. A trip is emailed again
    only if it gets at least $10 cheaper."""
    if not found:
        return
    sent = state.setdefault("tracked_alerts", {}).setdefault(watch["id"], {})
    new = [f for f in found if f"{f['out']}|{f['back']}" not in sent
           or f["price"] <= sent[f"{f['out']}|{f['back']}"] - 10]
    if not new:
        return
    lines = [f"{money(f['price'])} round trip: {day_str(f['out'])} to {day_str(f['back'])}, "
             f"{'/'.join(f['from'])} → {'/'.join(f['to'])}" for f in new[:8]]
    subject = f"🚨 Steal: {watch['name']} from {money(new[0]['price'])} round trip"
    text = "\n".join([f"Under your {money(watch['steal_round_trip'])} round-trip steal price, "
                      "from Google Flights' own price tracking email:", ""] + lines)
    html = (f"<p>Under your {money(watch['steal_round_trip'])} round-trip steal price, from Google "
            "Flights' own price tracking email:</p><ul>" + "".join(f"<li>{escape(l)}</li>" for l in lines) + "</ul>")
    if tell(subject, text, html, watch_recipients(watch) if watch.get("use_own_address") else None):
        for f in new:
            sent[f"{f['out']}|{f['back']}"] = f["price"]
    sent_cut = now.astimezone(timezone.utc).date().isoformat()
    for k in [k for k in sent if k.split("|")[0] <= sent_cut]:
        del sent[k]


def check_settings_mail(watches, state, now, settings):
    """Read new settings emails and apply them. -> ids of watches asked to send prices now"""
    able = [w for w in watches if w["email_settings"]]
    smtp = smtp_settings()
    if not (able and smtp):
        return set()
    sender, password, default_to = smtp
    wanted_prices = set()
    try:
        box = imaplib.IMAP4_SSL(os.environ.get("IMAP_HOST", "").strip() or "imap.gmail.com", 993, timeout=30)
        box.login(sender, password)
    except Exception as e:
        print(f"! Couldn't open the mailbox for settings emails ({type(e).__name__}: {str(e)[:150]})")
        return set()
    try:
        box.select("INBOX")
        since = (now - timedelta(days=3)).strftime("%d-%b-%Y")
        _, found = box.search(None, "UNSEEN", "SINCE", since)
        for num in (found[0].split() if found and found[0] else [])[-25:]:
            _, parts = box.fetch(num, "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
            if not raw:
                continue
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            address = parseaddr(str(msg.get("From", "")))[1].strip().lower()
            subject = str(msg.get("Subject", "")).strip()
            if msg.get("X-Hyper-Watch") or (subject.startswith(OUR_SUBJECT_STARTS)):
                continue  # one of our own emails
            def allowed(w):
                return address in {a.lower() for a in (watch_recipients(w) or []) + default_to}
            mine = [w for w in able if allowed(w)]
            if not mine:
                continue  # not from anyone a watch writes to: leave it alone
            box.store(num, "+FLAGS", "\\Seen")
            if not mail_is_genuine(msg, address, sender.lower()):
                print("! A settings email failed Gmail's sender check; ignored")
                continue
            flat = re.sub(r"\W+", " ", subject.lower())
            named = [w for w in mine if re.sub(r"\W+", " ", w["name"].lower()).strip() in flat]
            if len(named) == 1 or len(mine) == 1:
                watch = (named or mine)[0]
            else:
                send_email("ℹ️ Which watch?", "Reply to an email from the watch you want to change, so I know "
                           "which one you mean: " + "; ".join(w["name"] for w in mine) + ".",
                           "<p>Reply to an email from the watch you want to change, so I know which one you mean: "
                           + escape("; ".join(w["name"] for w in mine)) + ".</p>", to=[address],
                           in_reply_to=str(msg.get("Message-ID", "")) or None)
                continue
            handle_settings_mail(watch, reply_lines(msg), state, now, settings, address,
                                 str(msg.get("Message-ID", "")) or None, wanted_prices)
    except Exception as e:
        traceback.print_exc()
        print(f"! Settings emails: {type(e).__name__}: {str(e)[:150]}")
    finally:
        with contextlib.suppress(Exception):
            box.logout()
    return wanted_prices


def handle_settings_mail(watch, lines, state, now, settings, address, msg_id, wanted_prices):
    today = now.astimezone(settings["tz"]).date()
    changes, flags, unknown, problems = parse_settings(lines, today)
    store = state.setdefault("by_email", {})
    before = {} if "reset" in flags else dict(store.get(watch["id"], {}))
    candidate = {**before, **changes}
    said = (["back to the original settings"] if "reset" in flags else []) + describe(changes)
    if "depart_between" in candidate or "return_between" in candidate:
        dep = [date.fromisoformat(x) for x in candidate["depart_between"]] if "depart_between" in candidate else list(watch["depart"])
        ret = [date.fromisoformat(x) for x in candidate["return_between"]] if "return_between" in candidate else list(watch["back"])
        try:
            if any(not today < d <= today + timedelta(days=330) for d in dep + ret):
                raise ConfigError("Google Flights only shows flights from tomorrow to about 11 months ahead")
            candidate["nights"] = nights_for(dep, ret)
        except ConfigError as e:
            problems.append(f"those dates: {e}")
            candidate = before
            said = []
    try:
        _, checked = load_config(overrides={watch["id"]: candidate}, strict=True)
        updated = next(w for w in checked if w["id"] == watch["id"])
    except ConfigError as e:
        problems.append(f"that change: {str(e).split(': ', 1)[-1]}")
        updated, said = watch, []
    else:
        if candidate:
            store[watch["id"]] = candidate
        else:
            store.pop(watch["id"], None)
        if said:
            log = state.setdefault("by_email_log", [])
            log.append({"at": iso(now), "watch": watch["id"], "changed": said})
            del log[:-30]
            print(f"✉️ Settings changed by email for {watch['name']}: {'; '.join(said)}")
    notes = []
    if "prices" in flags:
        wanted_prices.add(watch["id"])
        notes.append("Where prices stand right now is on its way in a separate email.")
    try:
        answer_settings_mail(updated, state, now, settings, address, msg_id, said, problems, unknown, notes)
        print(f"📧 Answered a settings email for {watch['name']}")
    except Exception as e:
        print(f"✗ Couldn't answer the settings email ({type(e).__name__}: {str(e)[:150]})")


def to_markdown(text):
    """The plain-text version of an email, tidied for a GitHub issue."""
    lines = []
    for line in text.split("\n"):
        label, _, link = line.partition(": http")
        if link and label in ("Google Flights", "Every day's current price"):
            words = "Open in Google Flights" if label == "Google Flights" else "See every day's current price"
            lines.append(f"[{words}](http{link})")
        else:
            lines.append(line.replace("$", "\\$"))  # GitHub would read $...$ as math
    return "\n".join(lines)


def open_issue(subject, body):
    """GitHub emails new issues to the repo's owner; assigning it to them makes sure of it."""
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    try:
        github_api("POST", "issues", {"title": subject, "body": body, "assignees": [owner] if owner else []})
    except urllib.error.HTTPError as e:
        if e.code != 422:
            raise
        github_api("POST", "issues", {"title": subject, "body": body})


def tell(subject, text, html, to=None):
    """Reach you: by email when the email secrets are set, otherwise (or if email fails)
    by opening a GitHub issue, which GitHub emails to you. `to` overrides EMAIL_TO."""
    if smtp_settings():
        try:
            send_email(subject, text, html, to)
            print(f"📧 Sent{' (to its own address)' if to else ''}: {subject}")
            return True
        except Exception as e:
            print(f"✗ Email failed ({type(e).__name__}: {str(e)[:200]}). Opening a GitHub issue instead.")
    try:
        open_issue(subject, to_markdown(text))
        print(f"📝 Opened a GitHub issue (GitHub emails it to you): {subject}")
        return True
    except Exception as e:
        print(f"✗ Couldn't open a GitHub issue: {e}")
        return False


def switch_off():
    try:
        github_api("PUT", f"actions/workflows/{WORKFLOW_FILE}/disable")
        print("Schedule switched off.")
    except Exception as e:
        print(f"! Couldn't switch the schedule off ({e}).")


PAUSE_ENVIRONMENT = "pause"  # the GitHub environment whose wait timer spaces the checks out


def pause_problem():
    """Why this repo can't pause between checks, "" when it can, or None when GitHub wouldn't say.
    The pause is the wait timer on the job's GitHub environment. Free accounts only get wait
    timers on public repositories, and without one the loop would run back to back."""
    try:
        if github_api("GET", "")["private"]:
            return "this repository is private, so GitHub ignores the wait timer"
        rules = github_api("GET", f"environments/{PAUSE_ENVIRONMENT}").get("protection_rules") or []
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return f'there is no "{PAUSE_ENVIRONMENT}" environment in this repository\'s settings'
        return None
    except Exception:
        return None
    minutes = max((r.get("wait_timer") or 0 for r in rules if r.get("type") == "wait_timer"), default=0)
    return "" if minutes >= 1 else f'the "{PAUSE_ENVIRONMENT}" environment has no wait timer'


def start_next():
    """Line up the next check. Used where the workflow pauses between checks by itself (see
    the workflow file): each run starts its successor, so the pace doesn't depend on GitHub's
    scheduler. The newest unfinished run always carries the loop on, so this run only starts
    a successor when nothing newer is already waiting."""
    mode = os.environ.get("HYPERWATCH_CHAIN", "").strip().lower()
    if mode not in ("once", "forever"):
        print("Not lining up another check (chain is off).")
        return 0
    state = load_state()
    now = utc_now()
    if state.get("finished") or state.get("capped") == now.strftime("%Y-%m"):
        print("The watch is over or paused, so no further check is lined up.")
        return 0
    me = int(os.environ.get("GITHUB_RUN_ID", "0") or 0)
    try:
        runs = github_api("GET", f"actions/workflows/{WORKFLOW_FILE}/runs?per_page=30")["workflow_runs"]
    except Exception as e:
        print(f"! Couldn't list runs ({e}); lining up the next check anyway.")
        runs = []
    newer = sorted(r["id"] for r in runs if r["status"] != "completed" and r["id"] > me)
    if newer:
        print(f"A newer check is already lined up (run {newer[-1]}); it carries on from here.")
        return 0
    if mode == "forever":
        # Never loop without a real pause: that would run checks back to back.
        why = pause_problem()
        if why:
            print(f"✗ Not lining up another check: {why}.")
            return 0
        recent = [r for r in runs if (parse_iso(r.get("run_started_at")) or now) > now - timedelta(minutes=10)]
        if len(recent) >= 6:
            print(f"✗ Not lining up another check: {len(recent)} checks started in the last 10 minutes, "
                  f"so the pause between them isn't working.")
            return 0
    body = {"ref": os.environ.get("GITHUB_REF_NAME", "") or "main",
            "inputs": {"chain": "forever" if mode == "forever" else "off"}}
    for attempt in range(1, 6):
        try:
            github_api("POST", f"actions/workflows/{WORKFLOW_FILE}/dispatches", body)
            print("Next check lined up.")
            return 0
        except Exception as e:
            print(f"! Couldn't line up the next check (try {attempt} of 5): {e}")
            time.sleep(3 * attempt)
    print("✗ Gave up. The backup schedule will restart the loop.")
    return 0


# ───────────────────────────── main ─────────────────────────────

def print_table(watch, memory, out_days, back_days, now):
    for direction, days in (("out", out_days), ("back", back_days)):
        print(f"  --- one-way {'out' if direction == 'out' else 'home'} ---")
        for d in days:
            rec = memory.get("days", {}).get(f"{direction}|{d.isoformat()}")
            if not rec:
                print(f"    {day_str(d)}: not loaded")
            elif not rec.get("best"):
                print(f"    {day_str(d)}: no flights listed")
            else:
                base = baseline(rec)
                past = (f"60d low {money(base['low'])} p25 {money(base['p25'])} med {money(base['median'])} "
                        f"usual {base['usual']}" if base.get("low") else "no history")
                nonstop = f"nonstop {money(rec['nonstop'])}" if rec.get("nonstop") else "no nonstop listed"
                print(f"    {day_str(d)}: {money(rec['best']['price'])} · {flight_line(rec['best'])} | "
                      f"{nonstop}" + (f" | {past}" if direction == "out" else ""))


def run_watch(watch, settings, state, now, dry_run, fetch=fetch_payload, summary_now=False):
    """-> (searches that came back, searches tried, whether this watch is over)"""
    tz = settings["tz"]
    live_to = watch_recipients(watch) if watch["use_own_address"] else None
    say = lambda subject, text, html, to=live_to: tell(subject, text, html, to=to)  # noqa: E731
    today = now.astimezone(tz).date()
    stage = phase(watch, today)
    if stage != "on":
        print(f"\n{watch['name']}: " + (f"starts {day_str(watch['active_from'])}" if stage == "early"
                                        else f"ended {day_str(watch['active_until'])}"))
        return 0, 0, stage == "done"
    if watch["paused"]:
        print(f"\n{watch['name']}: paused by email (reply \"resume\" to start it again)")
        return 0, 0, False
    memory = state.setdefault("watches", {}).setdefault(watch["id"], {})
    forget_past(memory, today)
    tasks, out_days, back_days = plan(watch, memory, today, now, settings)
    print(f"\n{watch['name']}: {len(out_days)} days out, {len(back_days)} days home; "
          f"{len(tasks)} searches this run")
    if not out_days:
        print("  Every travel day in this watch has passed.")
        if not memory.get("ended") and not dry_run and say(*plain_email(
                f"✈️ Finished watching: {watch['name']}",
                [f'Every travel day in "{watch["name"]}" has now passed, so this watch has stopped.'])):
            memory["ended"] = iso(now)
        return 0, 0, True

    started = time.monotonic()
    deadline = started + settings["budget_seconds"]
    results = sweep(tasks, watch, settings, fetch, deadline)
    ok = remember(memory, results, now)
    read, due = refresh_baselines(watch, memory, out_days, now, settings, fetch, deadline,
                                  back_days if watch["email_settings"] else ())
    pairs = rt_pairs(watch, out_days, back_days)
    rt_priced, rt_missed = check_round_trips(watch, memory, pairs, now, settings, fetch, deadline) if pairs else (set(), [])
    just_checked = {f"{d}|{day.isoformat()}" for (d, day), summary, _ in results if summary is not None}
    problems = {}
    for _, summary, problem in results:
        if summary is None:
            problems[problem] = problems.get(problem, 0) + 1
    print(f"  {ok} of {len(tasks)} searches came back"
          + (f", plus {read} of {due} price histories" if due else "") + f", in {time.monotonic() - started:.0f}s"
          + ("" if not problems else " | missed: " + "; ".join(f"{n}× {p}" for p, n in problems.items())))

    if dry_run:
        print_table(watch, memory, out_days, back_days, now)
    for price, d, rec in cheapest_days(memory, "out", out_days, now, count=5):
        print(f"    {day_str(d)}: {money(price)} · {flight_line(rec['best'])}")
    if pairs:
        print(f"  Round-trip tickets: {len(rt_priced)} priced"
              + ("" if not rt_missed else f", {len(rt_missed)} missed ({rt_missed[0]})"))
    for total, d_out, d_back, _, b in best_round_trips(watch, memory, out_days, now):
        print(f"    round trip {day_str(d_out)} → {day_str(d_back)}: {money(total)}"
              + (" (one ticket)" if b is None else " (two one-ways)"))

    steals = find_steals(watch, memory, out_days, now, just_checked) + find_rt_steals(watch, memory, now, rt_priced)
    news = [s for s in steals if is_news(memory, s)]
    for s in steals:
        tag = "NEW" if s in news else "already alerted"
        print(f"  ★ {day_str(s['day'])} {money(s['price'])} ({tag}): {'; '.join(s['reasons'])}")
    if dry_run:
        return ok, len(tasks), False

    covered = coverage(memory, (("out", out_days), ("back", back_days)), now)
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not memory.get("launched") and covered >= 0.85 and read >= 0.8 * due:
        if say(*overview_email("launch", watch, memory, out_days, back_days, now, tz, repo)):
            memory["launched"] = iso(now)
    if watch["send_test"] and memory.get("test_sent") != watch["send_test"] and covered >= 0.85:
        test_to = watch_recipients(watch) if watch["test_to_own_address"] else live_to
        if watch["test_to_own_address"] and not test_to:
            print(f"! The test for {watch['name']} should go to {watch['email_to_secret']}, but that secret is empty")
        else:
            subject, text, html = overview_email("launch", watch, memory, out_days, back_days, now, tz, repo)
            if say(f"[TEST] {subject}", text, html, to=test_to):
                memory["test_sent"] = watch["send_test"]
    sent = memory.setdefault("summaries", [])
    wanted = [m.strftime("%Y-%m-%d %H:%M") for m in watch["summary_at"] if m <= now < m + timedelta(hours=12)]
    wanted = [stamp for stamp in wanted if stamp not in sent]
    if (wanted or summary_now) and covered >= 0.85:
        if say(*overview_email("summary", watch, memory, out_days, back_days, now, tz, repo)):
            sent.extend(wanted)

    confirmed = []
    for s in news[:MAX_CARDS + 4]:
        seen_again = still_there(s, watch, settings, fetch)
        if seen_again is False:
            print(f"  ✗ {day_str(s['day'])} {money(s['price'])} was gone on a second look; not alerting")
        else:
            confirmed.append(s)
    if confirmed and say(*steal_email(watch, confirmed, now, tz, memory, out_days)):
        for s in confirmed:
            memory.setdefault("alerts", {})[s["day"].isoformat()] = {
                "price": s["price"], "total": s["total"], "at": iso(now)}
    return ok, len(tasks), False


def check_health(state, ok, tried, now, tz):
    """Keep track of runs where Google withheld most results. No email: you asked not to get
    trouble or all-clear notes, since Google turns GitHub's servers away on and off and the
    watch recovers by itself. The streak still shows in the run log and in the saved memory."""
    health = state.setdefault("health", {})
    if tried and ok < 0.5 * tried:
        health["bad_runs"] = health.get("bad_runs", 0) + 1
        health.setdefault("bad_since", iso(now))
        print(f"Few prices came back ({health['bad_runs']} check(s) in a row since "
              f"{local_str(parse_iso(health['bad_since']) or now, tz)}). No email is sent for this.")
    elif tried:
        if health.get("bad_runs"):
            print("Prices are coming back again.")
        state["health"] = {}


MAJOR_BLOCK_HOURS = 3      # a "major block": over this long ...
MAJOR_BLOCK_SHARE = 0.5    # ... fewer than half the searches came back with prices
MAJOR_BLOCK_MIN_HOURS = 1  # after a restart, an hour of checks is enough to call it


def write_health(state, ok, tried, now, watches, paused_until=None):
    """health.json on the hyperwatch-data branch: is Google letting the watch see prices?
    major_block is true when, over the last 3 hours of checks, fewer than half the searches
    came back priced. Mark asked to hear about that in his chat, never by email."""
    log = [e for e in state.get("health_log", [])
           if (parse_iso(e["at"]) or now) > now - timedelta(hours=MAJOR_BLOCK_HOURS)]
    if tried:
        log.append({"at": iso(now), "searches": tried, "priced": ok})
    state["health_log"] = log
    searches, priced = sum(e["searches"] for e in log), sum(e["priced"] for e in log)
    share = priced / searches if searches else None
    span = (now - parse_iso(log[0]["at"])).total_seconds() / 3600 if log else 0
    major = bool(share is not None and share < MAJOR_BLOCK_SHARE and span >= MAJOR_BLOCK_MIN_HOURS - 0.1)
    if paused_until:  # a planned pause is not a block, and the block log starts fresh after it
        log, state["health_log"], major, share, searches, priced, span = [], [], False, None, 0, 0, 0
    block = state.setdefault("major_block", {})
    if paused_until and block.get("since"):
        block["ended"] = iso(now)
        block.pop("since", None)
    if major and not block.get("since"):
        block["since"] = iso(parse_iso(log[0]["at"]) or now)
    elif not major and share is not None and share >= MAJOR_BLOCK_SHARE:
        if block.get("since"):
            block["ended"] = iso(now)
        block.pop("since", None)
    per_watch = {}
    for w in watches:
        days = state.get("watches", {}).get(w["id"], {}).get("days", {})
        stamps = [r["checked"] for k, r in days.items() if not k.startswith("hid|") and r.get("best") and r.get("checked")]
        per_watch[w["name"]] = {"last_priced": max(stamps) if stamps else None, "paused": bool(w["paused"])}
    health = {
        "updated": iso(now),
        "this_check": {"searches": tried, "priced": ok},
        "last_3_hours": {"checks": len(log), "hours_of_checks": round(span, 2), "searches": searches,
                         "priced": priced, "priced_share": round(share, 3) if share is not None else None},
        "paused": bool(paused_until),
        "paused_until": iso(paused_until) if paused_until else None,
        "major_block": major,
        "major_block_since": block.get("since"),
        "last_block_ended": block.get("ended"),
        "rule": "major_block = fewer than half of searches priced over the last 3 hours of checks "
                "(judged once at least 1 hour of checks is logged)",
        "watches": per_watch,
    }
    try:
        DATA_DIR.mkdir(exist_ok=True)
        HEALTH_PATH.write_text(json.dumps(health, indent=1) + "\n", encoding="utf-8")
    except OSError as e:
        print(f"! Couldn't write health.json ({e})")


def over_monthly_cap(state, settings, now):
    """Count this month's runs; past the cap, pause the schedule so the other watchers that
    share your free GitHub minutes keep running."""
    month = now.strftime("%Y-%m")
    count = state.get("runs", {}).get(month, 0) + 1
    state["runs"] = {month: count}
    if not settings["monthly_run_cap"] or count <= settings["monthly_run_cap"]:
        return False
    print(f"Run {count} this month is over the cap of {settings['monthly_run_cap']:g}; pausing the schedule.")
    if state.get("capped") != month and tell(*plain_email(
            "⏸️ Hyper Watch paused itself for the rest of the month",
            [f"It has run {count - 1} times this month, which is the limit set to protect your free "
             f"GitHub minutes (your other watchers share them).",
             "To start it again: open the repo on GitHub, click Actions, click Hyper Watch on the left, "
             "then click Enable workflow. Or ask Claude."])):
        state["capped"] = month
    return True


def report_problem(text, dry_run):
    """Email a problem once (not on every run). -> exit code"""
    print(f"✗ {text}")
    if dry_run:
        return 1
    state = load_state()
    if state.get("problem") != text:
        if not tell(*plain_email("⚠️ Hyper Watch hit a problem and needs a look",
                                 [text, "It can't check prices until this is fixed. Ask Claude to take a look."])):
            return 1
        state["problem"] = text
        save_state(state)
    return 0


def run(args, fetch, now):
    try:
        settings, watches = load_config()
    except ConfigError as e:
        return report_problem(f"hyperwatch.toml problem: {e}", args.dry_run)

    now = now or utc_now()
    state = load_state()
    state.pop("problem", None)
    print(f"Hyper Watch ({local_str(now, settings['tz'])})")
    if not args.dry_run and over_monthly_cap(state, settings, now):
        save_state(state)
        switch_off()
        return 0

    asked = set()
    if not args.dry_run:
        asked = check_settings_mail(watches, state, now, settings)
    try:
        settings, watches = load_config(overrides=state.get("by_email"))
    except ConfigError as e:
        return report_problem(f"hyperwatch.toml problem: {e}", args.dry_run)

    if not args.dry_run:
        check_tracked_mail(watches, state, now, settings)
    if not settings.get("google_searches", True) and not args.dry_run:
        print("Google searches are off (google_searches = false); only Track prices emails are read.")
        write_health(state, 0, 0, now, watches, paused_until=now)
        state["last_run"] = iso(now)
        save_state(state)
        return 0
    resume = settings["paused_until_utc"]
    if resume and now < resume and not args.dry_run:
        print(f"Paused until {local_str(resume, settings['tz'])}: no Google searches before then.")
        state["sleeping_until"] = iso(resume)
        state["paused_until"] = iso(resume)
        write_health(state, 0, 0, now, watches, paused_until=resume)
        state["last_run"] = iso(now)
        save_state(state)
        return 0
    state.pop("paused_until", None)
    every = settings["check_every_minutes"]
    last = parse_iso(state.get("last_search_at"))
    if every and last and now < last + timedelta(minutes=every) and not args.dry_run and not args.summary_now:
        nxt = last + timedelta(minutes=every)
        print(f"Next search at {local_str(nxt, settings['tz'])} (one check every {every:g} minutes).")
        state["sleeping_until"] = iso(nxt)
        write_health(state, 0, 0, now, watches)
        save_state(state)
        return 0
    state.pop("sleeping_until", None)
    state["last_search_at"] = iso(now)

    ok = tried = 0
    all_over = True
    for watch in watches:
        w_ok, w_tried, over = run_watch(watch, settings, state, now, args.dry_run, fetch,
                                        args.summary_now or watch["id"] in asked)
        ok, tried, all_over = ok + w_ok, tried + w_tried, all_over and over
    h_ok, h_tried, checked = check_hidden(watches, state, now, settings, fetch)
    if args.dry_run:
        for watch in watches:
            memory = state.get("watches", {}).get(watch["id"], {})
            out_days, _ = window_days(watch, now.astimezone(settings["tz"]).date())
            for d in hidden_deals(watch, memory, out_days, now)[:3]:
                print(f"  skiplag {watch['name']} {day_str(d['day'])}: {money(d['best']['price'])} "
                      f"({money(d['save'])} under) {hidden_line(d['best'])}")
        print("\n(dry run: no email sent, nothing saved)")
        return 0
    send_hidden_alerts(watches, state, now, settings, checked, fetch)
    throttle_hidden(state, ok, tried, h_ok, h_tried, now, settings)

    for gone in set(state.get("watches", {})) - {w["id"] for w in watches}:
        del state["watches"][gone]  # a renamed or removed watch
    check_health(state, ok, tried, now, settings["tz"])
    write_health(state, ok, tried, now, watches)
    state["last_run"] = iso(now)
    state["finished"] = all_over
    save_state(state)
    LATEST_PATH.write_text(latest_markdown(watches, state, now, settings["tz"]), encoding="utf-8")
    if all_over:
        switch_off()
    return 0


def main(argv=None, fetch=fetch_payload, now=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="Price every day in a travel window; email the steals.")
    ap.add_argument("--dry-run", action="store_true", help="search and print only")
    ap.add_argument("--summary-now", action="store_true", help="also send the 'where prices stand' email")
    ap.add_argument("--test-notification", action="store_true",
                    help="send a test message the way alerts are sent, then stop")
    ap.add_argument("--next", action="store_true", help="line up the next check (the workflow calls this)")
    args = ap.parse_args(argv)
    try:
        if args.next:
            return start_next()
        if args.test_notification:
            return 0 if tell(*plain_email(
                "[TEST] Hyper Watch can reach you",
                ["This is a test from Hyper Watch. If you're reading it, real alerts will reach you "
                 "the same way."])) else 1
        return run(args, fetch, now)
    except Exception as e:
        traceback.print_exc()
        return report_problem(f"Unexpected error: {type(e).__name__}: {str(e)[:200]}", args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
