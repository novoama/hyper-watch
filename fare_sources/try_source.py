"""Try one fare source against the live watches, by hand, with its key in the environment:
    IGNAV_API_KEY=... python -m fare_sources.try_source ignav
It prints how many date pairs got a price (the 90% measure), the steals it would email,
how many requests it used and what a sweep costs. It sends no email and saves nothing."""
from __future__ import annotations

import importlib
import sys
from datetime import datetime, timezone

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(__file__)))
import hyperwatch as hw  # noqa: E402

from fare_sources import rules  # noqa: E402

COST = {"ignav": lambda n: max(0, n) * 0.002, "duffel": lambda n: n * 0.005, "travelpayouts": lambda n: 0.0}


def main(argv):
    name = argv[1] if len(argv) > 1 else ""
    if name not in COST:
        print("Usage: python -m fare_sources.try_source ignav|duffel|travelpayouts")
        return 2
    src = importlib.import_module(f"fare_sources.{name}")
    settings, watches = hw.load_config()
    today = datetime.now(timezone.utc).astimezone(settings["tz"]).date()
    total = 0
    for w in watches:
        if hw.phase(w, today) != "on" or w["paused"]:
            continue
        pairs = rules.date_pairs(w, today)
        fares, made, problems = src.sweep(w, pairs)
        total += made
        share = rules.priced_share(pairs, fares)
        print(f"{w['name']}: {len(pairs)} date pairs, priced {share:.0%}" if share is not None else w["name"])
        print(f"  {made} requests, {len(problems)} failed" + (f" (first: {problems[0]})" if problems else ""))
        for f in rules.steals(fares, w, today)[:5]:
            print(f"  steal: ${f['price']} {f['out']} -> {f['back']} {f['from']}->{f['to']} "
                  f"{f.get('airline') or ''} stops={f.get('stops')}")
    print(f"Total {total} requests; this sweep would cost about ${COST[name](total):.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
