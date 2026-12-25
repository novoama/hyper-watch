"""Hyper Watch's second fare source: Google Flights' own "Track prices" emails.

Google lets you track a route ("Any dates") or a trip in Google Flights, and emails the
account that tracks it when prices move. Those emails are Google's own fares, sent to you
on purpose, so reading them is allowed in a way that loading Google's pages from GitHub is
not. Hyper Watch reads them from its own mailbox (the EMAIL_FROM Gmail), picks out each
fare from the links in the email, and applies your watch rules: round trips only, your
dates and weekdays, your airports, EWR first, and your steal price. Only fares that pass
become a steal email.

Set it up once: sign in to Google Flights with the EMAIL_FROM Gmail account, search each
route (for example Newark to San Juan, nonstop if you like), turn on Track prices and
pick Any dates. Then set tracked_prices_mail = true in [settings].
"""
from __future__ import annotations

import base64
import re
from datetime import date
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlparse

GOOGLE_SENDERS = ("noreply-travel@google.com",)


# ---- the trip inside a Google Flights link -----------------------------------------------

def _varint(buf, i):
    shift = value = 0
    while True:
        b = buf[i]
        i += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, i
        shift += 7


def _fields(buf):
    """Protobuf wire format -> [(field, value)], value bytes for length-delimited fields."""
    out, i = [], 0
    while i < len(buf):
        key, i = _varint(buf, i)
        field, kind = key >> 3, key & 7
        if kind == 0:
            value, i = _varint(buf, i)
        elif kind == 2:
            n, i = _varint(buf, i)
            value, i = buf[i:i + n], i + n
        elif kind == 5:
            value, i = buf[i:i + 4], i + 4
        elif kind == 1:
            value, i = buf[i:i + 8], i + 8
        else:
            raise ValueError("unknown wire type")
        out.append((field, value))
    return out


def _airport(raw):
    for f, v in _fields(raw):
        if f == 2 and isinstance(v, bytes) and re.fullmatch(rb"[A-Z]{3}", v):
            return v.decode()
    return None


def decode_tfs(tfs):
    """A Google Flights tfs value -> {"legs": [{"day", "from", "to", "max_stops"}], "round_trip"}
    or None when it isn't one. Same layout Hyper Watch uses to build its own searches."""
    try:
        t = tfs.strip().replace("-", "+").replace("_", "/").replace(" ", "+")
        raw = base64.b64decode(t + "=" * (-len(t) % 4))
        legs, trip = [], None
        for field, value in _fields(raw):
            if field == 3 and isinstance(value, bytes):
                leg = {"day": None, "from": [], "to": [], "max_stops": None}
                for f, v in _fields(value):
                    if f == 2 and isinstance(v, bytes):
                        leg["day"] = date.fromisoformat(v.decode())
                    elif f == 5 and isinstance(v, int):
                        leg["max_stops"] = v
                    elif f == 13 and isinstance(v, bytes):
                        leg["from"].append(_airport(v))
                    elif f == 14 and isinstance(v, bytes):
                        leg["to"].append(_airport(v))
                leg["from"] = [a for a in leg["from"] if a]
                leg["to"] = [a for a in leg["to"] if a]
                if leg["day"] and leg["from"] and leg["to"]:
                    legs.append(leg)
            elif field == 19 and isinstance(value, int):
                trip = value
        if not legs:
            return None
        return {"legs": legs, "round_trip": trip == 1 or (trip is None and len(legs) == 2)}
    except Exception:
        return None


def _tfs_of(href):
    """The tfs in a Google Flights link, also when the email wraps it in a google.com/url redirect."""
    for _ in range(3):
        u = urlparse(href)
        q = parse_qs(u.query)
        if u.netloc.endswith("google.com") and u.path.startswith("/travel/flights") and q.get("tfs"):
            return q["tfs"][0]
        nxt = (q.get("q") or q.get("url") or q.get("u") or [None])[0]
        if not nxt:
            return None
        href = unquote(nxt)
    return None


# ---- fares in an email --------------------------------------------------------------------

PRICE = re.compile(r"(?<![\w.])\$\s?(\d{1,2},\d{3}|\d{2,5})(?:\.\d\d)?(?!\d)")


# "dropped by $40", "save $40", "$40 less": the size of a change, not a fare
CHANGE_BEFORE = re.compile(r"(?:\bby|\bsave[sd]?|\bdown|\bdrop(?:ped)?(?: of)?|\boff|\bless than|\bunder|"
                           r"\bup|\brose|\bincrease[sd]?(?: of)?)\s*$", re.I)
CHANGE_AFTER = re.compile(r"^\s*(?:less|lower|cheaper|more|higher|off|drop|decrease|increase)\b", re.I)


def fare_prices(text):
    """Dollar amounts in a fare card that are fares, not the size of a change."""
    found = []
    for m in PRICE.finditer(text):
        if CHANGE_BEFORE.search(text[max(0, m.start() - 20):m.start()]) or CHANGE_AFTER.search(text[m.end():m.end() + 15]):
            continue
        value = int(m.group(1).replace(",", ""))
        if 15 <= value < 20000:
            found.append(value)
    return found


class _Links(HTMLParser):
    """Collects each Google Flights link with the text inside it."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.links = [], []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.stack.append([dict(attrs).get("href") or "", []])

    def handle_endtag(self, tag):
        if tag == "a" and self.stack:
            href, text = self.stack.pop()
            self.links.append((href, " ".join(text)))
            if self.stack:
                self.stack[-1][1].extend(text)

    def handle_data(self, data):
        if self.stack:
            self.stack[-1][1].append(data)


def fares_in(html):
    """Every fare in a Track prices email: one per Google Flights link whose own text shows
    a price. -> [{"price", "out", "back", "from", "to", "max_stops", "text"}] (back None for one-way)"""
    p = _Links()
    p.feed(html or "")
    found, seen = [], set()
    for href, text in p.links:
        tfs = _tfs_of(href)
        trip = decode_tfs(tfs) if tfs else None
        prices = fare_prices(text)
        if not (trip and prices):
            continue
        legs = trip["legs"]
        fare = {"price": min(prices), "out": legs[0]["day"],
                "back": legs[1]["day"] if trip["round_trip"] and len(legs) > 1 else None,
                "from": legs[0]["from"], "to": legs[0]["to"], "max_stops": legs[0]["max_stops"],
                "text": re.sub(r"\s+", " ", text).strip()[:160]}
        key = (fare["price"], fare["out"], fare["back"], tuple(fare["from"]), tuple(fare["to"]))
        if key not in seen:
            seen.add(key)
            found.append(fare)
    return found


def from_google(msg, genuine):
    """True for a Track prices email that Gmail checked really came from Google."""
    from email.utils import parseaddr
    address = parseaddr(str(msg.get("From", "")))[1].strip().lower()
    return address in GOOGLE_SENDERS and genuine(msg, address, "")


def html_of(msg):
    part = msg.get_body(preferencelist=("html",)) if hasattr(msg, "get_body") else None
    return part.get_content() if part is not None else ""


# ---- your watch rules ---------------------------------------------------------------------

def _on_days(day, allowed):
    return not allowed or day.strftime("%a") in allowed


def fits(fare, watch):
    """Does this fare match the watch's trip (round trip, its dates, weekdays, trip length,
    airports and stops)? Price rules come after, in steals()."""
    if fare["back"] is None:
        return False
    d1, d2 = watch["depart"]
    r1, r2 = watch["back"]
    lo, hi = (int(n) for n in watch["nights"])
    nights = (fare["back"] - fare["out"]).days
    return (d1 <= fare["out"] <= d2 and r1 <= fare["back"] <= r2 and lo <= nights <= hi
            and _on_days(fare["out"], watch.get("depart_days")) and _on_days(fare["back"], watch.get("return_days"))
            and set(fare["from"]) <= set(watch["origins"]) and set(fare["to"]) <= set(watch["destinations"])
            and (fare["max_stops"] is None or fare["max_stops"] <= watch["max_stops"]))


def steals(fares, watch, today):
    """Fares worth an email under the watch's steal_round_trip, EWR first: a trip that
    doesn't use the preferred airport only counts if it's prefer_margin cheaper than the
    cheapest one that does (for the same dates, among the fares seen)."""
    limit = watch.get("steal_round_trip")
    if not limit:
        return []
    ok = [f for f in fares if fits(f, watch) and f["out"] > today and f["price"] <= limit]
    pref = watch.get("prefer_airport")
    out = []
    for f in ok:
        if pref and pref not in f["from"]:
            same = [g["price"] for g in fares if fits(g, watch) and pref in g["from"]
                    and (g["out"], g["back"]) == (f["out"], f["back"])]
            if same and f["price"] > min(same) - watch.get("prefer_margin", 50):
                continue
        out.append(f)
    return sorted(out, key=lambda f: (f["price"], f["out"]))
