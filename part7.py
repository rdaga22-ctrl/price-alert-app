"""Closed-candle, alert-only evaluation for the four experimental setups."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from statistics import mean

import alert_config
from smc_alert import candle_details, overlaps

FX = {"EUR/USD", "GBP/USD", "AUD/USD", "USD/JPY", "USD/CAD", "EUR/GBP"}
RULES = {
    "D": ("Daily", 15 * 1440, FX | {"XAU/USD", "NAS100", "US500"}, True),
    "H": ("1H", 72 * 60, {"NAS100", "USD/JPY", "AUD/USD"}, True),
    "G": ("4H", 5 * 1440, {"XAU/USD"}, False),
    "U": ("Daily", 15 * 1440, {"US500"}, False),
}
LABELS = {"D": "Daily block F2", "H": "1H block + 5m BOS, F2",
          "G": "Gold 4H buys", "U": "US500 Daily buys"}


def enabled_symbols():
    return set().union(*(rule[2] for name, rule in RULES.items()
                         if getattr(alert_config, f"PART7_{name}")))


def swings(bars, high):
    value = (lambda bar: bar.high) if high else (lambda bar: -bar.low)
    for i in range(2, len(bars) - 2):
        level = value(bars[i])
        if (all(level > value(b) for b in bars[i-2:i]) and
                all(level >= value(b) for b in bars[i+1:i+3])):
            yield i + 2, i, level


def latest(pivots, index):
    pos = bisect_right(pivots, (index, float("inf"), float("inf")))
    return pivots[pos-1] if pos else None


def crosses(bars, index, pivot, buy):
    sign = 1 if buy else -1
    return pivot is not None and sign * bars[index-1].close <= pivot[2] < sign * bars[index].close


def atr(bars, index):
    if index < 14:
        return None
    return mean(max(b.high-b.low, abs(b.high-a.close), abs(b.low-a.close))
                for a, b in zip(bars[index-14:index], bars[index-13:index+1]))


def trend(ends, pivots, at, buy):
    i = bisect_right(ends, at) - 1
    sign = 1 if buy else -1
    for pool in pivots:
        eligible = [p for p in pool if p[0] <= i]
        if len(eligible) < 2:
            return False
        if pool is pivots[0]:
            if sign * (eligible[-1][2] - eligible[-2][2]) <= 0:
                return False
        elif sign * (eligible[-1][2] - eligible[-2][2]) >= 0:
            return False
    return True


def filter_entry(name, distance, strength, volatility, spread):
    if distance <= 0:
        return False
    if name == "G":
        return round(distance, 10) > 0.70
    if spread is not None and distance <= 2 * spread:
        return False
    return name not in ("D", "H") or (
        volatility is not None and strength is not None
        and distance >= 2 * volatility and -0.3 <= strength <= 1.5
    )


def lower_trigger(name, buy, block, live, expires, frames, pivots5, pivots15, entry_open=None):
    five, fifteen = frames["5m"], frames["15m"]
    sign = 1 if buy else -1
    fif_ends = [bar.end for bar in fifteen]
    t0 = reference = sweep = reclaim = trigger = None
    consumed = set()
    for i, bar in enumerate(five):
        if bar.start < live:
            continue
        if bar.end > expires or (bar.close < block.low if buy else bar.close > block.high):
            break
        touching = overlaps(bar, block.low, block.high)
        if t0 is None:
            if not touching:
                continue
            t0 = i
            if name != "H":
                # Reference must be confirmed by the open of T0's 15m interval.
                if not fifteen:
                    break
                boundary = bar.start - (bar.start - fifteen[0].start) % 15
                anchor = bisect_right(fif_ends, boundary)
                eligible = [p for p in pivots15[not buy]
                            if p[0] < anchor and fifteen[p[0]].end <= boundary and
                            fifteen[p[1]].start >= (boundary-720 if name != "G" else bar.start-720)]
                if name == "G":
                    eligible = eligible[-30:]
                if not eligible:
                    break
                reference = -max(p[2] for p in eligible)
        elif name in ("D", "H") and not touching:
            break

        if name == "H":
            pivot = latest(pivots5[buy], i)
            if pivot and pivot[1] >= t0-24 and crosses(five, i, pivot, buy):
                trigger = bar.end
        else:
            if sweep is None and sign * ((bar.low if buy else bar.high)-reference) < 0:
                sweep = bar.end
            if sweep is not None and reclaim is None and sign * (bar.close-reference) > 0:
                reclaim = bar.end
            j = bisect_left(fif_ends, bar.end)
            if reclaim is not None and bar.end > reclaim and 0 < j < len(fifteen) and fif_ends[j] == bar.end:
                pivot = latest(pivots15[buy], j)
                if pivot and j-pivot[1] <= 12 and pivot[1] not in consumed and crosses(fifteen, j, pivot, buy):
                    consumed.add(pivot[1])
                    trigger = bar.end
        if trigger is not None:
            if i+1 < len(five) and five[i+1].start == trigger:
                return trigger, five[i+1].open
            if i+1 == len(five) and entry_open is not None and entry_open[0] == trigger:
                return entry_open
            break
    return None


def evaluate(symbol, frames, *, spread_at=None, calendar_checked=False, entry_open=None):
    daily = frames["Daily"]
    ends = [b.end for b in daily]
    daily_pivots = tuple(list(swings(daily, h)) for h in (True, False))
    lower = {tf: {h: list(swings(frames[tf], h)) for h in (True, False)}
             for tf in ("5m", "15m")}
    hour_ends = [b.end for b in frames["1H"]]
    entries = []
    for name, (tf, life, symbols, both) in RULES.items():
        if symbol not in symbols or not getattr(alert_config, f"PART7_{name}"):
            continue
        bars = frames[tf]
        for buy in (True, False) if both else (True,):
            pivots = list(swings(bars, buy))
            sign = 1 if buy else -1
            consumed, used_blocks = set(), set()
            for i in range(1, len(bars)):
                pivot = latest(pivots, i)
                if not crosses(bars, i, pivot, buy) or pivot[1] in consumed:
                    continue
                consumed.add(pivot[1])
                bos = bars[i]
                if not trend(ends, daily_pivots, bos.start, buy):
                    continue
                block = min(bars[pivot[1]:i+1], key=lambda b: b.low if buy else -b.high)
                if block.start in used_blocks:
                    continue
                entry = lower_trigger(name, buy, block, bos.end, bos.end+life, frames,
                                      lower["5m"], lower["15m"], entry_open)
                if entry is None:
                    continue
                stamp, price = entry
                stop = block.low if buy else block.high
                day_at = stamp if name == "D" else bos.start
                di = bisect_right(ends, day_at)-1
                da = atr(daily, di)
                strength = (sign * (daily[di].close - mean(b.close for b in daily[di-19:di+1])) / da
                            if di >= 19 and da else None)
                hi = bisect_right(hour_ends, stamp)-1 if name == "D" else i
                volatility = atr(frames["1H"], hi) if name in ("D", "H") else None
                spread = spread_at(stamp) if spread_at is not None and name != "G" else None
                if not filter_entry(name, sign*(price-stop), strength, volatility, spread):
                    continue
                used_blocks.add(block.start)
                entries.append({"setup": name, "group": (symbol, buy, tf, block.start),
                                "end": stamp, "zone": (block.low, block.high), "stop": stop,
                                "entry": price, "source": candle_details(block),
                                "break_candle": candle_details(bos), "unchecked": [item for item, missing in
                                (("calendar", not calendar_checked),
                                 ("spread", name != "G" and spread is None)) if missing]})
    return entries


def stage(entries, seen, cutoff, minute):
    """Claim all labels at one block/time, then allow one later sibling label."""
    grouped = defaultdict(list)
    for event in entries:
        if cutoff < event["end"] <= minute:
            grouped[(event["end"], tuple(event["group"]))].append(event)
    for (stamp, group), candidates in sorted(grouped.items()):
        key = "|".join(map(str, group))
        previous = seen.setdefault(key, {})
        fresh = {event["setup"]: event for event in candidates if event["setup"] not in previous}
        if not fresh:
            continue
        first = next(iter(fresh.values()))
        checks = sorted({check for event in fresh.values() for check in event["unchecked"]})
        yield {**first, "id": (*group, stamp, "part7"), "labels": sorted(fresh),
               "followup": bool(previous), "unchecked": checks}
        previous.update(dict.fromkeys(fresh, stamp))


def message(event, time_text):
    symbol, buy, tf, _ = event["group"]
    names = ", ".join(LABELS[label] for label in event["labels"])
    if not buy and "D" in event["labels"]:
        names += " (thinner evidence)"
    low, high = event["zone"]
    side = "buy" if buy else "sell"
    if event["followup"]:
        text = f"{symbol} {side} {tf} {low:g}–{high:g} also qualifies as {names}"
    else:
        text = (f"{names}\n{symbol} {side} {tf}\nZone {low:g}–{high:g}\n"
                f"Stop {event['stop']:g}")
    text += f"\nsetup formed, unproven\nEntry time {time_text(event['end'])}"
    if event["unchecked"]:
        text += "\nunchecked (" + ", ".join(event["unchecked"]) + ")"
    return text
