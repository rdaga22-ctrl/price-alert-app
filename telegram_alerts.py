import json
import os
from datetime import UTC, datetime
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

INDIA = ZoneInfo("Asia/Kolkata")


def ist_time(minute):
    if minute is None:
        return "unavailable"
    return datetime.fromtimestamp(minute * 60, UTC).astimezone(INDIA).strftime("%d %b %Y, %H:%M IST")


def source_text(event):
    source = event.get("source")
    if not source or not {"end", "high", "low"} <= source.keys():
        return "Source candle unavailable"
    return (f"Source candle closed {ist_time(source['end'])} • "
            f"high {source['high']} • low {source['low']}")


def alert_text(event):
    if event["id"][-1] == "part7":
        from part7 import message
        return message(event, ist_time)
    if event["id"][-1] != "inside_zone":
        raise ValueError("Retired alert kind")
    from smc_alert import price_text
    symbol,frame,_,_ = event["id"]
    low,high = event["zone"]
    direction = "Bullish" if event["bullish"] else "Bearish"
    lines = [f"{symbol} • {frame} • {direction} inside zone",
             f"Zone {price_text(low)}–{price_text(high)}",
             f"First return {ist_time(event['end'])}",
             f"BOS {ist_time(event['bos'])}" + (" • NEWS" if event.get("news") else ""),
             source_text(event),
             f"HTF far edge (stop reference): {price_text(event['stop'])}"]
    swing = event.get("broken_swing")
    if swing:
        near = swing["high"] if event["bullish"] else swing["low"]
        lines.append(f"Broken swing: {price_text(near)} ({ist_time(swing['end'])})")
    target = event.get("target")
    lines.append("Whole-leg target: "+(price_text(target) if target is not None else "unavailable"))
    lines.append("Untested exit note: 40% near swing / 60% whole-leg extreme (not enforced)")
    speed = event.get("speed")
    lines.append("Return speed: "+(f"{speed} closed 30m bars" if speed is not None else "unavailable — incomplete history"))
    lines.append("Weekly / Daily / 4H: "+" / ".join(event.get("context",{}).get(f,"unavailable") or "unavailable" for f in ("Weekly","Daily","4H")))
    for f, sweeps in event.get("sweeps",{}).items():
        if sweeps:
            lines.append(f"{f} sweep context: "+", ".join(f"{side} {price_text(level)}" for side,level in sweeps))
    if event.get("us500_daily_higher_high") and event["us500_daily_higher_high"]<=event["end"]:
        lines.append("US500 Daily higher high (not a liquidity grab)")
    return "\n".join(lines)


class DeliveryRejected(RuntimeError):
    """Definite rejection; safe to retry."""


class DeliveryUncertain(RuntimeError):
    """May have been accepted; never automatically retry."""


def send_alert(event):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id.isdecimal():
        raise DeliveryRejected("Check the Telegram secrets in GitHub.")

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
    except HTTPError as exc:
        if 400 <= exc.code < 500:
            raise DeliveryRejected("Telegram explicitly rejected the request.") from None
        raise DeliveryUncertain("Telegram outcome uncertain.") from None
    except (OSError, ValueError):
        raise DeliveryUncertain("Telegram outcome uncertain.") from None

    if isinstance(result, dict) and result.get("ok") is False:
        raise DeliveryRejected("Telegram rejected the alert.")
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise DeliveryUncertain("Telegram outcome uncertain.")
