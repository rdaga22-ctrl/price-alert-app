import json
import os
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from candles import closed_candles
from scan_market import (SYMBOLS, PAUSED_SYMBOLS, ZONE_RETURN_PAIRS, as_bars, attach_candle_evidence,
                         fetch, part7_scan, refresh_zone_book, scan)
from zone_watch import events_for
from telegram_alerts import send_alert, DeliveryRejected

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


def event_key(event):
    return json.dumps(event["id"], separators=(",", ":"))


def checkpoint(state, pending):
    # Scan progress can advance only alongside a durable copy of every unsent alert.
    outbox = state.setdefault("outbox", [])
    known = {event_key(e) for e in outbox}
    for event in pending:
        key = event_key(event)
        if key not in known and key not in state.get("queued", {}) and key not in state.get("delivery_review", {}) and key not in state.get("delivery_inflight", {}):
            known.add(key)
            # Keep raw provider history runner-local.
            outbox.append({k: v for k, v in event.items() if k != "candle_evidence"})
    save_state(state, indent=2)
    PENDING.write_text(json.dumps(pending) + "\n")


def migrate(state):
    """Retired event types must never be delivered on the new rule set.
    Preserve old records for review, but never assume an unknown source identity.
    """
    if state.get("rules_version") == 2:
        return
    legacy = state.setdefault("legacy_rules", {})
    for name in ("zone_watches","bos_blocks","queued","outbox","noon_confirmation_date"):
        if name in state:
            legacy[name] = state.pop(name)
    state.update(rules_version=2,zone_watches={},queued={},outbox=[])


def prepare():
    from part7 import enabled_symbols
    import fcntl
    with STATE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        return prepare_batch(enabled_symbols())


def prepare_zones():
    # Same closed-bar path, including parent invalidation and trend refresh.
    return prepare()


def prepare_batch(experimental):
    experimental = experimental.difference(PAUSED_SYMBOLS)
    now = datetime.now(UTC)
    minute = int(now.timestamp())//60
    if not STATE.exists():
        save_state({"started":minute,"checked":minute,"queued":{},"rules_version":2,
                    "zone_watches":{},"outbox":[]})
        PENDING.write_text("[]\n")
        return
    state = json.loads(STATE.read_text())
    migrate(state)
    key = os.environ.get("TWELVE_DATA_API_KEY")
    if not key:
        raise SystemExit("GitHub could not find the Twelve Data secret.")
    hourly = fetch(key,"1h",1200)
    time.sleep(61)
    five_minute = fetch(key,"5min",4200)
    pending = []
    cutoff = max(state["started"],state["checked"])
    books = state.setdefault("zone_watches",{})
    for symbol in SYMBOLS:
        book = books.setdefault(symbol,{"zones":{},"checked":cutoff})
        frames = refresh_zone_book(symbol,hourly[symbol],five_minute[symbol],now,book,cutoff)
        # Old alerts with no stable source must not produce an automatic replay.
        # Matching a previous BOS or exact boundaries is conservative; retain
        # evidence for operator reconciliation. An old arrival/tap only, not BOS,
        # counts as a notification.
        legacy = state.get("legacy_rules",{})
        old_book = legacy.get("zone_watches",{}).get(symbol,{}).get("zones",{})
        for r in book["zones"].values():
            z = r["zone"]
            for old in old_book.values():
                oz = old.get("zone",{})
                if oz.get("timeframe")==z["timeframe"] and (oz.get("end")==z["end"] or
                        (oz.get("low"),oz.get("high"))==(z["low"],z["high"])):
                    if old.get("state") in ("watch","block","done") or old.get("arrival"):
                        r["notified"] = True
                        r["notification_reason"] = "legacy possible return; review"
            for old_id in legacy.get("queued",{}):
                try:
                    owner,frame,bos,_,kind = json.loads(old_id)
                except (ValueError,TypeError):
                    continue
                if (owner,frame,bos)==(symbol,z["timeframe"],z["end"]) and kind in ("return","zone_arrival","zone_tap"):
                    r["notified"] = True
        for event in events_for(book,symbol,frames["30m"],minute,frames=frames,
                                suppress_before=max(state["started"],book["checked"])):
            attach_candle_evidence(event,hourly[symbol],five_minute[symbol])
            pending.append(event)
    # Keep disabled experimental code and flags unchanged.
    if experimental:
        from part7 import stage
        for symbol in sorted(experimental.difference(SYMBOLS)):
            time.sleep(61)
            hourly.update(fetch(key,"1h",1200,(symbol,)))
            time.sleep(61)
            five_minute.update(fetch(key,"5min",4200,(symbol,)))
        entries = [event for symbol in sorted(experimental)
                   for event in part7_scan(symbol,hourly[symbol],five_minute[symbol],now)]
        pending.extend(stage(entries,state.setdefault("part7_claims",{}),cutoff,minute))
    state["checked"] = minute
    checkpoint(state,pending)
    print(f"{len(pending)} new alerts prepared.")


def deliver():
    import fcntl
    with STATE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        return _deliver()


def _deliver():
    if not STATE.exists():
        return
    state = json.loads(STATE.read_text())
    migrate(state)
    save_state(state, indent=2)
    failed = []
    uncertain = state.setdefault("delivery_review", {})
    inflight = state.setdefault("delivery_inflight", {})
    # A restarted process cannot determine whether Telegram accepted the last call.
    for key,event in list(inflight.items()):
        uncertain[key] = event
        inflight.pop(key)
        state["outbox"] = [e for e in state.get("outbox",[]) if event_key(e)!=key]
    save_state(state,indent=2)
    for event in list(state.get("outbox", [])):
        key = event_key(event)
        if key in uncertain:
            state["outbox"].remove(event)
            save_state(state,indent=2)
            continue
        inflight[key] = event
        save_state(state,indent=2)
        try:
            send_alert(event)
        except DeliveryRejected:
            inflight.pop(key)
            failed.append(key)
            save_state(state,indent=2)
            continue
        except RuntimeError:
            uncertain[key] = event
            inflight.pop(key)
            state["outbox"].remove(event)
            save_state(state,indent=2)
            failed.append(key)
            continue
        state["outbox"].remove(event)
        inflight.pop(key)
        if event["id"][-1] == "inside_zone":
            state["queued"][key] = event.get("end", event["id"][2])
        save_state(state, indent=2)
    if failed:
        raise RuntimeError(f"{len(failed)} alerts rejected or require delivery review")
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
