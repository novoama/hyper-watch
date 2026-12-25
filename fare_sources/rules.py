"""Shared by every fare source: the watch rules (dates, weekdays, trip length, airports,
stops, steal price, EWR first) applied to fares from any source, and the date pairs a
watch covers. A fare is {"price", "out", "back", "from": [..], "to": [..], "stops",
"airline", "source"}; "stops" may be None when the source doesn't say."""
from __future__ import annotations

from datetime import date, timedelta


def _on_days(day, allowed):
    return not allowed or day.strftime("%a") in allowed


def date_pairs(watch, today):
    """Every (out, back) round trip the watch allows, still ahead of today."""
    d1, d2 = watch["depart"]
    r1, r2 = watch["back"]
    lo, hi = (int(n) for n in watch["nights"])
    pairs = []
    d = max(d1, today + timedelta(days=1))
    while d <= d2:
        if _on_days(d, watch.get("depart_days")):
            for n in range(lo, hi + 1):
                b = d + timedelta(days=n)
                if r1 <= b <= r2 and _on_days(b, watch.get("return_days")):
                    pairs.append((d, b))
        d += timedelta(days=1)
    return pairs


def fits(fare, watch):
    if fare.get("back") is None:
        return False
    d1, d2 = watch["depart"]
    r1, r2 = watch["back"]
    lo, hi = (int(n) for n in watch["nights"])
    nights = (fare["back"] - fare["out"]).days
    stops = fare.get("stops")
    return (d1 <= fare["out"] <= d2 and r1 <= fare["back"] <= r2 and lo <= nights <= hi
            and _on_days(fare["out"], watch.get("depart_days")) and _on_days(fare["back"], watch.get("return_days"))
            and bool(fare["from"]) and set(fare["from"]) <= set(watch["origins"])
            and bool(fare["to"]) and set(fare["to"]) <= set(watch["destinations"])
            and (stops is None or stops <= watch["max_stops"]))


def steals(fares, watch, today):
    """Fares under the watch's steal_round_trip; a trip not using prefer_airport only counts
    if it's prefer_margin cheaper than the cheapest one that does, for the same dates."""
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


def priced_share(pairs, fares):
    """How many of the date pairs got at least one price: the 90% measure."""
    got = {(f["out"], f["back"]) for f in fares}
    return (sum(1 for p in pairs if p in got) / len(pairs)) if pairs else None
