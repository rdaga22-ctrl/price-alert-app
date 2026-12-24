import json
import os
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from urllib.request import urlopen

from candles import closed_candles, combine, NEW_YORK
from smc_alert import Candle
from structure import scan_structure, sweep_history

# Live feed: existing FX pairs plus gold. US500 rules remain in code;
# the instrument is paused pending a verified provider symbol and entitlement.
ZONE_RETURN_PAIRS = ("EUR/USD", "USD/JPY", "AUD/USD", "GBP/USD", "EUR/GBP")
SYMBOLS = (*ZONE_RETURN_PAIRS, "XAU/USD")
PAUSED_SYMBOLS = frozenset({"US500"})


def fetch(key, interval, count, symbols=SYMBOLS):
    query = urlencode({
        "symbol": ",".join(symbols),
        "interval": interval,
        "outputsize": count,
        "timezone": "UTC",
        "apikey": key,
    })
    try:
        with urlopen("https://api.twelvedata.com/time_series?" + query,
                     timeout=45) as response:
            data = json.load(response)
    except (OSError, ValueError):
        raise SystemExit(f"Twelve Data request failed for {interval}.") from None

    candles = {}
    for symbol in symbols:
        result = data.get(symbol, data if len(symbols) == 1 else {})
        if result.get("status") != "ok" or not result.get("values"):
            code = result.get("code", data.get("code"))
            detail = f" (code {code})" if isinstance(code, int) else ""
            raise SystemExit(f"No {interval} candle history for {symbol}{detail}.")
        candles[symbol] = result["values"]
    return candles


def as_bars(values, minutes):
    bars = []
    for start, prices in values.items():
        if minutes == 1440:
            end = (start.astimezone(NEW_YORK) + timedelta(days=1)).astimezone(UTC)
        else:
            end = start + timedelta(minutes=minutes)
        bars.append(Candle(int(end.timestamp()) // 60, *prices, start=int(start.timestamp()) // 60))
    return bars


def trend_at(changes, end):
    return next((trend for timestamp, trend in reversed(changes)
                 if timestamp < end), None)


def qualifies(bos, daily, four_hour):
    opposite = "bearish" if bos.bullish else "bullish"
    return bos.timeframe in ("Daily", "4H") and all(
        trend_at(history, bos.end) != opposite for history in (daily, four_hour))


def attach_candle_evidence(event, hourly, five_minute):
    """Keep the provider OHLC values used by the scan through the event time."""
    end = event["end"] if "end" in event else event["id"][2]
    evidence = {}
    for label, minutes, rows in (("1h", 60, hourly), ("5min", 5, five_minute)):
        evidence[label] = [
            {field: row[field] for field in ("datetime", "open", "high", "low", "close")}
            for row in rows
            if datetime.fromisoformat(row["datetime"]).replace(tzinfo=UTC).timestamp() // 60 + minutes <= end
        ]
    event["candle_evidence"] = evidence


def part7_scan(symbol, hourly, five_minute, now):
    from part7 import evaluate

    hours = closed_candles(hourly, 60, now)
    five = closed_candles(five_minute, 5, now)
    # Shift the grid to produce 15m closes at :10, :25, :40, :55.
    offset = timedelta(minutes=10)
    shifted = combine({start-offset: prices for start, prices in five.items()}, 5, 15, now-offset)
    frames = {
        "Daily": as_bars(combine(hours, 60, 1440, now), 1440),
        "4H": as_bars(combine(hours, 60, 240, now), 240),
        "1H": as_bars(hours, 60),
        "15m": as_bars({start+offset: prices for start, prices in shifted.items()}, 15),
        "5m": as_bars(five, 5),
    }
    return evaluate(symbol, frames)


def weekly_bars(daily, now):
    groups = {}
    for bar in daily:
        start = datetime.fromtimestamp(bar.start*60, UTC).astimezone(NEW_YORK)
        sunday = (start - timedelta(days=(start.weekday()+1)%7)).replace(hour=17,minute=0,second=0,microsecond=0)
        groups.setdefault(sunday, []).append(bar)
    result = []
    for start, group in sorted(groups.items()):
        end = start + timedelta(days=5)
        if len(group)!=5 or end>now or group[0].start!=int(start.timestamp())//60:
            continue
        result.append(Candle(int(end.timestamp())//60, group[0].open,
                             max(b.high for b in group), min(b.low for b in group),
                             group[-1].close, group[0].start))
    return result


def labelled_bars(values, minutes, raw, source_minutes):
    """News markers must be explicitly supplied as boolean news fields.
    No inference from candle size or unsourced calendar data."""
    from dataclasses import replace
    annotated = {}
    for row in raw:
        start = datetime.fromisoformat(row["datetime"]).replace(tzinfo=UTC)
        annotated[int(start.timestamp())//60] = row
    result = []
    for bar in as_bars(values,minutes):
        rows = [annotated[t] for t in range(bar.start,bar.end,source_minutes) if t in annotated]
        news = any(r.get("news") is True for r in rows)
        ordinary = [r for r in rows if r.get("news") is not True]
        result.append(replace(bar,news=news,
                              non_news_ranges=tuple((float(r["low"]),float(r["high"])) for r in ordinary) if news else None,
                              non_news_closes=tuple(float(r["close"]) for r in ordinary) if news else None))
    return result


def market_frames(hourly, five_minute, now):
    hours = closed_candles(hourly,60,now)
    five = closed_candles(five_minute,5,now)
    frames = {frame:labelled_bars(combine(hours,60,m,now),m,hourly,60)
              for frame,m in (("Daily",1440),("4H",240))}
    frames["Weekly"] = weekly_bars(frames["Daily"],now)
    for frame,m in (("15m",15),("30m",30)):
        frames[frame] = labelled_bars(combine(five,5,m,now),m,five_minute,5)
    return frames


def refresh_zone_book(symbol, hourly, five_minute, now, state, cutoff):
    from zone_watch import remember, sync_parent_closes
    frames = market_frames(hourly,five_minute,now)
    results = {f:scan_structure(symbol,f,frames[f]) for f in ("Weekly","Daily","4H")}
    state["trend_history"] = {f:results[f][0] for f in results}
    state["sweep_history"] = {f:sweep_history(b) for f,b in frames.items()}
    state["trends"] = {f:trend_at(results[f][0],int(now.timestamp())//60+1) or ("unavailable" if f=="Weekly" else "range") for f in results}
    daily,four = results["Daily"][0],results["4H"][0]
    candidates = [z for f in ("Daily","4H") for z in results[f][1] if qualifies(z,daily,four)]
    remember(state["zones"],candidates,frames,frames["30m"],cutoff)
    sync_parent_closes(state,frames)
    if symbol == "US500":
        for record in state["zones"].values():
            higher_high = next((b.end for b in frames["Daily"] if b.end>record["zone"]["end"] and b.close>7427.60),None)
            if higher_high is not None:
                record["us500_daily_higher_high"] = min(record.get("us500_daily_higher_high",higher_high),higher_high)
    return frames


def scan(symbol, hourly, five_minute, now, alert_events=None, context_after=None, **unused):
    from zone_watch import events_for
    state = {"zones":{},"checked":0}
    frames = refresh_zone_book(symbol,hourly,five_minute,now,state,0)
    events = list(events_for(state,symbol,frames["30m"],int(now.timestamp())//60,
                            frames=frames,suppress_before=context_after or 0))
    if alert_events is not None:
        alert_events.extend(events)
    return {f:(len(frames[f]),sum(r["zone"]["timeframe"]==f for r in state["zones"].values()),
               sum(e["id"][1]==f for e in events)) for f in ("Weekly","Daily","4H")}


def main():
    key = os.environ.get("TWELVE_DATA_API_KEY")
    if not key:
        raise SystemExit("GitHub could not find the Twelve Data secret.")

    now = datetime.now(UTC)
    hourly = fetch(key, "1h", 1200)
    # Each batch uses six credits. Separate them for the free plan.
    time.sleep(61)
    five_minute = fetch(key, "5min", 4200)

    for symbol in SYMBOLS:
        events = []
        report = scan(symbol, hourly[symbol], five_minute[symbol], now, events)
        from telegram_alerts import alert_text
        for event in events:
            print(alert_text(event))
        if symbol == "US500":
            for bar in market_frames(hourly[symbol], five_minute[symbol], now)["Daily"]:
                if bar.close > 7427.60:
                    print(f"US500 Daily higher-high context at {bar.end}: {bar.close} (not a grab)")
        for frame, (candles, breaks, returns) in report.items():
            print(f"{symbol} {frame}: {candles} candles, "
                  f"{breaks} qualifying breaks, {returns} qualifying returns")


if __name__ == "__main__":
    main()
