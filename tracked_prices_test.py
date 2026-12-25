"""Self-test for the Track prices email reader. Run: python tracked_prices_test.py"""
import sys
from datetime import date, datetime, timezone
from email.message import EmailMessage
from urllib.parse import quote

import hyperwatch as hw
import tracked_prices as tp

failures = []


def check(name, ok, got=None):
    print(("  ✓ " if ok else "  ✗ ") + name + ("" if ok else f"  ({got!r})"))
    if not ok:
        failures.append(name)


def link(out, back, frm, to, stops=1, wrap=False):
    tfs = hw.round_trip_tfs(out, back, frm, to, stops) if back else hw.one_way_tfs(out, frm, to, stops)
    tfs = tfs.replace("+", "-").replace("/", "_").rstrip("=")  # Google writes the url-safe form
    url = f"https://www.google.com/travel/flights?tfs={tfs}&hl=en-US&curr=USD"
    return f"https://www.google.com/url?q={quote(url, safe='')}&sa=D" if wrap else url


def card(price, out, back, frm, to, **kw):
    return (f'<a href="{link(out, back, frm, to, **kw)}"><table><tr><td>{out:%a, %b %-d} – '
            f'{back:%a, %b %-d}</td><td>{"/".join(frm)} – {"/".join(to)}</td><td><b>${price}</b></td>'
            f'</tr></table></a>')


def main():
    print("Track prices email self-test")
    trip = tp.decode_tfs(link(date(2027, 2, 5), date(2027, 2, 8), ["EWR"], ["SJU"]).split("tfs=")[1].split("&")[0])
    check("reads the trip in a Google Flights link", trip and trip["round_trip"]
          and trip["legs"][0]["day"] == date(2027, 2, 5) and trip["legs"][1]["day"] == date(2027, 2, 8)
          and trip["legs"][0]["from"] == ["EWR"] and trip["legs"][0]["to"] == ["SJU"], trip)

    html = ("<html><body><p>Prices for your tracked route dropped</p>"
            + card(149, date(2027, 2, 5), date(2027, 2, 8), ["EWR"], ["SJU"])
            + card(129, date(2027, 2, 5), date(2027, 2, 8), ["JFK"], ["SJU"], wrap=True)
            + card(99, date(2027, 2, 12), date(2027, 2, 15), ["LGA"], ["SJU"])
            + card(140, date(2027, 1, 22), date(2027, 1, 25), ["EWR"], ["SJU"])   # SanSe week, not in a window
            + card(155, date(2027, 2, 9), date(2027, 2, 12), ["EWR"], ["SJU"])    # Tue out: wrong weekday
            + card(210, date(2027, 2, 19), date(2027, 2, 22), ["EWR"], ["SJU"])   # over $160
            + '<a href="https://www.google.com/travel/flights">See all</a> <p>$1,234 unrelated</p>'
            + "</body></html>")
    fares = tp.fares_in(html)
    check("finds each fare card, also behind a google.com redirect", len(fares) == 6, fares)
    check("price and dates come from the same card",
          any(f["price"] == 129 and f["from"] == ["JFK"] and f["out"] == date(2027, 2, 5) for f in fares), fares)

    settings, watches = hw.load_config()
    w = next(x for x in watches if x["name"] == "NYC → Puerto Rico, late January and February weekends")
    got = tp.steals(fares, w, date(2026, 12, 25))
    check("EWR $149 passes the $160 rule", any(f["price"] == 149 and f["from"] == ["EWR"] for f in got), got)
    check("JFK $129 is dropped: only $20 under EWR, not $50", not any(f["from"] == ["JFK"] for f in got), got)
    check("LGA $99 with no EWR fare on those dates passes", any(f["price"] == 99 for f in got), got)
    check("dates outside the watch, wrong weekdays and fares over $160 are dropped",
          {f["price"] for f in got} == {149, 99}, got)

    msg = EmailMessage()
    msg["From"] = "Google Flights <noreply-travel@google.com>"
    msg["Authentication-Results"] = "mx.google.com; dkim=pass header.i=@google.com; dmarc=pass header.from=google.com"
    msg.set_content("text")
    msg.add_alternative(html, subtype="html")
    check("a genuine Google email is accepted", tp.from_google(msg, hw.mail_is_genuine))
    fake = EmailMessage()
    fake["From"] = "Google Flights <noreply-travel@google.com>"
    fake["Authentication-Results"] = "mx.google.com; dkim=fail; dmarc=fail header.from=google.com"
    check("a fake one is not", not tp.from_google(fake, hw.mail_is_genuine))
    check("the email's HTML is read", "$149" in tp.html_of(msg))

    sent = []
    hw.tell = lambda s, t, h, to=None: (sent.append((s, t)), True)[1]
    state, now = {}, datetime(2026, 12, 25, 15, tzinfo=timezone.utc)
    hw.alert_tracked(w, got, state, now)
    hw.alert_tracked(w, got, state, now)
    check("one steal email, not repeated for the same fares", len(sent) == 1 and "$99" in sent[0][0], sent)
    cheaper = [dict(got[0], price=got[0]["price"] - 15)]
    hw.alert_tracked(w, cheaper, state, now)
    check("but sent again when a trip gets $10+ cheaper", len(sent) == 2, sent)

    print("\nSelf-test " + ("passed." if not failures else f"FAILED ({len(failures)})"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
