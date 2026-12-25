"""python fare_sources/test_ignav.py : Ignav adapter against answers shaped like its OpenAPI spec."""
import sys
from datetime import date, timedelta
from test_common import check, pr_watch, TODAY, done
from fare_sources import ignav, rules

def main():
    print("Ignav adapter self-test")
    w = pr_watch()
    pairs = rules.date_pairs(w, TODAY)
    reqs = ignav.plan(w, pairs)
    check("plans one cheapest-dates request per airport, destination, trip length and month block",
          all((r[4] - r[3]).days < 31 for r in reqs) and {r[0] for r in reqs} == {"NYC"} and len({r[1] for r in reqs}) == 3, len(reqs))
    calls = []
    def post(path, body):
        calls.append((path, body))
        if path == "/fares/cheapest-dates":
            start = date.fromisoformat(body["departure_date_range"]["start"])
            rows = [{"departure_date": (start + timedelta(days=i)).isoformat(),
                     "return_date": (start + timedelta(days=i + body["stay_days"])).isoformat(),
                     "price": {"amount": 139.0 if body["destination"] == "SJU" and i == 0 else 260.0,
                               "currency": "USD", "status": "verified"}, "status": "priced"} for i in range(3)]
            rows.append({"departure_date": start.isoformat(), "return_date": None, "price": None, "status": "no_price"})
            return {"origin": body["origin"], "destination": body["destination"], "dates": rows, "observed_at": None}
        seg = lambda a, b, d: {"departure_airport": a, "arrival_airport": b, "departure_time_local": d + "T07:00:00",
                               "marketing_carrier_code": "B6"}
        return {"itineraries": [{"price": {"amount": 139.4, "currency": "USD", "status": "verified"},
                                 "ignav_id": "x", "outbound": {"carrier": "JetBlue", "segments": [seg("EWR", body["destination"], body["departure_date"])]},
                                 "inbound": {"carrier": "JetBlue", "segments": [seg(body["destination"], "EWR", body["return_date"])]}},
                                {"price": None, "outbound": {}, "inbound": {}}]}
    fares, made, problems = ignav.sweep(w, pairs, key="test", post=post)
    check("sends the key and documented fields (no extra fields: the API refuses them)",
          all(set(b) <= {"origin", "destination", "stay_days", "adults", "departure_date_range", "max_stops",
                         "cabin_class", "market", "departure_date", "return_date"} for _, b in calls), calls[:1])
    check("prices only the cheap date pairs in detail", sum(1 for p, _ in calls if p == "/fares/round-trip") >= 1
          and sum(1 for p, _ in calls if p == "/fares/round-trip") < 40, made)
    check("reads airline, airports and stops from the detail answer",
          any(f["airline"] == "JetBlue" and f["stops"] == 0 and f["from"] == ["EWR"] for f in fares), fares[-1:])
    check("skips rows with no price and broken itineraries", not problems and all(f["price"] for f in fares), problems)
    st = rules.steals(fares, w, TODAY)
    check("$139 EWR passes the $160 rule; $260 doesn't", st and all(f["price"] <= 160 for f in st), st[:1])
    check("rows with no airport (metro search) never alert on their own", all(f["from"] for f in st), st)
    share = rules.priced_share(pairs, fares)
    check("measures how many date pairs got a price", share is not None and 0 < share <= 1, share)
    def broken(path, body):
        raise OSError("HTTP Error 401: Unauthorized")
    fares, made, problems = ignav.sweep(w, pairs, key="bad", post=broken)
    check("a bad key is reported, not crashed on", not fares and problems and "401" in problems[0], problems[:1])
    return done()

if __name__ == "__main__":
    sys.exit(main())
