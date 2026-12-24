"""One persistent Daily/4H zone, one first-return alert; entry watch is silent."""
from dataclasses import asdict
from smc_alert import ordinary_touch, invalidated, overlaps, candle_details
from structure import scan_structure

FRAMES = ("Daily", "4H")


def zone_id(zone):
    if zone.source is None:
        raise ValueError("Zone source candle required")
    return f"{zone.symbol}|{zone.timeframe}|{zone.source.end}"


def eligible(zone, trends):
    opposite = "bearish" if zone["bullish"] else "bullish"
    return all(trends.get(frame) != opposite for frame in FRAMES)


def remember(book, candidates, parents, bars, cutoff):
    for zone in sorted(candidates, key=lambda z: z.end):
        if zone.timeframe not in FRAMES or zone.source is None:
            continue
        key = zone_id(zone)
        if key not in book:
            book[key] = {"zone": asdict(zone), "state": "armed", "notified": False,
                         "checked": zone.end, "entries": {}}
        elif (book[key]["zone"]["low"], book[key]["zone"]["high"]) != (zone.low, zone.high):
            # Never silently replace the original source's boundaries.
            book[key]["source_conflict"] = True


def sync_parent_closes(state, parents):
    for r in state["zones"].values():
        z = r["zone"]
        if r["state"] == "retired":
            continue
        for bar in parents.get(z["timeframe"], []):
            if bar.end > z["end"] and invalidated(bar, z["bullish"], z["low"], z["high"]):
                r["invalidated_at"] = min(r.get("invalidated_at", bar.end), bar.end)
                break


def retire(record, end):
    record.update(state="retired", retired_at=end, reason="HTF close beyond far edge")
    for entry in record.get("entries", {}).values():
        if entry.get("state") != "ended":
            entry.update(state="ended", reason="HTF close beyond far edge", ended_at=end)


def _trend_at(changes, timestamp):
    return next((t for end,t in reversed(changes) if end <= timestamp), None)


def _context(state, timestamp):
    return {frame: _trend_at(changes, timestamp) or ("unavailable" if frame=="Weekly" else "range")
            for frame, changes in state.get("trend_history", {}).items()} or state.get("trends", {})


def _entry_watches(record, frames, breaks, now):
    if record["state"] != "watch":
        return
    z = record["zone"]
    for frame in ("15m", "30m"):
        entry = record["entries"].setdefault(frame, {"state":"watch", "checked":record["arrival"]})
        if entry["state"] == "ended":
            continue
        by_end = {b.end:b for b in breaks.get(frame, []) if b.bullish == z["bullish"]}
        for bar in frames.get(frame, []):
            if not entry["checked"] < bar.end <= now:
                continue
            if entry["state"] == "block":
                if invalidated(bar, z["bullish"], *entry["block"]):
                    entry.update(state="watch", last_reason="entry block invalidated")
                elif ordinary_touch(bar, *entry["block"]):
                    entry.update(state="ended", reason="confirmed entry block tap", ended_at=bar.end)
            elif bar.end in by_end:
                candidate = by_end[bar.end]
                if candidate.source and candidate.source.end >= record["arrival"]:
                    entry.update(state="block", bos=candidate.end,
                                 block=[candidate.low,candidate.high],
                                 source=candle_details(candidate.source),
                                 news=candidate.news)
            entry["checked"] = bar.end
            if entry["state"] == "ended":
                break


def events_for(state, symbol, bars, now, *, frames=None, suppress_before=None):
    frames = frames or {"30m": bars}
    parents = {f:frames.get(f, []) for f in FRAMES}
    # 30-minute candles are the first-return clock; 15m is entry context only.
    # Earlier HTF history is used only before available 30m coverage, to avoid
    # retroactive notification of a previously visited zone.
    first = min((b.start if b.start is not None else b.end-30 for b in bars), default=now)
    breaks = {f:scan_structure(symbol, f, frames.get(f, []))[1] for f in ("15m","30m")}
    for key, r in state["zones"].items():
        z = r["zone"]
        if z["timeframe"] not in FRAMES or r["state"] == "retired":
            continue
        history = [b for b in parents[z["timeframe"]] if b.end <= first]
        timeline = sorted(history+list(bars), key=lambda b:b.end)
        retired = r.get("invalidated_at")
        cutoff = state.get("checked", 0) if suppress_before is None else suppress_before
        for bar in timeline:
            if not max(z["end"], r.get("checked", z["end"])) < bar.end <= now:
                continue
            if retired is not None and retired <= bar.end:
                # If a return and invalidation share a close, invalidation wins.
                _entry_watches(r, frames, breaks, retired-1)
                retire(r, retired)
                break
            r["checked"] = bar.end
            if symbol == "US500" and bar.high > 7424.1 and bar.close < 7424.1 and r["state"] == "armed":
                # A same-bar grab and return has unknown ordering: only an earlier
                # closed grab can satisfy the gate.
                if not ordinary_touch(bar,z["low"],z["high"]):
                    r["grab_at"] = bar.end
            if r["state"] != "armed" or not ordinary_touch(bar,z["low"],z["high"]):
                continue
            r.update(state="watch", arrival=bar.end, entries={})
            context = _context(state, bar.end)
            gate = symbol != "US500" or (r.get("grab_at",0) > z["end"] and r["grab_at"] < bar.end)
            if not eligible(z,context):
                r.update(state="returned", notification_reason="opposing Daily or 4H trend")
            elif not gate:
                r.update(state="returned", notification_reason="US500 grab not established before return")
            elif bar.end <= cutoff or bar.end <= first:
                r["notification_reason"] = "historical first return"
            elif not r["notified"]:
                r["notified"] = True
                r["notification_reason"] = "first return queued"
                speed = return_speed(bars,z["end"],bar.end)
                first_start = min((b.start if b.start is not None else b.end-30 for b in bars),default=bar.end)
                yield {"id": (symbol,z["timeframe"],z["source"]["end"],"inside_zone"),
                       "end":bar.end, "bos":z["end"],"zone":[z["low"],z["high"]],
                       "bullish":z["bullish"],"source":z["source"],"broken_swing":z["broken_swing"],
                       "target":z.get("target"),"stop":z["low"] if z["bullish"] else z["high"],
                       "speed":speed if first_start <= z["end"] else None,
                       "news":z.get("news",False),"context":context,
                       "sweeps":{f:next((v for t,v in reversed(h) if t<=bar.end),[]) for f,h in state.get("sweep_history",{}).items()},
                       "us500_daily_higher_high":r.get("us500_daily_higher_high")}
        if r["state"] != "retired":
            _entry_watches(r,frames,breaks,now if retired is None else retired-1)
            if retired is not None and retired <= now:
                retire(r,retired)
    state["checked"] = max([state.get("checked",0)]+[b.end for b in bars if b.end<=now])
    state["next_due"] = (now//15+1)*15


def return_speed(bars, start, end):
    from datetime import datetime, UTC
    from candles import NEW_YORK
    observed = {b.end for b in bars if start < b.end <= end}
    expected = set()
    for timestamp in range(start+30,end+1,30):
        local = datetime.fromtimestamp((timestamp-30)*60,UTC).astimezone(NEW_YORK)
        if not (local.weekday()==5 or (local.weekday()==4 and local.hour>=17) or
                (local.weekday()==6 and local.hour<17)):
            expected.add(timestamp)
    return len(observed) if expected==observed else None
