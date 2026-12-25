"""python fare_sources/test_duffel.py : Duffel adapter against answers shaped like its docs."""
import sys
from test_common import check, pr_watch, TODAY, done
from fare_sources import duffel, rules

def main():
    print("Duffel adapter self-test")
    w = pr_watch()
    pairs = rules.date_pairs(w, TODAY)
    sent = []
    def post(body):
        sent.append(body)
        s = body["data"]["slices"]
        seg = lambda a, b, d: {"origin": {"iata_code": a}, "destination": {"iata_code": b},
                               "departing_at": d + "T06:15:00", "marketing_carrier": {"iata_code": "NK"}, "stops": []}
        cheap = s[0]["destination"] == "SJU" and s[0]["departure_date"] == pairs[0][0].isoformat()
        return {"data": {"offers": [
            {"total_amount": "128.40" if cheap else "301.00", "total_currency": "USD", "owner": {"name": "Spirit Airlines", "iata_code": "NK"},
             "slices": [{"segments": [seg("EWR", s[0]["destination"], s[0]["departure_date"])]},
                        {"segments": [seg(s[0]["destination"], "EWR", s[1]["departure_date"])]}]},
            {"total_amount": "99.00", "total_currency": "EUR", "owner": {}, "slices": []},
            {"total_amount": "oops", "total_currency": "USD", "slices": [{}, {}]}]}}
    fares, made, problems = duffel.sweep(w, pairs, token="test", post=post)
    check("one request per date pair and destination", made == len(pairs) * len(w["destinations"]), made)
    check("round trip from the NYC city code, max connections from the watch",
          sent[0]["data"]["slices"][0]["origin"] == "NYC" and sent[0]["data"]["max_connections"] == w["max_stops"], sent[0])
    check("reads price, airline, airports, stops; skips other currencies and broken offers",
          any(f["price"] == 128 and f["airline"] == "Spirit Airlines" and f["stops"] == 0 for f in fares)
          and all(f["price"] in (128, 301) for f in fares), fares[:1])
    check("the cheap EWR fare is a steal", any(f["price"] == 128 for f in rules.steals(fares, w, TODAY)))
    check("every date pair priced in this test", rules.priced_share(pairs, fares) == 1.0)
    print(f"  (a sweep of this watch is {made} searches, about ${made * duffel.PER_SEARCH_USD:.2f} with no bookings)")
    return done()

if __name__ == "__main__":
    sys.exit(main())
