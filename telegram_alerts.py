import json
import os
from datetime import UTC, datetime
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

INDIA = ZoneInfo("Asia/Kolkata")


def ist_time(minute):
    if minute is None:
        return "unavailable"
    return datetime.fromtimestamp(minute * 60, UTC).astimezone(INDIA).strftime("%d %b %Y, %H:%M IST")


def zone_text(event):
    symbol, frame, _, _, kind = event["id"]
    low, high = event["zone"]
    lines = [f"{symbol} • {frame}", f"Zone {low:g}–{high:g}"]
    if kind == "zone_arrival":
        lines.append(f"Arrived {ist_time(event['end'])}")
    else:
        block_low, block_high = event["block"]
        lines.extend([
            f"5m BOS {ist_time(event['bos'])} • swing {event['swing']:g}",
            f"5m block {block_low:g}–{block_high:g}",
            f"Tap {ist_time(event['end'])} • {event['tap_price']:g}",
        ])
    return "\n".join(lines)


def alert_text(event):
    if event["id"][-1] in ("zone_arrival", "zone_tap"):
        return zone_text(event)
    if event["id"][-1] == "part7":
        from part7 import message
        return message(event, ist_time)


    symbol, frame, bos_end, bullish, kind = event["id"]
    direction = "Bullish" if bullish else "Bearish"
    headline = "BOS" if kind == "bos" else "zone return"
    bos_time = datetime.fromtimestamp(bos_end * 60, UTC).astimezone(INDIA)
    low, high = event["zone"]
    lines = [
        f"{symbol} • {frame} • {direction} {headline}",
        f"BOS candle closed {bos_time:%d %b %Y, %H:%M} India time",
        f"Zone {low:g}–{high:g}",
    ]
    if kind == "return":
        lines.append(f"Confirmed on {event['lower_minutes']}-minute candles")
        lines.append(f"Price level to watch {event['watch_price']:g}")
    if kind == "return" and "first_parent_touch" in event:
        parent_low, parent_high = event["main_zone"]
        lines.append(f"Parent zone {parent_low:g}–{parent_high:g}")
        lines.append(f"Refined zone {low:g}–{high:g}")
        first_touch = event["first_parent_touch"]
        lines.append(f"First observed parent touch {ist_time(first_touch)}")
        if event["parent_touch"] > first_touch:
            lines.append(f"Later parent touch {ist_time(event['parent_touch'])}")
    daily_trend = event.get("context", {}).get("Daily", {}).get("trend_at_bos")
    opposite_daily = "bearish" if bullish else "bullish"
    if kind == "bos":
        label = daily_trend if daily_trend in ("bullish", "bearish") else "unclear"
        suffix = " (counter-trend)" if daily_trend == opposite_daily else ""
        lines.append(f"Daily trend {label}{suffix}")
    if kind != "bos" and event.get("daily_unclear"):
        lines.append("Daily trend unclear")
    return "\n".join(lines)


def send_alert(event):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id.isdecimal():
        raise RuntimeError("Check the Telegram secrets in GitHub.")

    request = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps({
            "chat_id": int(chat_id),
            "text": alert_text(event),
        }).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=20) as response:
            result = json.load(response)
    except (OSError, ValueError):
        raise RuntimeError("Telegram could not send the alert.") from None

    if not result.get("ok"):
        raise RuntimeError("Telegram rejected the alert.")
