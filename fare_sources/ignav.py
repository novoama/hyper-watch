"""Ignav (ignav.com) as a fare source. Needs IGNAV_API_KEY (an email-verified account).
Docs: ignav.com/docs and the OpenAPI spec at ignav.com/api/openapi.json.

One sweep per watch: for the New York metro code, each destination and trip length, one
"cheapest-dates" request covers up to 31 departure days (round trip, max stops applied).
Those rows name no airport, so they count toward the priced share but never alert alone.
Only date pairs at or under the steal price (plus the EWR margin) are then priced in
detail with a "round-trip" request, which gives airline, airports and stops."""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import date, timedelta

BASE = "https://ignav.com/api"
NYC = {"EWR", "JFK", "LGA"}


def _post(path, body, key, opener=None):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"X-Api-Key": key, "Content-Type": "application/json",
                                          "Accept": "application/json"})
    with (opener or urllib.request.urlopen)(req, timeout=30) as res:
        return json.loads(res.read().decode())


def _ranges(days):
    """Split sorted days into runs of at most 31 consecutive dates (one request each)."""
    out, start = [], None
    for d in sorted(days):
        if start is None or (d - start).days >= 31:
            out.append([d, d])
            start = d
        else:
            out[-1][1] = d
    return out


def plan(watch, pairs):
    """-> [(origin, destination, stay, start, end)] cheapest-dates requests for these pairs."""
    stays = {}
    for out, back in pairs:
        stays.setdefault((back - out).days, set()).add(out)
    reqs = []
    # Ignav takes metro codes: all three New York airports in one request when the watch uses them
    homes = ["NYC"] if set(watch["origins"]) <= NYC else watch["origins"]
    for origin in homes:
        for dest in watch["destinations"]:
            for stay, outs in sorted(stays.items()):
                for start, end in _ranges(outs):
                    reqs.append((origin, dest, stay, start, end))
    return reqs


def _money(price):
    if isinstance(price, dict):
        if price.get("currency", "USD") != "USD":
            return None
        price = price.get("amount")
    try:
        return int(round(float(price)))
    except (TypeError, ValueError):
        return None


def parse_cheapest(resp, origin, dest, stay):
    """cheapest-dates response -> fares (no airline or stops in this response)."""
    fares = []
    for row in (resp or {}).get("dates") or []:
        price = _money(row.get("price"))
        if price is None or row.get("status") == "no_price":
            continue
        try:
            out = date.fromisoformat(row["departure_date"])
            back = date.fromisoformat(row.get("return_date") or (out + timedelta(days=stay)).isoformat())
        except (KeyError, ValueError, TypeError):
            continue
        fares.append({"price": price, "out": out, "back": back, "from": [] if origin == "NYC" else [origin], "to": [dest],
                      "stops": None, "airline": None, "source": "ignav"})
    return fares


def parse_round_trip(resp):
    """round-trip response -> fares with airports, airline and stops from the segments."""
    fares = []
    for it in (resp or {}).get("itineraries") or []:
        price = _money(it.get("price"))
        legs = [it.get("outbound"), it.get("inbound")]
        if price is None or not all(isinstance(l, dict) and l.get("segments") for l in legs):
            continue
        try:
            o, i = legs
            fares.append({
                "price": price,
                "out": date.fromisoformat(o["segments"][0]["departure_time_local"][:10]),
                "back": date.fromisoformat(i["segments"][0]["departure_time_local"][:10]),
                "from": [o["segments"][0]["departure_airport"]],
                "to": [o["segments"][-1]["arrival_airport"]],
                "stops": max(len(o["segments"]), len(i["segments"])) - 1,
                "airline": o.get("carrier"),
                "source": "ignav",
            })
        except (KeyError, ValueError, TypeError, IndexError):
            continue
    return fares


def sweep(watch, pairs, key=None, post=None, limit=None):
    """-> (fares, requests made, problems). post(path, body) is swappable for tests."""
    key = key or os.environ.get("IGNAV_API_KEY", "").strip()
    post = post or (lambda path, body: _post(path, body, key))
    wanted = set(pairs)
    fares, made, problems = [], 0, []
    for origin, dest, stay, start, end in plan(watch, pairs):
        body = {"origin": origin, "destination": dest, "stay_days": stay, "adults": 1,
                "departure_date_range": {"start": start.isoformat(), "end": end.isoformat()},
                "max_stops": watch["max_stops"], "cabin_class": "economy", "market": "US"}
        try:
            made += 1
            fares += [f for f in parse_cheapest(post("/fares/cheapest-dates", body), origin, dest, stay)
                      if (f["out"], f["back"]) in wanted]
        except Exception as e:
            problems.append(f"{type(e).__name__}: {str(e)[:100]}")
    cap = (limit or watch.get("steal_round_trip") or 0) + watch.get("prefer_margin", 50)
    detail = sorted({((f["from"] or ["NYC"])[0], f["to"][0], f["out"], f["back"]) for f in fares if f["price"] <= cap})
    for origin, dest, out, back in detail:
        body = {"origin": origin, "destination": dest, "departure_date": out.isoformat(),
                "return_date": back.isoformat(), "adults": 1, "max_stops": watch["max_stops"], "market": "US"}
        try:
            made += 1
            fares += parse_round_trip(post("/fares/round-trip", body))
        except Exception as e:
            problems.append(f"{type(e).__name__}: {str(e)[:100]}")
    return fares, made, problems
