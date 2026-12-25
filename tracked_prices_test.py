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

    # ---- harder mails ------------------------------------------------------------------
    o, b = date(2027, 2, 5), date(2027, 2, 8)
    check("a card that says how much the price dropped uses the fare, not the drop",
          [f["price"] for f in tp.fares_in(f'<a href="{link(o, b, ["EWR"], ["SJU"])}">EWR–SJU $139 · down $45</a>')] == [139])
    check("a broken tfs in a link is skipped",
          tp.fares_in('<a href="https://www.google.com/travel/flights?tfs=%%%not-base64">$99</a>') == [])
    check("random protobuf-looking text isn't read as a trip", tp.decode_tfs("AAAA") is None and tp.decode_tfs("") is None)
    check("links to other sites are ignored", tp.fares_in('<a href="https://evil.example/travel/flights?tfs=' +
          link(o, b, ["EWR"], ["SJU"]).split("tfs=")[1] + '">$99</a>') == [])
    check("a price outside any fare link is ignored", tp.fares_in(f'<p>$49</p><a href="{link(o, b, ["EWR"], ["SJU"])}">See flights</a>') == [])
    check("other currencies are ignored", tp.fares_in(f'<a href="{link(o, b, ["EWR"], ["SJU"])}">€99</a>') == [])
    check("a one-way fare never counts as a round trip",
          not tp.steals(tp.fares_in(card(89, o, b, ["EWR"], ["SJU"]).replace(link(o, b, ["EWR"], ["SJU"]),
                                    link(o, None, ["EWR"], ["SJU"]))), w, date(2026, 12, 25)))
    check("more stops than the watch allows are dropped",
          not tp.steals(tp.fares_in(card(99, o, b, ["EWR"], ["SJU"], stops=2)), w, date(2026, 12, 25)))
    check("a trip to an airport the watch doesn't cover is dropped",
          not tp.steals(tp.fares_in(card(99, o, b, ["EWR"], ["STT"])), w, date(2026, 12, 25)))
    check("past trips are dropped", not tp.steals(tp.fares_in(card(99, o, b, ["EWR"], ["SJU"])), w, date(2027, 2, 6)))
    check("San Sebastián week stays excluded",
          not any(tp.steals(tp.fares_in(card(99, date(2027, 1, d), date(2027, 1, d + 3), ["EWR"], ["SJU"])), x, date(2026, 12, 25))
                  for x in watches for d in (21, 22)))
    check("a watch with no steal price never alerts", tp.steals(fares, dict(w, steal_round_trip=None), date(2026, 12, 25)) == [])
    check("an empty or odd email doesn't crash", tp.fares_in("") == [] and tp.fares_in("<a><a>$5</a>") == []
          and tp.fares_in("<html>" + "<a href='x'>" * 500) == [])
    plain = EmailMessage()
    plain["From"] = "noreply-travel@google.com"
    plain.set_content("Prices dropped: $99")
    check("a text-only email reads as no fares", tp.html_of(plain) == "")
    fwd = EmailMessage()
    fwd["From"] = "someone@gmail.com"
    fwd["Authentication-Results"] = "mx.google.com; dkim=pass header.i=@gmail.com; dmarc=pass header.from=gmail.com"
    check("a forwarded copy from anyone else is not trusted", not tp.from_google(fwd, hw.mail_is_genuine))

    # ---- end to end with a fake mailbox: one steal email, the mail marked read, nothing else
    import os, tempfile
    from pathlib import Path
    real = msg.as_bytes()

    class FakeBox:
        flagged = []
        def __init__(self, *a, **k): pass
        def login(self, *a): pass
        def select(self, *a): pass
        def search(self, *a): return "OK", [b"1 2 3"]
        def fetch(self, num, what):
            mails = {b"1": real, b"2": fake.as_bytes(), b"3": b"not an email at all"}
            return "OK", [(b"x", mails[num])]
        def store(self, num, *a): FakeBox.flagged.append(num)
        def logout(self): pass

    hw.imaplib.IMAP4_SSL = FakeBox
    os.environ.update(EMAIL_FROM="alerts@example.com", EMAIL_APP_PASSWORD="x", EMAIL_TO="me@example.com")
    sent.clear()
    st = {}
    settings2 = dict(settings, tracked_prices_mail=True)
    n = hw.check_tracked_mail(watches, st, datetime(2026, 12, 25, 15, tzinfo=timezone.utc), settings2)
    check("reads the real mail, skips the fake and the junk, marks all three read",
          n == 6 and sorted(FakeBox.flagged) == [b"1", b"2", b"3"], (n, FakeBox.flagged))
    check("sends one steal email per watch that has steals",
          len(sent) == 1 and "late January" in sent[0][0], [x[0] for x in sent])
    off = dict(settings, tracked_prices_mail=False)
    check("does nothing while tracked_prices_mail is off",
          hw.check_tracked_mail(watches, {}, datetime(2026, 12, 25, 15, tzinfo=timezone.utc), off) == 0)

    print("\nSelf-test " + ("passed." if not failures else f"FAILED ({len(failures)})"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
