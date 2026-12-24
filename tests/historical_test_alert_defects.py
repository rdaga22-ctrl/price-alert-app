import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from candles import closed_candles, combine
from scan_market import SYMBOLS, as_bars, qualifies, scan, trend_at
from smc_alert import Break, Candle, impulse_origin, replay_lifecycle
from structure import scan_structure


def time(value):
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def quotes(start, count, minutes):
    return [dict(datetime=(start + timedelta(minutes=i*minutes)).isoformat(),
                 open=160, high=161, low=159, close=160) for i in range(count)]


def candle(end, low, high, close, open_=None):
    return Candle(end, close if open_ is None else open_, high, low, close)


class AlertDefects(unittest.TestCase):
    def test_weekend_source_and_aggregation(self):
        start = time("2026-12-11T00:00")
        data = quotes(start, 90, 60)
        saturday = closed_candles(data, 60, time("2026-12-12T06:06"))
        self.assertTrue(saturday)
        self.assertTrue(all(t.day == 11 and t.hour < 22 for t in saturday))
        self.assertFalse(scan_structure("USD/JPY", "1H", as_bars(saturday, 60))[1])
        now = time("2026-12-14T02:00")
        hours = closed_candles(data, 60, now)
        four = combine(hours, 60, 240, now)
        daily = combine(hours, 60, 1440, now)
        for groups in (four, daily):
            self.assertFalse(any(time("2026-12-11T22:00") <= t < time("2026-12-13T22:00") for t in groups))
        self.assertIn(time("2026-12-13T22:00"), four)
        for month, dates, hour in ((7, (10, 12), 21), (12, (11, 13), 22)):
            for day, expected in zip(dates, (False, True)):
                edge = datetime(2026, month, day, hour, tzinfo=UTC)
                rows = quotes(edge-timedelta(minutes=5), 2, 5)
                bars = closed_candles(rows, 5, edge+timedelta(minutes=5))
                self.assertEqual(edge in bars, expected)
                self.assertEqual(edge-timedelta(minutes=5) in bars, not expected)

    def test_symbol_list_keeps_order(self):
        self.assertEqual(SYMBOLS, ("EUR/USD", "USD/JPY", "AUD/USD", "GBP/USD", "EUR/GBP", "XAU/USD"))

    def test_first_visit_ends_at_departure_and_cannot_rearm(self):
        bos = Break("GBP/USD", "4H", 240, False, 10, 12, 1)
        away = candle(480, 7, 9, 8)
        touch = candle(720, 8, 11, 9)
        leave = candle(960, 7, 9, 8)
        second = candle(1200, 8, 11, 9)
        events, closed = replay_lifecycle(bos, [away, touch, leave, second], [])
        self.assertEqual(([e["id"][-1] for e in events], closed), (["bos"], 960))

    def test_speed_failed_first_touch_closes_setup(self):
        bos = Break("GBP/USD", "4H", 240, False, 10, 12, 1)
        _, closed = replay_lifecycle(bos, [candle(480, 8, 11, 9), candle(720, 7, 9, 8)], [])
        self.assertEqual(closed, 480)

    def test_higher_zone_blocks_only_while_live_and_same_direction(self):
        parent = Break("XAU/USD", "4H", 10, False, 10, 12, 1)
        child = Break("XAU/USD", "1H", 20, False, 8, 10, 1)
        def structure(_, frame, bars):
            return {"Daily": ([(0, "bearish")], []), "4H": ([(0, "bearish")], [parent]),
                    "1H": ([], [child])}[frame]
        def events(bos, *_):
            identity = (bos.symbol, bos.timeframe, bos.end, bos.bullish)
            event = {"id": (*identity, "return"), "end": 50 if bos == child else 60}
            if bos == parent and parent_close < event["end"]:
                return [{"id": (*identity, "bos")}], parent_close
            return [event], event["end"]
        for parent_close, expected in ((60, ["4H"]), (45, ["1H"])):
            found = []
            with patch("scan_market.scan_structure", side_effect=structure), patch(
                    "scan_market.replay_lifecycle", side_effect=events):
                scan("XAU/USD", [], [], time("2026-12-12T06:06"), found)
            self.assertEqual([e["id"][1] for e in found if e["id"][-1] == "return"], expected)

    def test_ladder_pairs_drop_old_zone_returns(self):
        def structure(symbol, frame, bars):
            setup = Break(symbol, "4H", 240, False, 10, 12, 1)
            return {"Daily": ([(0, "bearish")], []),
                    "4H": ([(0, "bearish")], [setup]),
                    "1H": ([], [])}[frame]
        def events(setup, *_):
            identity = (setup.symbol, setup.timeframe, setup.end, setup.bullish)
            return ([{"id": (*identity, "bos")},
                     {"id": (*identity, "return"), "end": 300}], 300)
        for symbol, expected in (("EUR/USD", ["bos"]), ("XAU/USD", ["bos", "return"])):
            found = []
            with patch("scan_market.scan_structure", side_effect=structure), patch(
                    "scan_market.replay_lifecycle", side_effect=events):
                scan(symbol, [], [], time("2026-12-12T06:06"), found)
            self.assertEqual([event["id"][-1] for event in found], expected)

    def test_impulse_stop_is_strict_and_counts_entire_run(self):
        before = candle(1, 10, 12, 11)
        source = candle(2, 8, 10, 10)
        run = [candle(3, 9, 12, 11), candle(4, 10, 13, 12), candle(5, 11, 14, 13)]
        self.assertEqual(impulse_origin([before, source, *run], 4, True), 1)
        self.assertEqual(impulse_origin([before, source, run[0]], 2, True), 1)
        self.assertIsNone(impulse_origin(run, 2, True))

    def test_eurusd_source_depends_on_preceding_high(self):
        supplied = [
            candle(1750, 1.08282, 1.08320, 1.08298, 1.08317),
            candle(1755, 1.08246, 1.08300, 1.08247, 1.08297),
            candle(1800, 1.08243, 1.08263, 1.08244, 1.08245),
            candle(1805, 1.08202, 1.08243, 1.08219, 1.08243),
        ]
        # The audit specified the swing low, but did not supply this high.
        for high, expected in ((1.08298, 2), (1.08300, 1)):
            context = [candle(1740, 1.0825, 1.0827, 1.0826),
                       candle(1745, 1.08234, high, 1.0828)]
            self.assertEqual(impulse_origin(context+supplied, 5, False), expected)

    def test_gate_ignores_same_timestamp_trend(self):
        bos = Break("GBP/USD", "4H", 100, False, 10, 12, 1)
        self.assertEqual(trend_at([(80, "range"), (100, "bullish")], 100), "range")
        self.assertFalse(qualifies(bos, [(100, "bearish")], []))
        self.assertTrue(qualifies(bos, [(99, "bearish")], []))
