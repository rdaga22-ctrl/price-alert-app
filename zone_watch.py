"""FX pullback zones, arrival watches and closed five-minute block taps."""
from dataclasses import asdict
from datetime import UTC, datetime

from candles import window_start
from smc_alert import invalidated, overlaps

ONE_HOUR_NEEDS_DAILY_AND_4H = True
RECENT_BOS_DAYS = 2

# Proximity defaults in units of closed 4H ATR(14).
DEFAULT_NEAR_ATR = 0.25
DEFAULT_MIDDLE_ATR = 0.5
DEFAULT_OUTER_ATR = 1.0
DEFAULT_NEAR_MINUTES = 5
DEFAULT_MIDDLE_MINUTES = 10
DEFAULT_OUTER_MINUTES = 15
DEFAULT_SWEEP_MINUTES = 30


def zone_id(zone):
    return f"{zone.timeframe}|{zone.end}|{zone.bullish}"


def remember(book, candidates, parents, five, cutoff):
    """Keep known zones across rolling provider windows."""
    for zone in candidates:
        key = zone_id(zone)
        if key in book:
            continue
        # Past touches are mitigation. Before the 5m history begins, use
        # closed parent ranges. For newer prices use the finer history.
        first = five[0].start if five else None
        historical = [b for b in parents["1H"] if first is None or b.end <= first]
        historical.extend(b for b in five if b.end <= cutoff)
        old_touch = any(
            zone.end < b.end <= cutoff and overlaps(b, zone.low, zone.high)
            for b in historical
        )
        old_invalid = any(
            zone.end < b.end <= cutoff and invalidated(b, zone.bullish, zone.low, zone.high)
            for b in parents[zone.timeframe]
        )
        book[key] = {"zone": asdict(zone), "state": "done" if old_touch or old_invalid else "armed"}


def sync_parent_closes(state, parents):
    """Cache only parent invalidations that the legacy rule would recognize."""
    for record in state["zones"].values():
        if record["state"] == "done":
            continue
        zone = record["zone"]
        for bar in parents[zone["timeframe"]]:
            if bar.end <= max(zone["end"], state.get("checked", 0)):
                continue
            if invalidated(bar, zone["bullish"], zone["low"], zone["high"]):
                record["invalidated_at"] = bar.end
                break


def eligible(zone, trends):
    if not ONE_HOUR_NEEDS_DAILY_AND_4H or zone["timeframe"] != "1H":
        return True
    direction = "bullish" if zone["bullish"] else "bearish"
    return trends.get("Daily") == trends.get("4H") == direction


def atr14(bars):
    if len(bars) < 15:
        return None
    prior = None
    seed = []
    for a, b in zip(bars, bars[1:]):
        tr = max(b.high-b.low, abs(b.high-a.close), abs(b.low-a.close))
        # Wilder initialization with a simple average of the first 14 TRs.
        if prior is None:
            seed.append(tr)
            if len(seed) == 14:
                prior = sum(seed)/14
        else:
            prior = (13*prior + tr)/14
    return prior


def cadence(state, price, atr):
    if any(r["state"] in ("watch", "block") for r in state["zones"].values()):
        return DEFAULT_NEAR_MINUTES
    if not atr or price is None:
        return DEFAULT_SWEEP_MINUTES
    distance = min((max(r["zone"]["low"]-price, price-r["zone"]["high"], 0) / atr
                    for r in state["zones"].values()
                    if r["state"] == "armed" and eligible(r["zone"], state.get("trends", {}))),
                   default=float("inf"))
    for limit, minutes in ((DEFAULT_NEAR_ATR, DEFAULT_NEAR_MINUTES),
                           (DEFAULT_MIDDLE_ATR, DEFAULT_MIDDLE_MINUTES),
                           (DEFAULT_OUTER_ATR, DEFAULT_OUTER_MINUTES)):
        if distance <= limit:
            return minutes
    return DEFAULT_SWEEP_MINUTES


def parent_closes(bar, frame):
    instant = datetime.fromtimestamp(bar.end * 60, UTC)
    if frame == "1H":
        return instant.minute == 0
    return window_start(instant, 1440 if frame == "Daily" else 240) == instant


def break_level(bars, i, bullish):
    """Find a k=2 swing available on this close, then require a close cross."""
    swing = None
    for j in range(i-2, 1, -1):
        window = bars[j-2:j+3]
        if any(b.end-a.end != 5 for a, b in zip(window, window[1:])):
            continue
        center = bars[j]
        neighbors = window[:2] + window[3:]
        if bullish and all(center.high > b.high for b in neighbors):
            swing = (center.high, center.end)
            break
        if not bullish and all(center.low < b.low for b in neighbors):
            swing = (center.low, center.end)
            break
    if swing is None or i == 0 or bars[i].start != bars[i-1].end:
        return None
    before, close = bars[i-1].close, bars[i].close
    level, _ = swing
    crossed = before <= level < close if bullish else before >= level > close
    return swing if crossed else None


def impulse_source(bars, index, bullish):
    """Return the candle before the contiguous advance into the BOS."""
    # The BOS candle is already part of the impulse by its closing break.
    index -= 1
    while index > 0:
        bar, previous = bars[index], bars[index-1]
        if bar.start != previous.end:
            return None
        if bullish:
            advances = bar.close > previous.close and bar.high > previous.high
        else:
            advances = bar.close < previous.close and bar.low < previous.low
        if not advances:
            return bar
        index -= 1
    return None


def events_for(state, symbol, bars, now):
    recent = now - RECENT_BOS_DAYS*24*60
    records = sorted(state["zones"].values(), key=lambda r: (r["zone"]["end"] < recent, -r["zone"]["end"]))
    for i, bar in enumerate(bars):
        if bar.end <= state.get("checked", 0) or bar.end > now:
            continue
        watching = any(r["state"] in ("watch", "block") for r in records)
        for r in records:
            if r["state"] == "done":
                continue
            z = r["zone"]
            if bar.end <= z["end"]:
                continue
            lo, hi, buy = z["low"], z["high"], z["bullish"]
            if (r.get("invalidated_at", float("inf")) <= bar.end or
                    (parent_closes(bar, z["timeframe"]) and invalidated(bar, buy, lo, hi))):
                if r["state"] in ("watch", "block"):
                    watching = False
                r["state"] = "done"
                continue
            base = {"zone": (lo, hi), "end": bar.end}
            key = (symbol, z["timeframe"], z["end"], buy)
            if r["state"] == "armed" and overlaps(bar, lo, hi):
                r["state"] = "done"
                if watching or not eligible(z, state.get("trends", {})):
                    continue
                r.update(state="watch", arrival=bar.end)
                watching = True
                yield {**base, "id": (*key, "zone_arrival")}
            if r["state"] == "watch":
                level = break_level(bars, i, buy)
                if level is not None:
                    source = impulse_source(bars, i, buy)
                    if source is not None:
                        swing_price, swing_time = level
                        r.update(state="block", bos=bar.end, swing=swing_price,
                                 swing_time=swing_time, block_time=source.end,
                                 block=[source.low, source.high])
            elif r["state"] == "block" and bar.end > r["bos"]:
                low, high = r["block"]
                if overlaps(bar, low, high):
                    price = min(max(bar.open, low), high)
                    r["state"] = "done"
                    yield {**base, "id": (*key, "zone_tap"), "bos": r["bos"],
                           "swing": r["swing"], "swing_time": r["swing_time"],
                           "block": r["block"], "block_time": r.get("block_time"), "tap_price": price}
    if bars:
        completed = [bar for bar in bars if bar.end <= now]
        if completed:
            state.update(checked=completed[-1].end, price=completed[-1].close)
    state["next_due"] = now + cadence(state, state.get("price"), state.get("atr"))
