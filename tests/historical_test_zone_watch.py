import json
import unittest
from datetime import datetime

from smc_alert import Break, Candle
from telegram_alerts import alert_text
from zone_watch import cadence, events_for, impulse_source, remember, zone_id


def stamp(time, day=11):
    return int(datetime.fromisoformat(f"2026-12-{day:02}T{time}:00+05:30").timestamp()) // 60


def candle(time, high, low, close, opening=None):
    end = stamp(time)
    return Candle(end, close if opening is None else opening, high, low, close, end-5)


def fixture(tap=True):
    # The 17:50–18:05 bars and successful 18:25 tap use supplied OHLC.
    # The arrival and intervening context remain synthetic.
    bars = [candle("15:35", 1.085, 1.0839, 1.0845)]
    bars += [Candle(end, 1.0832, 1.0835, 1.083, 1.0832, end-5)
             for end in range(stamp("15:40"), stamp("17:45"), 5)]
    bars += [
        candle("17:45", 1.083, 1.08234, 1.0828),
        candle("17:50", 1.08320, 1.08282, 1.08298, 1.08317),
        candle("17:55", 1.08300, 1.08246, 1.08247, 1.08297),
        candle("18:00", 1.08263, 1.08243, 1.08244, 1.08245),
        candle("18:05", 1.08243, 1.08202, 1.08219, 1.08243),
        candle("18:10", 1.0825, 1.082, 1.0823),
        candle("18:15", 1.0825, 1.082, 1.0823),
        candle("18:20", 1.0825, 1.082, 1.0823),
        (candle("18:25", 1.08294, 1.08238, 1.08278, 1.08257)
         if tap else candle("18:25", 1.0825, 1.082, 1.0823)),
    ]
    return bars


def book(frame="4H", day=10):
    zone = Break("EUR/USD", frame, stamp("12:00", day), False, 1.08449, 1.08790, 3)
    state = {"zones": {}, "checked": stamp("15:30"),
             "trends": {"Daily": "bearish", "4H": "bearish"}}
    remember(state["zones"], [zone], {"1H": [], frame: []}, [], state["checked"])
    return state, zone_id(zone)


def walk(state, key, bars, time):
    result = list(events_for(state, "EUR/USD", bars, stamp(time)))
    return state["zones"][key]["state"], result


class ZoneWatchTests(unittest.TestCase):
    def test_dec11_walk_and_restart(self):
        state, key = book()
        bars = fixture()
        phase, first = walk(state, key, bars, "15:35")
        self.assertEqual((phase, state["next_due"]), ("watch", stamp("15:40")))
        self.assertEqual([alert_text(e) for e in first], [
            "EUR/USD • 4H\nZone 1.08449–1.0879\nArrived 11 Dec 2026, 15:35 IST"])
        state = json.loads(json.dumps(state))
        self.assertEqual(walk(state, key, bars, "18:00"), ("watch", []))
        self.assertEqual(walk(state, key, bars, "18:05"), ("block", []))
        self.assertEqual(state["zones"][key]["swing"], 1.08234)
        self.assertEqual(state["zones"][key]["block"], [1.08282, 1.08320])
        self.assertEqual(state["zones"][key]["block_time"], stamp("17:50"))
        self.assertEqual(walk(state, key, bars, "18:20"), ("block", []))
        phase, second = walk(state, key, bars, "18:25")
        self.assertEqual(phase, "done")
        self.assertEqual([alert_text(e) for e in second], [
            "EUR/USD • 4H\nZone 1.08449–1.0879\n5m BOS 11 Dec 2026, 18:05 IST • swing 1.08234\n"
            "5m block 1.08282–1.0832\nTap 11 Dec 2026, 18:25 IST • 1.08282"])
        self.assertEqual(walk(state, key, bars, "18:25"), ("done", []))

    def test_impulse_source_mirrors_bullish_and_respects_data_gaps(self):
        bearish = fixture()
        index = next(i for i, bar in enumerate(bearish) if bar.end == stamp("18:05"))
        bullish = [Candle(b.end, -b.open, -b.low, -b.high, -b.close, b.start)
                   for b in bearish]
        self.assertEqual(impulse_source(bullish, index, True).end, stamp("17:50"))
        missing = bearish[:index-2] + bearish[index-1:]
        self.assertIsNone(impulse_source(missing, index-1, False))

    def test_no_tap_invalidation(self):
        state, key = book()
        bars = fixture(False)
        first = walk(state,key,bars,"15:35")[1]
        self.assertEqual(len(first), 1)
        self.assertEqual(walk(state,key,bars,"18:25"), ("block", []))
        bars += [candle("19:30",1.089,1.088,1.088)]
        self.assertEqual(walk(state,key,bars,"19:30"), ("done", []))

    def test_misaligned_one_hour_never_arrives(self):
        state, key = book("1H")
        state["trends"]["4H"] = "bullish"
        self.assertEqual(walk(state,key,fixture(),"18:25"), ("done", []))

    def test_older_zone_arms_and_yields_arrival_only_without_tap(self):
        state, key = book(day=2)
        self.assertEqual(state["zones"][key]["state"], "armed")
        self.assertEqual(len(walk(state,key,fixture(False),"15:35")[1]),1)
        self.assertEqual(walk(state,key,fixture(False),"18:25"),("block",[]))

    def test_previously_touched_zone_not_armed(self):
        state,key = book(day=2)
        zone = Break("EUR/USD","4H",stamp("12:00",2),False,1.08449,1.08790,3)
        state["zones"].clear()
        old = candle("15:25",1.086,1.08,1.08)
        remember(state["zones"],[zone],{"1H":[],"4H":[]},[old],stamp("15:30"))
        self.assertEqual(state["zones"][key]["state"],"done")

    def test_wick_only_is_not_bos(self):
        state,key = book()
        bars = fixture()
        i = next(i for i,b in enumerate(bars) if b.end == stamp("18:05"))
        bars[i] = candle("18:05",1.083,1.0821,1.0824,1.083)
        self.assertEqual(len(walk(state,key,bars,"15:35")[1]),1)
        self.assertEqual(walk(state,key,bars,"18:05"),("watch",[]))

    def test_ladder_and_open_watch(self):
        state,key = book()
        state["zones"][key]["zone"].update(low=10, high=11)
        for price, minutes in ((11.25,5),(11.5,10),(12,15),(12.01,30),(9.75,5)):
            self.assertEqual(cadence(state,price,1),minutes)
        state["zones"][key]["state"]="block"
        self.assertEqual(cadence(state,100,None),5)
