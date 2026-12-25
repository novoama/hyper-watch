"""python fare_sources/test_travelpayouts.py : Travelpayouts adapter against answers shaped like its docs."""
import sys
from test_common import check, pr_watch, TODAY, done
from fare_sources import travelpayouts as tp, rules

def main():
    print("Travelpayouts adapter self-test")
    w = pr_watch()
    pairs = rules.date_pairs(w, TODAY)
    asked = []
    def get(params):
        asked.append(params)
        o, b = pairs[0]
        return {"success": True, "currency": "usd", "data": [
            {"origin": "NYC", "destination": params["destination"], "origin_airport": "EWR",
             "destination_airport": params["destination"], "price": 151, "airline": "B6", "flight_number": "1",
             "departure_at": o.isoformat() + "T06:00:00-05:00", "return_at": b.isoformat() + "T18:00:00-04:00",
             "transfers": 0, "return_transfers": 1, "link": "/search/x"},
            {"origin": "NYC", "destination": params["destination"], "price": 90, "departure_at": "2027-02-02T06:00:00-05:00"},
            {"price": "n/a", "departure_at": "bad"}]}
    fares, made, problems = tp.sweep(w, pairs, token="test", get=get)
    check("one request per destination and month pair", made == len(tp.plan(w, pairs)) and made <= 12, made)
    check("asks for round trips from NYC, sorted by price", asked[0]["one_way"] == "false" and asked[0]["origin"] == "NYC")
    check("reads price, dates, airports and stops (the most of either way)",
          any(f["price"] == 151 and f["from"] == ["EWR"] and f["stops"] == 1 for f in fares), fares[:1])
    check("drops one-way rows, broken rows and dates outside the watch", all(f["price"] == 151 for f in fares), fares)
    check("$151 is under $160", rules.steals(fares, w, TODAY))
    share = rules.priced_share(pairs, fares)
    check("only date pairs someone searched get a price (cached data)", share is not None and share < 0.5, share)
    check("a failed answer gives no fares", tp.parse({"success": False, "data": []}) == [])
    return done()

if __name__ == "__main__":
    sys.exit(main())
