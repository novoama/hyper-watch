"""Duffel (duffel.com) as a fare source. Needs DUFFEL_ACCESS_TOKEN (a Duffel account).
Docs: duffel.com/docs/api/offer-requests. Duffel is built for selling tickets: searches
are free only up to 1,500 per booking, then $0.005 each, so with no bookings every
search is charged. One offer request per date pair and destination, from the NYC
city code (all three home airports at once), round trip, max connections applied."""
from __future__ import annotations

import gzip
import json
import os
import urllib.request
from datetime import date

URL = "https://api.duffel.com/air/offer_requests?return_offers=true&supplier_timeout=15000"
PER_SEARCH_USD = 0.005


def _post(body, token, opener=None):
    req = urllib.request.Request(URL, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {token}", "Duffel-Version": "v2", "Accept": "application/json",
        "Content-Type": "application/json", "Accept-Encoding": "gzip"})
    with (opener or urllib.request.urlopen)(req, timeout=40) as res:
        raw = res.read()
        if res.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw.decode())


def request_body(out, back, dest, max_stops, home="NYC"):
    return {"data": {"slices": [{"origin": home, "destination": dest, "departure_date": out.isoformat()},
                                {"origin": dest, "destination": home, "departure_date": back.isoformat()}],
                     "passengers": [{"type": "adult"}], "cabin_class": "economy",
                     "max_connections": int(max_stops)}}


def parse(resp):
    fares = []
    for offer in ((resp or {}).get("data") or {}).get("offers") or []:
        try:
            if offer.get("total_currency") != "USD":
                continue
            slices = offer["slices"]
            if len(slices) != 2:
                continue
            seg_out, seg_back = slices[0]["segments"], slices[1]["segments"]
            fares.append({
                "price": int(round(float(offer["total_amount"]))),
                "out": date.fromisoformat(seg_out[0]["departing_at"][:10]),
                "back": date.fromisoformat(seg_back[0]["departing_at"][:10]),
                "from": [seg_out[0]["origin"]["iata_code"]],
                "to": [seg_out[-1]["destination"]["iata_code"]],
                "stops": max(len(seg_out), len(seg_back)) - 1,
                "airline": (offer.get("owner") or {}).get("name"),
                "source": "duffel",
            })
        except (KeyError, ValueError, TypeError, IndexError):
            continue
    return fares


def sweep(watch, pairs, token=None, post=None):
    token = token or os.environ.get("DUFFEL_ACCESS_TOKEN", "").strip()
    post = post or (lambda body: _post(body, token))
    fares, made, problems = [], 0, []
    for out, back in pairs:
        for dest in watch["destinations"]:
            try:
                made += 1
                fares += parse(post(request_body(out, back, dest, watch["max_stops"])))
            except Exception as e:
                problems.append(f"{type(e).__name__}: {str(e)[:100]}")
    return fares, made, problems
