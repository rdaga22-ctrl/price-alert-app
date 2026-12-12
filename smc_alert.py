from dataclasses import dataclass

LOWER_MINUTES = {"Daily": 60, "4H": 15, "1H": 5}


@dataclass(frozen=True)
class Candle:
    end: int  # UTC timestamp in minutes
    open: float
    high: float
    low: float
    close: float
    start: int | None = None


@dataclass(frozen=True)
class Break:
    symbol: str
    timeframe: str
    end: int
    bullish: bool
    low: float
    high: float
    impulse_bars: int


def candle_details(candle):
    if candle is None:
        return None
    return {field: getattr(candle, field) for field in
            ("start", "end", "open", "high", "low", "close")}


def overlaps(candle, low, high):
    return candle.low <= high and candle.high >= low


def invalidated(candle, bullish, low, high):
    return candle.close < low if bullish else candle.close > high


def impulse_origin(candles, index, bullish):
    """Find the first pre-impulse candle with an observable failed comparison."""
    while index > 0:
        candle, previous = candles[index], candles[index - 1]
        in_run = candle.close > previous.low if bullish else candle.close < previous.high
        if not in_run:
            return index
        index -= 1
    return None


def replay(setup, higher, lower):
    return replay_lifecycle(setup, higher, lower)[0]


def replay_lifecycle(setup, higher, lower):
    """Read completed candles from oldest to newest."""
    minutes = LOWER_MINUTES[setup.timeframe]
    key = (setup.symbol, setup.timeframe, setup.end, setup.bullish)
    events = [{"id": (*key, "bos"), "zone": (setup.low, setup.high)}]

    armed_at = None
    closed_at = None
    for count, candle in enumerate((bar for bar in higher if bar.end > setup.end), 1):
        if invalidated(candle, setup.bullish, setup.low, setup.high):
            closed_at = candle.end
            break
        if overlaps(candle, setup.low, setup.high):
            if armed_at is None:
                if count <= setup.impulse_bars:
                    closed_at = candle.end
                    break
                armed_at = candle.end
        elif armed_at is not None:
            closed_at = candle.end
            break
    if armed_at is None:
        return events, closed_at

    pivot = None
    block = None
    for index, candle in enumerate(lower):
        if candle.end <= armed_at:
            continue
        if closed_at is not None and candle.end >= closed_at:
            break

        if block is not None:
            if invalidated(candle, setup.bullish, block.low, block.high):
                block = None
            elif overlaps(candle, block.low, block.high):
                events.append({
                    "id": (*key, "return"),
                    "lower_minutes": minutes,
                    "zone": (block.low, block.high),
                    "main_zone": (setup.low, setup.high),
                    "parent_touch": armed_at,
                    "first_parent_touch": armed_at,
                    "watch_price": block.high if setup.bullish else block.low,
                    "end": candle.end,
                })
                return events, candle.end

        if index < 4:
            continue
        window = lower[index - 4:index + 1]
        if any(b.end - a.end != minutes for a, b in zip(window, window[1:])):
            pivot = None
            continue

        center = window[2]
        neighbors = window[:2] + window[3:]
        level = center.high if setup.bullish else center.low
        if all(level > bar.high if setup.bullish else level < bar.low for bar in neighbors):
            pivot = (index - 2, level)
        if block is not None or pivot is None:
            continue

        pivot_index, level = pivot
        previous = lower[index - 1]
        crossed = (
            previous.close <= level < candle.close if setup.bullish
            else previous.close >= level > candle.close
        )
        if not crossed:
            continue

        origin = impulse_origin(lower, index, setup.bullish)
        if origin is not None and origin < index:
            candidate = lower[origin]
            if candidate.end > armed_at and setup.low <= candidate.low <= candidate.high <= setup.high:
                block = candidate
    return events, closed_at
