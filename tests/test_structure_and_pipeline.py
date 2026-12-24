import unittest, json, tempfile
from dataclasses import replace
from datetime import datetime,UTC,timedelta
from pathlib import Path
from unittest.mock import patch
from smc_alert import Candle
from structure import scan_structure
from scan_market import scan, refresh_zone_book, market_frames, labelled_bars
from zone_watch import events_for
from telegram_alerts import alert_text, DeliveryUncertain
import run_alerts as bot
from test_confirmed_rules import c,setup,state

def fixture():
    vals=[(15,16,14,15),(16,18,15,17),(18,21,17,20),(17,18,15,16),
          (15,16,11,12),(12,13,9,10),(10,13,10,12),(12,15,11,14),
          (14,18,13,17),(17,17.5,12,13),(13,14,8,9),(9,10,6,7),
          (7,10,7,9),(11,14,11,13),(15,19,15,18.5),(18,20,17,19)]
    return [Candle(i*30,o,h,l,cl,(i-1)*30) for i,(o,h,l,cl) in enumerate(vals)]

class Pipeline(unittest.TestCase):
    def test_real_structure_reversal_and_source(self):
        bars=fixture()
        _,zones=scan_structure("EUR/USD","4H",bars)
        self.assertEqual(len(zones),1)
        z=zones[0]
        self.assertEqual((z.source.end,z.low,z.high,z.broken_swing.high,z.target),(330,6,10,18,21))
        self.assertEqual(z.end,420)
        self.assertFalse(z.internal)

    def test_bearish_mirror(self):
        bars=[replace(b,open=-b.open,close=-b.close,high=-b.low,low=-b.high) for b in fixture()]
        _,zones=scan_structure("EUR/USD","Daily",bars)
        self.assertEqual(len(zones),1)
        self.assertFalse(zones[0].bullish)
        self.assertEqual((zones[0].low,zones[0].high,zones[0].target),(-10,-6,-21))

    def test_no_gap_no_zone(self):
        bars=fixture()
        for i in range(12,len(bars)):
            bars[i]=replace(bars[i],low=8)
        self.assertFalse(scan_structure("EUR/USD","4H",bars)[1])

    def test_wick_not_bos(self):
        bars=fixture()[:15]
        bars[-1]=replace(bars[-1],close=17.9)
        self.assertFalse(scan_structure("EUR/USD","4H",bars)[1])

    def test_no_lower_low_no_reversal(self):
        bars=fixture()
        bars[10]=replace(bars[10],low=10,open=13,high=14,close=11)
        bars[11]=replace(bars[11],low=9.5,open=10,high=11,close=10)
        bars[12]=replace(bars[12],low=10,open=10,high=12,close=11)
        self.assertFalse(scan_structure("EUR/USD","4H",bars)[1])

    def test_scan_and_watch_match(self):
        bars=fixture()
        # Avoid a mocked structure algorithm: use actual fixture and only
        # substitute time-frame input boundary, exactly as both callers use it.
        frames={"Weekly":[],"Daily":[],"4H":bars,"15m":[],
                "30m":[c(480,9,12,11)]}
        now=datetime.fromtimestamp(480*60,UTC)
        with patch("scan_market.market_frames",return_value=frames):
            scanned=[]
            scan("EUR/USD",[],[],now,scanned)
            book={"zones":{},"checked":0}
            actual=refresh_zone_book("EUR/USD",[],[],now,book,0)
            watched=list(events_for(book,"EUR/USD",actual["30m"],480,frames=actual))
        self.assertEqual(scanned,watched)
        self.assertEqual(len(scanned),1)
        self.assertIn("Zone 6–10",alert_text(scanned[0]))

    def test_news_label_aggregation(self):
        start=datetime(2026,12,14,10,tzinfo=UTC)
        rows=[{"datetime":(start+timedelta(minutes=i*5)).isoformat(),"open":13,"high":14,
               "low":11 if i==0 else 13,"close":13,"news":i==0} for i in range(6)]
        bars=market_frames([],rows,start+timedelta(minutes=30))["30m"]
        self.assertEqual(len(bars),1)
        from smc_alert import ordinary_touch
        self.assertFalse(ordinary_touch(bars[0],10,12))

    def test_raw_ohlc_prepare_restart_and_delivery(self):
        start=datetime(2026,12,13,22,tzinfo=UTC)
        hourly=[]
        for i,b in enumerate(fixture()):
            for j in range(4):
                ts=start+timedelta(hours=i*4+j)
                hourly.append(dict(datetime=ts.isoformat(),open=b.open,high=b.high,low=b.low,close=b.close))
        end=start+timedelta(hours=64)
        five=[dict(datetime=(end+timedelta(minutes=i*5)).isoformat(),open=11,high=12,low=9,close=11)
              for i in range(6)]
        now=end+timedelta(minutes=32)
        stamp=int(end.timestamp())//60
        symbol="EUR/USD"
        report=[]
        scan(symbol,hourly,five,now,report)
        self.assertEqual(len(report),1)
        with tempfile.TemporaryDirectory() as tmp,patch.multiple(bot,STATE=Path(tmp)/"state",PENDING=Path(tmp)/"pending",SYMBOLS=(symbol,)),patch.object(bot,"datetime") as clock,patch.object(bot,"fetch",side_effect=lambda key,interval,count:{symbol:hourly if interval=="1h" else five}),patch.object(bot.time,"sleep"),patch.dict(bot.os.environ,{"TWELVE_DATA_API_KEY":"offline-fixture"}),patch.object(bot,"send_alert") as send:
            clock.now.return_value=now
            bot.save_state({"rules_version":2,"started":stamp,"checked":stamp,"queued":{},"outbox":[]})
            bot.prepare_batch(set())
            saved=json.loads(bot.STATE.read_text())
            self.assertEqual(len(saved["outbox"]),1)
            self.assertEqual(alert_text(saved["outbox"][0]),alert_text(report[0]))
            bot.prepare_batch(set())
            self.assertEqual(len(json.loads(bot.STATE.read_text())["outbox"]),1)
            bot.deliver()
            bot.prepare_batch(set())
            bot.deliver()
            self.assertEqual(send.call_count,1)

    def test_weekly_information_closed_only(self):
        start=datetime(2026,12,13,22,tzinfo=UTC)
        rows=[dict(datetime=(start+timedelta(hours=i)).isoformat(),open=10,high=12,low=9,close=11)
              for i in range(120)]
        self.assertEqual(len(market_frames(rows,[],start+timedelta(hours=119))["Weekly"]),0)
        self.assertEqual(len(market_frames(rows,[],start+timedelta(hours=120))["Weekly"]),1)

    def test_original_weekend_grid_preserved(self):
        from candles import closed_candles
        for month,days,hour in ((7,(10,12),21),(12,(11,13),22)):
            for day,allowed in zip(days,(False,True)):
                stamp=datetime(2026,month,day,hour,tzinfo=UTC)
                rows=[dict(datetime=stamp.isoformat(),open=10,high=12,low=9,close=11)]
                self.assertEqual(bool(closed_candles(rows,5,stamp+timedelta(minutes=5))),allowed)

    def test_us500_paused_in_live_requests(self):
        from scan_market import SYMBOLS, PAUSED_SYMBOLS
        self.assertEqual(SYMBOLS, ("EUR/USD", "USD/JPY", "AUD/USD", "GBP/USD", "EUR/GBP", "XAU/USD"))
        self.assertIn("US500", PAUSED_SYMBOLS)

    def test_experimental_flags_off(self):
        from part7 import enabled_symbols
        self.assertEqual(enabled_symbols(),set())

    def test_atomic_checkpoint_failure_does_not_destroy_state(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(bot,"STATE",Path(tmp)/"state"):
            bot.save_state({"original":1})
            with patch.object(bot.os,"replace",side_effect=OSError):
                with self.assertRaises(OSError):bot.save_state({"different":2})
            self.assertEqual(json.loads(bot.STATE.read_text()),{"original":1})

    def test_uncertain_delivery_never_retries(self):
        zone=setup(); book=state(zone)
        event=list(events_for(book,zone.symbol,[c(150,11,14,13)],150))[0]
        with tempfile.TemporaryDirectory() as tmp,patch.multiple(bot,STATE=Path(tmp)/"state",PENDING=Path(tmp)/"pending"),patch.object(bot,"send_alert",side_effect=DeliveryUncertain()) as send:
            bot.checkpoint({"rules_version":2,"queued":{}},[event])
            with self.assertRaises(RuntimeError):bot.deliver()
            s=json.loads(bot.STATE.read_text())
            self.assertIn(bot.event_key(event),s["delivery_review"])
            bot.checkpoint(s,[event])
            bot.deliver()
            self.assertEqual(send.call_count,1)

    def test_interrupted_delivery_never_retries(self):
        zone=setup(); book=state(zone)
        event=list(events_for(book,zone.symbol,[c(150,11,14,13)],150))[0]
        with tempfile.TemporaryDirectory() as tmp,patch.multiple(bot,STATE=Path(tmp)/"state",PENDING=Path(tmp)/"pending"),patch.object(bot,"send_alert") as send:
            bot.checkpoint({"rules_version":2,"queued":{},"delivery_inflight":{bot.event_key(event):event}},[event])
            bot.deliver()
            self.assertEqual(send.call_count,0)
            self.assertIn(bot.event_key(event),json.loads(bot.STATE.read_text())["delivery_review"])

if __name__=="__main__":unittest.main()
