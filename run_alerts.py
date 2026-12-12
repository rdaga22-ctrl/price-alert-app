import json
import os
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from candles import closed_candles
from scan_market import (SYMBOLS, ZONE_RETURN_PAIRS, as_bars, attach_candle_evidence,
                         fetch, part7_scan, refresh_zone_book, scan)
from zone_watch import events_for
from telegram_alerts import send_alert

STATE = Path("alert-state.json")
PENDING = Path(os.environ.get("RUNNER_TEMP", ".")) / "price-alert-pending.json"


def save_state(state, indent=None):
    """Publish a complete checkpoint or leave the previous one in place."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=STATE.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(state, sort_keys=indent is not None, indent=indent) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, STATE)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def prepare():
    from part7 import enabled_symbols

    experimental = enabled_symbols()
    if not experimental:
        return prepare_batch(experimental)
    # Part 7 claims use a single writer per local checkpoint. Actions has its
    # existing workflow-level concurrency guard for separate runners.
    import fcntl
    with STATE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return prepare_batch(experimental)


def prepare_zones():
    """Run only FX pairs whose last result calls for a check."""
    if not STATE.exists():
        PENDING.write_text("[]\n")
        return
    state = json.loads(STATE.read_text())
    books = state.get("zone_watches", {})
    now = datetime.now(UTC)
    minute = int(now.timestamp()) // 60
    due = tuple(symbol for symbol in ZONE_RETURN_PAIRS
                if symbol in books and books[symbol]["next_due"] <= minute)
    if not due:
        PENDING.write_text("[]\n")
        return
    key = os.environ.get("TWELVE_DATA_API_KEY")
    if not key:
        raise SystemExit("GitHub could not find the Twelve Data secret.")
    rows = fetch(key, "5min", 4200, due)
    pending = []
    for symbol in due:
        bars = as_bars(closed_candles(rows[symbol], 5, now), 5)
        for event in events_for(books[symbol], symbol, bars, minute):
            attach_candle_evidence(event, [], rows[symbol])
            pending.append(event)
    save_state(state, indent=2)
    PENDING.write_text(json.dumps(pending) + "\n")


def prepare_batch(experimental):
    now = datetime.now(UTC)
    minute = int(now.timestamp()) // 60
    if not STATE.exists():
        save_state({
            "started": minute,
            "checked": minute,
            "queued": {},
        })
        PENDING.write_text("[]\n")
        print("Starting time saved. Historical alerts skipped.")
        return

    state = json.loads(STATE.read_text())
    key = os.environ.get("TWELVE_DATA_API_KEY")
    if not key:
        raise SystemExit("GitHub could not find the Twelve Data secret.")

    hourly = fetch(key, "1h", 1200)
    time.sleep(61)
    five_minute = fetch(key, "5min", 4200)

    cutoff = max(state["started"], state["checked"] - 10)
    events = []
    for symbol in SYMBOLS:
        scan(symbol, hourly[symbol], five_minute[symbol], now, events, context_after=cutoff)

    queued = {
        event_id: stamp for event_id, stamp in state["queued"].items()
        if stamp > cutoff or json.loads(event_id)[-1] == "return"
    }
    pending = []
    for event in sorted(events, key=lambda item: item.get("end", item["id"][2])):
        stamp = event.get("end", event["id"][2])
        event_id = json.dumps(event["id"], separators=(",", ":"))
        if cutoff < stamp <= minute and event_id not in queued:
            pending.append(event)
            queued[event_id] = stamp

    books = state.setdefault("zone_watches", {})
    for symbol in ZONE_RETURN_PAIRS:
        book = books.setdefault(symbol, {"zones": {}, "checked": state["checked"]})
        bars = refresh_zone_book(symbol, hourly[symbol], five_minute[symbol], now, book, book["checked"])
        for event in events_for(book, symbol, bars, minute):
            attach_candle_evidence(event, hourly[symbol], five_minute[symbol])
            pending.append(event)

    if experimental:
        from part7 import stage

        for symbol in sorted(experimental.difference(SYMBOLS)):
            time.sleep(61)
            hourly.update(fetch(key, "1h", 1200, (symbol,)))
            time.sleep(61)
            five_minute.update(fetch(key, "5min", 4200, (symbol,)))
        entries = [event for symbol in sorted(experimental)
                   for event in part7_scan(symbol, hourly[symbol], five_minute[symbol], now)]
        seen = state.setdefault("part7_claims", {})
        for event in stage(entries, seen, cutoff, minute):
            symbol = event["group"][0]
            attach_candle_evidence(event, hourly[symbol], five_minute[symbol])
            pending.append(event)

    state.update(checked=minute, queued=queued)
    save_state(state, indent=2)
    PENDING.write_text(json.dumps(pending) + "\n")
    print(f"{len(pending)} new alerts prepared.")


def deliver():
    for event in json.loads(PENDING.read_text()):
        send_alert(event)
    print("Telegram delivery step finished.")


if __name__ == "__main__":
    if sys.argv[1:] == ["prepare"]:
        prepare()
    elif sys.argv[1:] == ["prepare-zones"]:
        prepare_zones()
    elif sys.argv[1:] == ["deliver"]:
        deliver()
    else:
        raise SystemExit("Choose prepare, prepare-zones or deliver.")
