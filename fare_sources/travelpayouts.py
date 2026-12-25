"""Travelpayouts / Aviasales Data API as a fare source. Needs TRAVELPAYOUTS_TOKEN (a free
partner account). Docs: support.travelpayouts.com/hc/en-us/articles/203956163.
Free, but these are prices that Aviasales users found in the last 48 hours (cached), not a
live search: a date pair nobody searched has no price. One request per destination and
month pair, from the NYC city code, round trip, sorted by price.
Field names follow the v3 prices_for_dates docs; check them against the first live answer."""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from datetime import date

URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"


def _get(params, token, opener=None):
    req = urllib.request.Request(URL + "?" + urllib.parse.urlencode(params),
                                 headers={"X-Access-Token": token, "Accept": "application/json"})
    with (opener or urllib.request.urlopen)(req, timeout=30) as res:
        return json.loads(res.read().decode())


def plan(watch, pairs):
    months = sorted({(o.strftime("%Y-%m"), b.strftime("%Y-%m")) for o, b in pairs})
    return [(dest, mo, mb) for dest in watch["destinations"] for mo, mb in months]


def parse(resp, currency="usd"):
    if not (resp or {}).get("success", True) or str((resp or {}).get("currency", currency)).lower() != currency:
        return []
    fares = []
    for row in (resp or {}).get("data") or []:
        try:
            if not row.get("return_at"):
                continue
            stops = max(int(row.get("transfers") or 0), int(row.get("return_transfers") or 0))
            fares.append({
                "price": int(round(float(row["price"]))),
                "out": date.fromisoformat(row["departure_at"][:10]),
                "back": date.fromisoformat(row["return_at"][:10]),
                "from": [row.get("origin_airport") or row.get("origin")],
                "to": [row.get("destination_airport") or row.get("destination")],
                "stops": stops,
                "airline": row.get("airline"),
                "source": "travelpayouts",
            })
        except (KeyError, ValueError, TypeError):
            continue
    return fares


def sweep(watch, pairs, token=None, get=None):
    token = token or os.environ.get("TRAVELPAYOUTS_TOKEN", "").strip()
    get = get or (lambda params: _get(params, token))
    wanted = set(pairs)
    fares, made, problems = [], 0, []
    for dest, mo, mb in plan(watch, pairs):
        params = {"origin": "NYC", "destination": dest, "departure_at": mo, "return_at": mb,
                  "one_way": "false", "direct": "true" if watch["max_stops"] == 0 else "false",
                  "sorting": "price", "unique": "false", "limit": 1000, "currency": "usd", "market": "us"}
        try:
            made += 1
            fares += [f for f in parse(get(params)) if (f["out"], f["back"]) in wanted]
        except Exception as e:
            problems.append(f"{type(e).__name__}: {str(e)[:100]}")
    return fares, made, problems
