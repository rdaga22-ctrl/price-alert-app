import json
import os
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from urllib.request import urlopen

from candles import closed_candles, combine, NEW_YORK
from smc_alert import Candle, replay_lifecycle
from structure import scan_structure

# FX pairs the zone ladder watches (run_alerts.refresh_zone_book). Every
# symbol, these included, still runs the lifecycle scan below, but for these
# pairs only the BOS event is alerted: the ladder covers the zone return.
ZONE_RETURN_PAIRS = ("EUR/USD", "USD/JPY", "AUD/USD", "GBP/USD", "EUR/GBP")
SYMBOLS = (*ZONE_RETURN_PAIRS, "XAU/USD")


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
    direction = "bullish" if bos.bullish else "bearish"
    day = trend_at(daily, bos.end)
    if bos.timeframe == "Daily":
        return True
    if bos.timeframe == "4H":
        return day == direction
    return day in (direction, "range") and trend_at(four_hour, bos.end) == direction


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


def refresh_zone_book(symbol, hourly, five_minute, now, state, cutoff):
    from zone_watch import atr14, remember, sync_parent_closes

    hours = closed_candles(hourly, 60, now)
    bars = {
        "Daily": as_bars(combine(hours, 60, 1440, now), 1440),
        "4H": as_bars(combine(hours, 60, 240, now), 240),
        "1H": as_bars(hours, 60),
    }
    five = as_bars(closed_candles(five_minute, 5, now), 5)
    results = {frame: scan_structure(symbol, frame, candles) for frame, candles in bars.items()}
    daily, four = results["Daily"][0], results["4H"][0]
    minute = int(now.timestamp()) // 60
    state["trends"] = {"Daily": trend_at(daily, minute), "4H": trend_at(four, minute)}
    state["atr"] = atr14(bars["4H"])
    candidates = [zone for _, zones in results.values() for zone in zones if qualifies(zone, daily, four)]
    remember(state["zones"], candidates, bars, five, cutoff)
    sync_parent_closes(state, bars)
    return five


def scan(symbol, hourly, five_minute, now, alert_events=None, context_after=None):
    raw_hourly, raw_five_minute = hourly, five_minute
    hourly = closed_candles(hourly, 60, now)
    five_minute = closed_candles(five_minute, 5, now)
    bars = {
        "Daily": as_bars(combine(hourly, 60, 1440, now), 1440),
        "4H": as_bars(combine(hourly, 60, 240, now), 240),
        "1H": as_bars(hourly, 60),
        "15m": as_bars(combine(five_minute, 5, 15, now), 15),
        "5m": as_bars(five_minute, 5),
    }
    lower = {"Daily": "1H", "4H": "15m", "1H": "5m"}
    results = {frame: scan_structure(symbol, frame, bars[frame])
               for frame in lower}
    report = {}
    higher_zones = []
    for frame, smaller in lower.items():
        setups = [bos for bos in results[frame][1]
                  if qualifies(bos, results["Daily"][0], results["4H"][0])]
        events = []
        for bos in setups:
            replayed, closed_at = replay_lifecycle(bos, bars[frame], bars[smaller])
            if frame in ("Daily", "4H"):
                tapped = replayed[-1]["id"][-1] == "return"
                higher_zones.append((bos, closed_at, tapped))
            for event in replayed:
                if event["id"][0] in ZONE_RETURN_PAIRS and event["id"][-1] == "return":
                    continue
                if frame == "1H" and event["id"][-1] == "return":
                    end = event["end"]
                    if any(parent.bullish == bos.bullish and parent.end < end
                           and (consumed is None or consumed > end or consumed == end and tapped)
                           for parent, consumed, tapped in higher_zones):
                        continue
                events.append(event)
        if alert_events is not None:
            for event in events:
                if event["id"][-1] == "bos":
                    event["context"] = {"Daily": {"trend_at_bos": trend_at(results["Daily"][0], event["id"][2])}}
                if context_after is not None and event.get("end", event["id"][2]) > context_after:
                    attach_candle_evidence(event, raw_hourly, raw_five_minute)
            alert_events.extend(events)
        report[frame] = (len(bars[frame]), len(setups),
                         sum(event["id"][-1] == "return" for event in events))
    return report


def main():
    key = os.environ.get("TWELVE_DATA_API_KEY")
    if not key:
        raise SystemExit("GitHub could not find the Twelve Data secret.")

    now = datetime.now(UTC)
    hourly = fetch(key, "1h", 1200)
    # Each batch uses seven credits. Separate them for the free plan.
    time.sleep(61)
    five_minute = fetch(key, "5min", 4200)

    for symbol in SYMBOLS:
        report = scan(symbol, hourly[symbol], five_minute[symbol], now)
        for frame, (candles, breaks, returns) in report.items():
            print(f"{symbol} {frame}: {candles} candles, "
                  f"{breaks} qualifying breaks, {returns} qualifying returns")


if __name__ == "__main__":
    main()
