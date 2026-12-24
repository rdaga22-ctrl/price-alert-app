from dataclasses import dataclass
from decimal import Decimal

LOWER_MINUTES = (15, 30)


@dataclass(frozen=True)
class Candle:
    end: int
    open: float
    high: float
    low: float
    close: float
    start: int | None = None
    news: bool = False
    # None = no constituent evidence; empty = all constituents labelled news.
    non_news_ranges: tuple | None = None
    non_news_closes: tuple | None = None


@dataclass(frozen=True)
class Break:
    symbol: str
    timeframe: str
    end: int
    bullish: bool
    low: float
    high: float
    impulse_bars: int
    source: Candle | None = None
    broken_swing: Candle | None = None
    target: float | None = None
    news: bool = False
    internal: bool = False


def candle_details(candle):
    if candle is None:
        return None
    return {field: getattr(candle, field) for field in
            ("start", "end", "open", "high", "low", "close")}


def price_text(value):
    return format(Decimal(str(value)), "f")


def overlaps(candle, low, high):
    return candle.low < high and candle.high > low


def ordinary_touch(candle, low, high):
    if not overlaps(candle, low, high):
        return False
    if candle.non_news_ranges is not None:
        return any(lo < high and hi > low for lo, hi in candle.non_news_ranges)
    return not candle.news


def invalidated(candle, bullish, low, high):
    return candle.close < low if bullish else candle.close > high


def news_break(candle, level, bullish):
    if not candle.news:
        return False
    crosses = lambda close: close > level if bullish else close < level
    return not any(crosses(close) for close in (candle.non_news_closes or ()))


def impulse_origin(candles, index, bullish):
    """Last opposing candle in the leg before its closing break."""
    for i in range(index - 1, -1, -1):
        bar = candles[i]
        if (bar.close < bar.open if bullish else bar.close > bar.open):
            return i
    return None


def replay(setup, higher, lower):
    return replay_lifecycle(setup, higher, lower)[0]


def replay_lifecycle(setup, higher, lower):
    """Use the same zone book as the live scan; never emit a BOS or tap alert."""
    from zone_watch import remember, sync_parent_closes, events_for
    state = {"zones": {}, "checked": setup.end}
    if setup.timeframe not in ("Daily", "4H") or setup.source is None:
        return [], None
    parents = {setup.timeframe: higher}
    remember(state["zones"], [setup], parents, [], setup.end)
    sync_parent_closes(state, parents)
    events = list(events_for(state, setup.symbol, lower,
                            max([setup.end]+[b.end for b in higher]+[b.end for b in lower])))
    record = next(iter(state["zones"].values()))
    return events, record.get("retired_at")
