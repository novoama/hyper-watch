"""Shared bits for the fare-source self-tests."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from datetime import date
import hyperwatch as hw

FAILS = []

def check(name, ok, got=None):
    print(("  ✓ " if ok else "  ✗ ") + name + ("" if ok else f"  ({got!r})"))
    if not ok:
        FAILS.append(name)

def pr_watch():
    _, watches = hw.load_config()
    return next(w for w in watches if w["name"] == "NYC → Puerto Rico, late January and February weekends")

TODAY = date(2026, 12, 28)

def done():
    print("\nSelf-test " + ("passed." if not FAILS else f"FAILED ({len(FAILS)})"))
    return 1 if FAILS else 0
