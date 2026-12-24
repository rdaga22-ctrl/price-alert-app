from smc_alert import Break, impulse_origin, news_break, ordinary_touch, invalidated


def reference_swing(candles, pivots, index, bullish):
    for pivot in reversed(pivots):
        level = candles[pivot].high if bullish else candles[pivot].low
        if not any((b.close > level if bullish else b.close < level)
                   for b in candles[pivot+1:index]):
            return pivot, level
    return None


def block_candle(candles, index, bullish):
    return impulse_origin(candles, index, bullish)


def has_fvg(candles, source, bos, bullish):
    return any((candles[i].high < candles[i+2].low if bullish
                else candles[i].low > candles[i+2].high)
               for i in range(source, bos-1))


def sweep_context(candles, index, highs, lows):
    bar = candles[index]
    result = []
    if highs:
        level = candles[highs[-1]].high
        if bar.high > level and bar.close < level:
            result.append(("high", level))
    if lows:
        level = candles[lows[-1]].low
        if bar.low < level and bar.close > level:
            result.append(("low", level))
    return result


def scan_structure(symbol, timeframe, candles):
    """Provisional two-sided swings; confirm pullbacks on an opposite break.
    A reversal needs the prior LH/LL (or HL/HH) sequence, not an isolated pivot.
    Internal breaks do not reverse the confirmed trend.
    """
    highs, lows, confirmed_highs, confirmed_lows = [], [], [], []
    changes, breaks = [], []
    trend = "range"
    consumed = set()
    for index in range(4, len(candles)):
        bar = candles[index]
        pivot = index-2
        center = candles[pivot]
        others = candles[index-4:pivot]+candles[pivot+1:index+1]
        if all(center.high > b.high for b in others):
            highs.append(pivot)
        if all(center.low < b.low for b in others):
            lows.append(pivot)
        for bullish, pivots, opposite in ((True, highs, lows), (False, lows, highs)):
            ref = reference_swing(candles, pivots[-1:], index, bullish)
            if ref is None:
                continue
            level_index, level = ref
            previous = candles[index-1].close
            if not (previous <= level < bar.close if bullish else previous >= level > bar.close):
                continue
            if (bullish, level_index) in consumed:
                continue
            consumed.add((bullish, level_index))
            # Confirm the latest opposite pullback only on a closing break.
            # A crossed reference is itself established structure. A pullback
            # only becomes confirmed when the opposing level is crossed.
            broken_list = confirmed_highs if bullish else confirmed_lows
            if not broken_list or level_index > broken_list[-1]:
                broken_list.append(level_index)
            target_list = confirmed_lows if bullish else confirmed_highs
            pullbacks = [p for p in opposite if level_index < p < index]
            if pullbacks and (not target_list or pullbacks[-1] > target_list[-1]):
                target_list.append(pullbacks[-1])
            prior = [p for p in pivots if p < level_index]
            prior_opp = [p for p in opposite if p < index]
            reversal = False
            if prior and len(prior_opp) >= 2:
                a, b = prior_opp[-2:]
                if bullish:
                    reversal = (level < candles[prior[-1]].high and b > prior[-1] and
                                candles[b].low < candles[a].low)
                else:
                    reversal = (level > candles[prior[-1]].low and b > prior[-1] and
                                candles[b].high > candles[a].high)
            if len(confirmed_highs) >= 2 and len(confirmed_lows) >= 2:
                h1,h2 = (candles[p].high for p in confirmed_highs[-2:])
                l1,l2 = (candles[p].low for p in confirmed_lows[-2:])
                new_trend = "bullish" if h2>h1 and l2>l1 else "bearish" if h2<h1 and l2<l1 else "range"
                if new_trend != trend:
                    # A break within a correction cannot flip an established
                    # direction unless the prior reversal structure is present.
                    opposite_flip = (trend=="bullish" and new_trend=="bearish" or
                                     trend=="bearish" and new_trend=="bullish")
                    if not opposite_flip or reversal:
                        trend = new_trend
                        changes.append((bar.end, trend))
            origin = block_candle(candles, index, bullish)
            if origin is None or not has_fvg(candles, origin, index, bullish):
                continue
            source = candles[origin]
            # The source must not have been revisited after departure before BOS.
            departed = False
            mitigated = False
            for leg_bar in candles[origin+1:index+1]:
                if departed and ordinary_touch(leg_bar, source.low, source.high):
                    mitigated = True
                if invalidated(leg_bar, bullish, source.low, source.high):
                    mitigated = True
                if (leg_bar.low >= source.high if bullish else leg_bar.high <= source.low):
                    departed = True
            if mitigated:
                continue
            # Only required reversal structure creates a standard HTF zone.
            # Internal BOS are usable for the informational entry watch only.
            if not reversal and timeframe in ("Daily", "4H", "Weekly"):
                continue
            extreme = prior[-1] if prior else None
            # Walk back across the descending/ascending swing sequence to its origin.
            if extreme is not None:
                chain = prior + [level_index]
                j = len(chain)-2
                while j > 0:
                    older, newer = candles[chain[j-1]], candles[chain[j]]
                    if not (older.high > newer.high if bullish else older.low < newer.low):
                        break
                    j -= 1
                extreme = chain[j]
            target = (candles[extreme].high if bullish else candles[extreme].low) if extreme is not None else None
            breaks.append(Break(symbol, timeframe, bar.end, bullish, source.low,
                                source.high, index-origin, source, candles[level_index],
                                target, news_break(bar, level, bullish), not reversal))
    return changes, breaks


def sweep_history(candles):
    highs, lows, result = [], [], []
    for i in range(4,len(candles)):
        p=i-2
        neighbors=candles[i-4:p]+candles[p+1:i+1]
        if all(candles[p].high>b.high for b in neighbors):
            highs.append(p)
        if all(candles[p].low<b.low for b in neighbors):
            lows.append(p)
        context=sweep_context(candles,i,highs,lows)
        if context:
            result.append((candles[i].end,context))
    return result
