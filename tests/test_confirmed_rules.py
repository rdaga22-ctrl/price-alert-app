import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from datetime import datetime, UTC, timedelta
from dataclasses import replace
from smc_alert import Candle, Break, ordinary_touch, invalidated, impulse_origin
from structure import has_fvg, scan_structure, sweep_context
from zone_watch import remember, events_for, sync_parent_closes, eligible, zone_id
from scan_market import market_frames, qualifies, labelled_bars, weekly_bars
from candles import combine
from telegram_alerts import alert_text
import run_alerts as bot


def c(end,lo,hi,close,opening=None,news=False):
    return Candle(end,close if opening is None else opening,hi,lo,close,end-30,news)


def setup(symbol="EUR/USD",frame="4H",bullish=True,bos=120,lo=10,hi=12):
    source=c(60,lo,hi,lo if bullish else hi,hi if bullish else lo)
    return Break(symbol,frame,bos,bullish,lo,hi,2,source,c(30,8,15,13),20 if bullish else 5)


def state(zone):
    result={"zones":{},"checked":zone.end,"trends":{"Daily":"range","4H":"range","Weekly":"bearish"}}
    remember(result["zones"],[zone],{},[],zone.end)
    return result


class Rules(unittest.TestCase):
    def test_one_message_no_confirmation(self):
        zone=setup()
        book=state(zone)
        events=list(events_for(book,zone.symbol,[c(150,11,14,13)],150))
        self.assertEqual(len(events),1)
        self.assertEqual(events[0]["zone"],[10,12])
        self.assertEqual(events[0]["stop"],10)
        self.assertEqual(events[0]["id"][-1],"inside_zone")
        self.assertEqual(book["zones"][zone_id(zone)]["state"],"watch")
        self.assertIn("First return",alert_text(events[0]))
        self.assertNotIn("confirmed on",alert_text(events[0]).lower())
        book=json.loads(json.dumps(book))
        self.assertEqual(list(events_for(book,zone.symbol,[c(180,10,13,11)],180)),[])

    def test_same_source_new_bos_even_after_retirement(self):
        z=setup(); book=state(z)
        remember(book["zones"],[replace(z,end=180)],{},[],120)
        self.assertEqual(len(book["zones"]),1)
        book["zones"][zone_id(z)]["state"]="retired"
        remember(book["zones"],[replace(z,end=240)],{},[],120)
        self.assertEqual(book["zones"][zone_id(z)]["state"],"retired")

    def test_timeframe_and_symbol_are_part_of_identity(self):
        z=setup(); self.assertNotEqual(zone_id(z),zone_id(replace(z,timeframe="Daily")))
        self.assertNotEqual(zone_id(z),zone_id(replace(z,symbol="XAU/USD")))

    def test_retired_one_hour(self):
        book=state(setup(frame="1H"))
        self.assertFalse(book["zones"])

    def test_neutral_and_weekly(self):
        z=setup()
        self.assertTrue(qualifies(z,[(0,"range")],[(0,"range")]))
        self.assertTrue(eligible({"bullish":True},{"Weekly":"bearish","Daily":"range","4H":"range"}))
        for f in ("Daily","4H"):
            self.assertFalse(eligible({"bullish":True},{f:"bearish"}))
        self.assertFalse(qualifies(z,[],[(0,"bearish")]))

    def test_far_close_only_and_reason(self):
        z=setup();book=state(z)
        self.assertEqual(len(list(events_for(book,z.symbol,[c(150,9,13,11)],150))),1)
        self.assertEqual(list(events_for(book,z.symbol,[c(180,13,14,14)],180)),[])
        self.assertEqual(book["zones"][zone_id(z)]["state"],"watch")
        sync_parent_closes(book,{"4H":[c(240,8,12,9)]})
        self.assertEqual(list(events_for(book,z.symbol,[c(240,8,12,9)],240)),[])
        r=book["zones"][zone_id(z)]
        self.assertEqual(r["state"],"retired")
        self.assertTrue(r["reason"])
        self.assertFalse(invalidated(c(210,8,12,10),True,10,12))

    def test_invalidation_before_return(self):
        z=setup();book=state(z)
        sync_parent_closes(book,{"4H":[c(150,8,13,9)]})
        self.assertFalse(list(events_for(book,z.symbol,[c(150,8,13,9)],150)))

    def test_news_only_touch_and_ordinary_followup(self):
        z=setup();book=state(z)
        self.assertFalse(list(events_for(book,z.symbol,[c(150,11,14,13,news=True)],150)))
        self.assertEqual(len(list(events_for(book,z.symbol,[c(180,11,14,13)],180))),1)
        self.assertFalse(ordinary_touch(replace(c(150,11,14,13,news=True),non_news_ranges=((13,14),)),10,12))
        self.assertTrue(ordinary_touch(replace(c(150,11,14,13,news=True),non_news_ranges=((11,13),)),10,12))

    def test_news_bos_label(self):
        from smc_alert import news_break
        b=c(150,10,16,15,news=True)
        self.assertTrue(news_break(b,14,True))
        self.assertFalse(news_break(replace(b,non_news_closes=(15,)),14,True))
        z=replace(setup(),news=True);book=state(z)
        self.assertIn("NEWS",alert_text(list(events_for(book,z.symbol,[c(150,11,14,13)],150))[0]))

    def test_us500_grab_prior_to_touch(self):
        z=setup("US500",lo=7400,hi=7410);book=state(z)
        self.assertFalse(list(events_for(book,z.symbol,[c(150,7412,7426,7423)],150)))
        self.assertEqual(len(list(events_for(book,z.symbol,[c(180,7405,7415,7412)],180))),1)

    def test_us500_no_grab_and_same_bar(self):
        for bars in ([c(150,7405,7415,7412)], [c(150,7405,7426,7423)]):
            z=setup("US500",lo=7400,hi=7410);book=state(z)
            self.assertFalse(list(events_for(book,z.symbol,bars,150)))
            self.assertFalse(list(events_for(book,z.symbol,[c(180,7412,7426,7423),c(210,7405,7415,7412)],210)))

    def test_us500_higher_high_not_grab(self):
        z=setup("US500",lo=7400,hi=7410);book=state(z)
        self.assertFalse(list(events_for(book,z.symbol,[c(150,7412,7430,7428),c(180,7405,7415,7412)],180)))

    def test_no_us500_filter_other_symbols(self):
        z=setup("XAU/USD",lo=7400,hi=7410);book=state(z)
        self.assertEqual(len(list(events_for(book,z.symbol,[c(150,7405,7415,7412)],150))),1)

    def test_fvg_strict_mirror_no_limit(self):
        bars=[c(i*30,1,2,1.5) for i in range(25)]+[c(750,3,4,3.5),c(780,4,5,4.5)]
        self.assertTrue(has_fvg(bars,0,len(bars)-1,True))
        reverse=[replace(b,low=-b.high,high=-b.low,open=-b.open,close=-b.close) for b in bars]
        self.assertTrue(has_fvg(reverse,0,len(reverse)-1,False))
        self.assertFalse(has_fvg([c(0,1,2,1.5),c(30,2,3,2.5),c(60,2,4,3)],0,2,True))

    def test_opposing_source_and_wicks(self):
        bars=[c(30,0,6,3,5),c(60,2,5,3,4),c(90,4,8,7,5),c(120,6,10,9,8)]
        self.assertEqual(impulse_origin(bars,3,True),1)
        self.assertIsNone(impulse_origin(bars[2:],1,True))

    def test_historical_return_no_message_and_live_zone(self):
        z=setup();book=state(z)
        self.assertFalse(list(events_for(book,z.symbol,[c(150,11,14,13)],180,suppress_before=180)))
        self.assertEqual(book["zones"][zone_id(z)]["state"],"watch")

    def test_return_speed_not_gate(self):
        z=setup();book=state(z)
        e=list(events_for(book,z.symbol,[c(150,11,14,13)],150))[0]
        self.assertIn("Return speed",alert_text(e))

    def test_aggregation_only_closed_complete(self):
        start=datetime(2026,12,14,10,tzinfo=UTC)
        data={start+timedelta(minutes=5*i):(1,3+i,0,2) for i in range(6)}
        self.assertEqual(len(combine(data,5,30,start+timedelta(minutes=29))),0)
        self.assertEqual(len(combine(data,5,30,start+timedelta(minutes=30))),1)
        self.assertEqual(len(combine(data,5,15,start+timedelta(minutes=30))),2)
        del data[start+timedelta(minutes=5)]
        self.assertFalse(combine(data,5,30,start+timedelta(minutes=30)))

    def test_durable_outbox_and_no_repeat(self):
        z=setup();book=state(z)
        event=list(events_for(book,z.symbol,[c(150,11,14,13)],150))[0]
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(bot,STATE=Path(tmp)/"state",PENDING=Path(tmp)/"pending"),patch.object(bot,"send_alert") as send:
            bot.checkpoint({"rules_version":2,"queued":{}},[event])
            send.side_effect=bot.DeliveryRejected()
            with self.assertRaises(RuntimeError): bot.deliver()
            self.assertEqual(len(json.loads(bot.STATE.read_text())["outbox"]),1)
            send.side_effect=None
            bot.deliver()
            final=json.loads(bot.STATE.read_text())
            self.assertEqual(final["outbox"],[])
            bot.checkpoint(final,[event])
            bot.deliver()
            self.assertEqual(send.call_count,2)

    def test_migration_quarantines_old_alerts(self):
        s={"queued":{},"outbox":[{"id":["EUR/USD","1H",10,True,"bos"]}]}
        bot.migrate(s)
        self.assertEqual(s["outbox"],[])
        self.assertEqual(len(s["legacy_rules"]["outbox"]),1)

    def test_sweep_body_close(self):
        bars=[c(30,1,5,3),c(60,2,6,4)]
        self.assertEqual(sweep_context(bars,1,[0],[]),[("high",5)])
        self.assertEqual(sweep_context([bars[0],replace(bars[1],close=6)],1,[0],[]),[])


if __name__=="__main__":
    unittest.main()
